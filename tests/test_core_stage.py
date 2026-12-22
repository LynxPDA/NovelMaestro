#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты core/stage.py — общего слоя стадий конвейера.

Проверяем то, ради чего слой и существовал: имена флагов (контракт с
web/stages.py), порядок источников сервера (CLI > os.environ > .env),
нормализация /v1, один вызов стрима на запрос стадии, предпросмотр вместо
сети и прогресс в двух режимах. Сеть не трогается: stream_chat_completion
подменяется записывателем.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "cli"):
    _s = str(_p)
    if _s not in sys.path:
        sys.path.insert(0, _s)

from core import common as C  # noqa: E402
from core import settings as cfg  # noqa: E402
from core import stage as st  # noqa: E402

CANONICAL = ["--host", "--model", "--api_key", "--env_file", "--temperature",
             "--reasoning_effort", "--timeout", "--max_retries"]

#: настоящий логгер: аннотации слоя просят именно logging.Logger
LOG = logging.getLogger("test.core.stage")


def parser_with(**kw) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stage")
    st.add_llm_args(p, **kw)
    return p


@pytest.fixture()
def env_file(tmp_path) -> str:
    """Общий .env: сервер, ключ и модель конвейера."""
    p = tmp_path / "fake.env"
    p.write_text("HOST=http://common:1/v1\nAPI_KEY=common-key\n"
                 "MODEL=common-model\n",
                 encoding="utf-8")
    return str(p)


def resolve(env_file, *, stage="", **overrides):
    args = parser_with(aliases=True).parse_args(["--env_file", env_file])
    for key, value in overrides.items():
        setattr(args, key, value)
    return st.resolve_profile(args, stage=stage, logger=LOG)


# ══════════════════════════════════════════════════════════════════════
# Флаги: имена — контракт форм web
# ══════════════════════════════════════════════════════════════════════
def test_add_llm_args_canonical_names():
    p = parser_with()
    opts = {o for a in p._actions for o in a.option_strings}  # noqa: SLF001
    for flag in CANONICAL:
        assert flag in opts, f"контрактный флаг {flag} пропал из блока"
    # LLM-конфиг один на конвейер: у всех стадий одинаковый блок флагов,
    # включая --stream_timeout и --max_tokens (значения — из общего конфига)
    for flag in ("--stream_timeout", "--max_tokens"):
        assert flag in opts, f"общий флаг {flag} пропал из блока"
    # единицы в help (AGENTS §5): таймаут обязан быть подписан секундами
    assert "сек" in " ".join(a.help or "" for a in p._actions)  # noqa: SLF001


@pytest.mark.parametrize("alias,dest,value", [
    ("--retries", "max_retries", "5"),
    ("--api-key", "api_key", "k"),
    ("--env-file", "env_file", "custom.env"),
    ("--reasoning-effort", "reasoning_effort", "low"),
])
def test_legacy_aliases_map_to_canonical_dest(alias, dest, value):
    got = vars(parser_with(aliases=True).parse_args([alias, value]))
    assert str(got[dest]) == value


def test_aliases_off_by_default():
    with pytest.raises(SystemExit):
        parser_with().parse_args(["--retries", "5"])


def test_llm_flags_default_to_none():
    """Своих LLM-дефолтов у стадии нет: None = «взять из общего конфига»."""
    got = vars(parser_with().parse_args([]))
    for dest in ("timeout", "stream_timeout", "max_retries", "max_tokens",
                 "temperature"):
        assert got[dest] is None, f"{dest} должен быть None (не свой дефолт)"


# ══════════════════════════════════════════════════════════════════════
# Профиль: CLI > os.environ > .env
# ══════════════════════════════════════════════════════════════════════
def test_env_file_is_default_source(tmp_path, env_file):
    prof = resolve(env_file)
    assert prof.base_url == "http://common:1/v1"
    assert prof.api_key == "common-key"
    assert prof.model == "common-model"


def test_stage_prefixed_llm_keys_are_ignored(tmp_path, env_file, monkeypatch):
    """<СТАДИЯ>_HOST/MODEL/API_KEY больше не слой: сервер один на конвейер.

    Ключ в файле остаётся (его мог оставить старый .env книги) — но на
    разрешение конфигурации он не влияет.
    """
    monkeypatch.setenv("NER_CHECK_HOST", "http://stage:2")
    monkeypatch.setenv("NER_CHECK_MODEL", "stage-model")
    prof = resolve(env_file, stage="ner_check")
    assert prof.base_url == "http://common:1/v1"
    assert prof.model == "common-model"


def test_cli_wins_over_everything(tmp_path, env_file, monkeypatch):
    monkeypatch.setenv("HOST", "http://from-env:4")
    prof = resolve(env_file, stage="ner_check", host="http://cli:3",
                   model="cli-model", api_key="cli-key", temperature=0.2,
                   reasoning_effort="high", timeout=11, stream_timeout=22,
                   max_retries=1)
    assert (prof.base_url, prof.model, prof.api_key) == (
        "http://cli:3/v1", "cli-model", "cli-key")
    assert (prof.timeout, prof.stream_timeout) == (11, 22)
    assert prof.temperature == 0.2 and prof.reasoning_effort == "high"
    assert prof.max_retries == 1


def test_env_var_wins_over_file(tmp_path, env_file, monkeypatch):
    """Канон §7: переменная окружения перекрывает ключ из файла."""
    monkeypatch.setenv("HOST", "http://from-env:4")
    assert resolve(env_file).base_url == "http://from-env:4/v1"


@pytest.mark.parametrize("host,want", [
    ("http://h:1", "http://h:1/v1"),
    ("http://h:1/", "http://h:1/v1"),
    ("http://h:1/v1", "http://h:1/v1"),
    ("http://h:1/v1/chat", "http://h:1/v1/chat"),
], ids=["plain", "trailing-slash", "with-v1", "long-path"])
def test_v1_normalization(host, want):
    args = parser_with().parse_args(["--host", host, "--model", "m"])
    assert st.resolve_profile(args, logger=LOG).base_url == want


def test_missing_server_exits_with_hint(tmp_path, capsys):
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    args = parser_with().parse_args(["--env_file", str(empty)])
    with pytest.raises(SystemExit) as got:
        st.resolve_profile(args, logger=LOG)
    # сообщение — в коде выхода, справка по .env — отдельной печатью
    assert "Не задан сервер" in str(got.value)
    assert ".env не найден" in capsys.readouterr().out


def test_llm_api_key_env_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "from-llm-env")
    p = tmp_path / "nokey.env"
    p.write_text("HOST=http://h:1/v1\n", encoding="utf-8")
    args = parser_with().parse_args(["--env_file", str(p), "--model", "m"])
    assert st.resolve_profile(args, logger=LOG).api_key == "from-llm-env"


# ══════════════════════════════════════════════════════════════════════
# Один вызов стрима на запрос стадии
# ══════════════════════════════════════════════════════════════════════
@pytest.fixture()
def recorder(monkeypatch):
    """Пишет аргументы stream_chat_completion вместо сети."""
    calls: list[dict] = []

    def fake(base_url, model, messages, **kw):
        calls.append({"base_url": base_url, "model": model,
                      "messages": messages, **kw})
        return ("ответ", None)

    monkeypatch.setattr(st, "stream_chat_completion", fake)
    return calls


def test_profile_complete_shape(recorder):
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m", api_key="k",
                         timeout=11, stream_timeout=22, max_retries=2,
                         temperature=0.3, reasoning_effort="low",
                         max_tokens=32768, logger=LOG)
    text, err = prof.complete("ПРОМПТ", "данные", label="[p1]")
    assert (text, err) == ("ответ", None)
    call = recorder[0]
    assert call["base_url"] == "http://h:1/v1" and call["model"] == "m"
    # унификация messages (core.common.llm_messages): пустой system + user,
    # промпт и данные — в user через пустую строку
    assert [m["role"] for m in call["messages"]] == ["system", "user"]
    assert call["messages"][0]["content"] == ""
    content = call["messages"][1]["content"]
    assert "ПРОМПТ" in content and "данные" in content
    assert call["api_key"] == "k" and call["max_retries"] == 2
    assert (call["timeout"], call["stream_timeout"]) == (11, 22)
    assert call["max_tokens"] == 32768 and call["label"] == "[p1]"


def test_profile_complete_per_call_overrides(recorder):
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m", max_retries=3)
    prof.complete("п", max_retries=1)
    assert recorder[0]["max_retries"] == 1


def test_stage_complete_adds_stage_label(recorder):
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m")
    st.Stage(name="ner_check", logger=LOG, profile=prof).complete("п")
    assert recorder[0]["label"] == "[ner_check]"


# ══════════════════════════════════════════════════════════════════════
# Предпросмотр запроса
# ══════════════════════════════════════════════════════════════════════
def test_stage_preview_writes_json_and_returns_true(tmp_path):
    out = tmp_path / "preview.json"
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m")
    stage = st.Stage(name="ner_check", logger=LOG, profile=prof,
                     preview_path=str(out))
    assert stage.preview("RAG · термин «сюнь уо»", "ПРОМПТ", "данные",
                         meta={"terms": 3}) is True
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["stage"] == "ner_check"
    assert doc["label"] == "RAG · термин «сюнь уо»"
    assert doc["model"] == "m"
    assert doc["meta"] == {"terms": 3}
    assert doc["chars"]["user"] == len("ПРОМПТ\n\nданные")
    assert doc["tokens"]["user"] > 0


def test_stage_preview_is_noop_without_flag():
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m")
    assert st.Stage(name="ner", logger=LOG, profile=prof).preview("l", "п") \
        is False


def test_new_stage_preview_creates_no_log_files(tmp_path, monkeypatch):
    """Предпросмотр не запускает стадию: ни logs/, ни файла лога.

    setup_logging открывает файл mode="w" — предпросмотр стёр бы реальный
    лог стадии; логгером предпросмотра (только stderr) пишется команда."""
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(preview_request="tmp/preview_request.json")
    logged = st.new_stage("ner", args)
    assert logged.preview_path == "tmp/preview_request.json"
    assert logged.log_path == ""
    assert not (tmp_path / "logs").exists()
    assert not any(isinstance(h, logging.FileHandler)
                   for h in logged.logger.handlers)


def test_new_stage_preview_skips_existing_log(tmp_path, monkeypatch):
    """Существующий лог стадии предпросмотр не обнуляет."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    real = tmp_path / "logs" / "ner.log"
    real.write_text("важный лог", encoding="utf-8")
    args = argparse.Namespace(preview_request="tmp/preview_request.json")
    st.new_stage("ner", args)
    assert real.read_text(encoding="utf-8") == "важный лог"


# ══════════════════════════════════════════════════════════════════════
# Прогресс: tqdm в CLI, @@PROGRESS@@ в web
# ══════════════════════════════════════════════════════════════════════
def test_progress_web_mode_emits_events(monkeypatch, capsys):
    monkeypatch.setenv("WEB_PROGRESS", "1")
    with st.Progress(3, "Проверка глоссария") as p:
        p.step()
        p.log("термин принят")
        p.step(2)
    out = capsys.readouterr().out
    assert out.count("@@PROGRESS@@") == 3
    assert '"done": 3' in out and '"total": 3' in out
    assert "термин принят" in out


@pytest.mark.parametrize(
    "log_every,log_every_seconds,steps,wanted",
    [
        # счётчик пишется каждые 5 шагов: 0, 5, 10 — и ни строкой больше
        (5, 60.0, 10, ["0/10", "5/10", "10/10"]),
        # частые шаги целиком в буфере кольцевого журнала запусков — это
        # тысячи строк на прогон: при log_every=1 их ровно 11
        (1, 60.0, 10, [f"{i}/10" for i in range(11)]),
        # редкий счётчик (каждые 100 шагов) часовый интервал не режет: он
        # не даёт писать его чаще, когда шагов много, а здесь их 4
        (100, 3600.0, 4, ["0/10", "4/10"]),
        # шаг каждые 0.02 с: за 4 шага часовой интервал даёт одну строку —
        # 0/10, финальный счётчик добавляет close()
        (1, 3600.0, 4, ["0/10", "1/10", "2/10", "3/10", "4/10"]),
    ],
    ids=["каждые_5_шагов", "каждый_шаг", "редкий_счётчик", "интервал_не_чаще"],
)
def test_progress_counter_line_is_throttled(monkeypatch, capsys, log_every,
                                            log_every_seconds, steps, wanted):
    """Строка счётчика в логе стадии — раз в log_every шагов (или раз в
    log_every_seconds), а не на каждый шаг: на книге в 1300 глав прежний
    режим давал тысячи одинаковых строк в кольцевом буфере запусков."""
    monkeypatch.setenv("WEB_PROGRESS", "1")
    logger = logging.getLogger("nm.test.progress")
    lines: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    handler = _Collect(level=logging.INFO)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    with st.Progress(10, "Глоссарий", logger=logger, log_every=log_every,
                     log_every_seconds=log_every_seconds) as prog:
        for _ in range(steps):
            prog.step()
    logger.removeHandler(handler)
    assert [ln.split(": ", 1)[1] for ln in lines] == wanted
    assert all(ln.startswith("📊 Прогресс: ") for ln in lines)


def test_progress_cli_mode_uses_bar(monkeypatch, capsys):
    monkeypatch.delenv("WEB_PROGRESS", raising=False)
    with st.Progress(2, "Перевод", unit="глава", bar=True) as p:
        p.step()
        p.step()
        assert p.done == 2
    assert p._pbar is None  # noqa: SLF001 — бар закрыт выходом из with
    assert "100%" in capsys.readouterr().err


def test_progress_log_writes_whole_line(monkeypatch, capsys):
    """Строка прогресса уходит ОДНИМ `write`, а не `print`.

    `print()` пишет текст и «\\n» двумя вызовами, и лог-строка из соседнего
    потока вклинивалась между ними: в панели запуска отметка слипалась со
    следующей («…700 с2026-11-04 …»)."""
    monkeypatch.delenv("WEB_PROGRESS", raising=False)
    written: list[str] = []
    real_write = st.sys.stdout.write

    def spy(text):
        written.append(text)
        return real_write(text)

    monkeypatch.setattr(st.sys.stdout, "write", spy)
    with st.Progress(2, "Перевод") as p:
        p._pbar = None  # noqa: SLF001 — без бара строка идёт прямо в stdout
        p.log("⚠ глава 7: сомнительно")
    assert "⚠ глава 7: сомнительно\n" in written, written
    assert all(t.endswith("\n") for t in written), written


# ══════════════════════════════════════════════════════════════════════
# setup_stage: лог стадии + команда запуска + профиль
# ══════════════════════════════════════════════════════════════════════
def test_setup_stage_log_and_profile(tmp_path, monkeypatch, env_file):
    monkeypatch.chdir(tmp_path)
    args = parser_with().parse_args(["--env_file", env_file, "--model", "m1"])
    stage, logger = st.setup_stage("wiki", args)
    assert stage.name == "wiki"
    assert stage.profile.model == "m1"
    assert stage.preview_path is None
    assert logger is stage.logger
    log = tmp_path / "logs" / "wiki.log"
    assert log.is_file()
    assert "Запуск:" in log.read_text(encoding="utf-8")


def test_setup_stage_custom_log_name(tmp_path, monkeypatch, env_file):
    """ner.py пишет извлечение в logs/ner_extraction.log — имя не всегда стадия."""
    monkeypatch.chdir(tmp_path)
    args = parser_with().parse_args(["--env_file", env_file])
    st.setup_stage("ner", args, log_name="ner_extraction")
    assert (tmp_path / "logs" / "ner_extraction.log").is_file()


# ══════════════════════════════════════════════════════════════════════
# REASONING / THINKING: один режим на весь конвейер
# ══════════════════════════════════════════════════════════════════════
def test_llm_args_include_reasoning_controls():
    """Флаги способа передачи рассуждений — часть общего блока LLM."""
    args = parser_with().parse_args(["--reasoning_mode", "on",
                                     "--thinking_profile", "llamacpp",
                                     "--thinking_budget", "2048",
                                     "--thinking_budget_message", "Хватит."])
    assert (args.reasoning_mode, args.thinking_profile,
            args.thinking_budget, args.thinking_budget_message) == (
                "on", "llamacpp", 2048, "Хватит.")


def test_reasoning_defaults_touch_nothing(env_file, monkeypatch):
    """Режим «решение сервера» с пустым уровнем — payload чистый: дефолт
    сервера не трогается. Уровень сам по себе — тоже режим (у openai он и есть
    весь режим: высокий уровень при «решении сервера» включает рассуждения),
    поэтому «не трогать» — это default + пустой уровень."""
    for k in C.REASONING_ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    prof = resolve(env_file, reasoning_mode="default", reasoning_effort="")
    assert prof.reasoning_mode == "default"
    assert prof.thinking_budget == 0 and prof.reasoning_effort == ""
    assert prof.thinking_budget_message == ""
    assert st.reasoning_fields(prof.reasoning_mode, prof.thinking_profile,
                               prof.reasoning_effort or "",
                               prof.thinking_budget) == {}


def test_reasoning_registry_defaults_reach_profile(env_file, monkeypatch):
    """Дефолты рассуждений в профиле берутся из реестра, а не из своей копии
    в core.common: иначе форма показывала бы один режим, а запрос уходил бы
    с другим (при «включены» ключ не отправлялся вовсе)."""
    for k in C.REASONING_ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    prof = resolve(env_file)
    assert (prof.reasoning_mode, prof.thinking_profile) == (
        cfg.BY_KEY["REASONING_MODE"].default,
        cfg.BY_KEY["THINKING_PROFILE"].default)
    assert prof.reasoning_effort == cfg.BY_KEY["REASONING_EFFORT"].default
    assert prof.thinking_budget_message == (
        cfg.BY_KEY["THINKING_BUDGET_MESSAGE"].default)
    fields = st.reasoning_fields(prof.reasoning_mode, prof.thinking_profile,
                                 prof.reasoning_effort or "",
                                 prof.thinking_budget)
    # настроенный режим обязан оставить в payload хоть один ключ
    assert fields and "reasoning_effort" in fields, fields


def test_reasoning_env_keys_are_common(tmp_path, monkeypatch):
    """Ключи режима общие: стадийного REASONING_MODE у стадии нет."""
    env = tmp_path / "fake.env"
    env.write_text(
        "HOST=http://h\nMODEL=m\n"
        "REASONING_MODE=on\nTHINKING_PROFILE=anthropic\n"
        "REASONING_EFFORT=medium\nTHINKING_BUDGET=4096\n"
        "THINKING_BUDGET_MESSAGE=Хватит размышлять.\n"
        "NER_CHECK_REASONING_MODE=off\n", encoding="utf-8")
    # стадийный ключ игнорируется: режим рассуждений один на весь запуск
    for k in C.REASONING_ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    prof = resolve(str(env), stage="ner_check")
    assert (prof.reasoning_mode, prof.thinking_profile) == ("on", "anthropic")
    assert (prof.reasoning_effort, prof.thinking_budget) == ("medium", 4096)
    assert prof.thinking_budget_message == "Хватит размышлять."


def test_reasoning_cli_wins_over_env(env_file, monkeypatch):
    """Канон §7: CLI > os.environ > .env — и по рассуждениям."""
    monkeypatch.setenv("REASONING_MODE", "off")
    monkeypatch.delenv("THINKING_PROFILE", raising=False)
    prof = resolve(env_file, reasoning_mode="on", thinking_profile="ollama")
    assert prof.reasoning_mode == "on" and prof.thinking_profile == "ollama"


def test_profile_layers_reasoning_and_provider(tmp_path, env_file, monkeypatch):
    """Профиль LLM — слой между общим файлом и окружением.

    Рассуждения и выбор провайдера в argv стадии не едут намеренно, поэтому
    читаются из env_data: без слоя профиля переключение режима в интерфейсе
    до запроса не доходило (в дележе этих полей формы нет)."""
    Path(env_file).write_text(
        "HOST=http://common:1/v1\nAPI_KEY=common-key\nMODEL=common-model\n"
        "REASONING_MODE=off\nPROVIDER_ONLY=openai\n", encoding="utf-8")
    (tmp_path / cfg.PROFILES_NAME).write_text(json.dumps({"profiles": [{
        "id": "cloud", "name": "Облако", "values": {
            "REASONING_MODE": "on", "REASONING_EFFORT": "high",
            "THINKING_BUDGET_MESSAGE": "Хватит.",
            "PROVIDER_ORDER": "DeepInfra, Google",
            "PROVIDER_ALLOW_FALLBACKS": "0"}}]}, ensure_ascii=False),
        encoding="utf-8")
    # General — значения общего конфига
    plain = resolve(env_file, thinking_profile="openai")
    assert (plain.reasoning_mode, plain.provider) == (
        "off", {"only": ["openai"]})
    monkeypatch.setenv(cfg.PROFILE_ENV, "cloud")
    prof = resolve(env_file, thinking_profile="openai")
    assert (prof.reasoning_mode, prof.reasoning_effort) == ("on", "high")
    assert prof.thinking_budget_message == "Хватит."
    assert plain.thinking_budget_message == ""
    # профиль перекрывает только свои поля: only из General остаётся
    assert prof.provider == {"order": ["deepinfra", "google"],
                             "only": ["openai"], "allow_fallbacks": False}
    # гибрид без ключа считает рассуждения выключенными: «включено» шлёт уровень
    assert st.reasoning_fields(prof.reasoning_mode, prof.thinking_profile,
                               prof.reasoning_effort or "",
                               prof.thinking_budget) == {
        "reasoning_effort": "high"}
    assert st.reasoning_fields(plain.reasoning_mode, plain.thinking_profile,
                               plain.reasoning_effort or "",
                               plain.thinking_budget) == {
        "reasoning_effort": "none"}


def test_provider_keys_have_no_stage_prefix(env_file, monkeypatch):
    """Ключи выбора провайдера общие: стадийного PROVIDER_ORDER у стадии нет."""
    for k in C.PROVIDER_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROVIDER_ORDER", "yandex")
    prof = resolve(env_file, stage="ner")
    assert prof.provider == {"order": ["yandex"]}


def test_profile_complete_sends_profile_keys(recorder):
    """В тело уходит dict выбранного профиля: у qwen — chat_template_kwargs,
    а не reasoning_effort: чужой ключ строгие серверы считают ошибкой."""
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m",
                         reasoning_mode="on", thinking_profile="qwen",
                         reasoning_effort="low", thinking_budget=2048)
    prof.complete("п")
    assert recorder[0]["reasoning"] == {
        "chat_template_kwargs": {"thinking": True, "enable_thinking": True}}


def test_profile_reasoning_extra_body_wins(recorder, monkeypatch):
    """Свои поля тела уходят после ключей профиля и перекрывают их."""
    monkeypatch.delenv("LLM_EXTRA_BODY_JSON", raising=False)
    raw = '{"reasoning_effort": "max", "top_k": 5}'
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m",
                         reasoning_mode="on", thinking_profile="openai",
                         reasoning_effort="low",
                         env_data={"LLM_EXTRA_BODY_JSON": raw})
    prof.complete("п")
    assert recorder[0]["reasoning"] == {"reasoning_effort": "max", "top_k": 5}


def test_profile_complete_sends_llamacpp_effort_budget_and_message(recorder,
                                                                  monkeypatch):
    """Профиль llama.cpp шлёт reasoning_effort, жёсткий бюджет и текст;
    закрывающий тег размышлений дописывается автоматически по /props."""
    monkeypatch.setattr(st, "_fetch_llamacpp_end_tag",
                        lambda *a, **k: "[/THINK]")
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m",
                         reasoning_mode="on", thinking_profile="llamacpp",
                         reasoning_effort="low", thinking_budget=2048,
                         thinking_budget_message="Хватит размышлять.")
    prof.complete("п")
    assert recorder[0]["reasoning"] == {
        "reasoning_effort": "low",
        "reasoning_budget_enabled": True,
        "reasoning_budget_tokens": 2048,
        "reasoning_budget_message": "Хватит размышлять.[/THINK]"}


def test_profile_reasoning_extra_body_overrides_llamacpp(recorder, monkeypatch):
    """Свои поля тела перекрывают и ключи llama.cpp-профиля."""
    monkeypatch.delenv("LLM_EXTRA_BODY_JSON", raising=False)
    monkeypatch.setattr(st, "_fetch_llamacpp_end_tag",
                        lambda *a, **k: "[/THINK]")
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m",
                         reasoning_mode="on", thinking_profile="llamacpp",
                         thinking_budget=1024,
                         thinking_budget_message="Хватит.",
                         env_data={"LLM_EXTRA_BODY_JSON":
                                   '{"reasoning_budget_tokens": 64}'})
    prof.complete("п")
    assert recorder[0]["reasoning"] == {
        "reasoning_budget_enabled": True,
        "reasoning_budget_tokens": 64,
        "reasoning_budget_message": "Хватит.[/THINK]"}


def test_llamacpp_end_tag_from_template():
    """Закрывающий тег берётся из шаблона модели, а не угадывается один."""
    assert st._llamacpp_end_tag_from_template(
        "[SYSTEM_PROMPT]...[/SYSTEM_PROMPT][THINK]...[/THINK]") == "[/THINK]"
    assert st._llamacpp_end_tag_from_template(
        "<|channel>thought ... <channel|>") == "<channel|>"
    assert st._llamacpp_end_tag_from_template(
        "<|channel|>analysis<|message|>...<|end|>") == "<|end|>"
    assert st._llamacpp_end_tag_from_template(
        "<|START_THINKING|>...<|END_THINKING|>") == "<|END_THINKING|>"
    assert st._llamacpp_end_tag_from_template(
        "<think>...</think>") == "</think>"
    assert st._llamacpp_end_tag_from_template("") == ""
    assert st._llamacpp_end_tag_from_template("обычный шаблон") == ""


def test_llamacpp_props_url_strips_v1():
    assert st._llamacpp_props_url("http://h:1/v1") == "http://h:1/props"
    assert st._llamacpp_props_url("http://h:1/v1/") == "http://h:1/props"
    assert st._llamacpp_props_url("http://h:1") == "http://h:1/props"


class _FakePropsResponse:
    def __init__(self, status: int, body: bytes):
        self.status_code = status
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_lines(self):
        return iter([self.body])


def test_fetch_llamacpp_end_tag_reads_props(monkeypatch):
    """GET /props с ключом авторизации; ответ — chat_template сервера."""
    seen: dict = {}

    def fake_open_get(url, *, headers=None, timeout=0, **kw):
        seen.update(url=url, headers=headers, timeout=timeout)
        return _FakePropsResponse(
            200, b'{"chat_template": "[THINK] x [/THINK]"}')

    monkeypatch.setattr(st, "open_get", fake_open_get)
    assert st._fetch_llamacpp_end_tag("http://h:1/v1", "k") == "[/THINK]"
    assert seen["url"] == "http://h:1/props"
    assert seen["headers"] == {"Authorization": "Bearer k"}


def test_fetch_llamacpp_end_tag_errors_are_empty(monkeypatch):
    """Ошибка /props — не падение стадии, просто без автодополнения."""
    monkeypatch.setattr(st, "open_get",
                        lambda *a, **k: _FakePropsResponse(404, b"{}"))
    assert st._fetch_llamacpp_end_tag("http://h:1/v1") == ""
    monkeypatch.setattr(st, "open_get",
                        lambda *a, **k: _FakePropsResponse(200, b"not json"))
    assert st._fetch_llamacpp_end_tag("http://h:1/v1") == ""


def test_profile_complete_appends_llamacpp_tag_once(recorder, monkeypatch):
    """Тег запрашивается один раз на профиль, даже при нескольких вызовах."""
    calls: list = []

    def fake_fetch(base_url, api_key=""):
        calls.append((base_url, api_key))
        return "[/THINK]"

    monkeypatch.setattr(st, "_fetch_llamacpp_end_tag", fake_fetch)
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m", api_key="k",
                         reasoning_mode="on", thinking_profile="llamacpp",
                         thinking_budget=1024,
                         thinking_budget_message="Хватит.")
    prof.complete("п")
    prof.complete("п")
    assert calls == [("http://h:1/v1", "k")]
    assert all(c["reasoning"]["reasoning_budget_message"]
               == "Хватит.[/THINK]" for c in recorder)


def test_profile_complete_existing_tag_not_duplicated(recorder, monkeypatch):
    """Если тег уже дописан пользователем, /props не нужен."""
    def boom(*a, **k):
        raise AssertionError("/props не должен вызываться")

    monkeypatch.setattr(st, "_fetch_llamacpp_end_tag", boom)
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m",
                         reasoning_mode="on", thinking_profile="llamacpp",
                         thinking_budget=1024,
                         thinking_budget_message="Хватит.[/THINK]")
    prof.complete("п")
    assert recorder[0]["reasoning"]["reasoning_budget_message"] == (
        "Хватит.[/THINK]")


def test_profile_complete_llamacpp_without_tag_keeps_budget(
        recorder, monkeypatch, caplog):
    """Без определённого тега текст не шлётся (сервер закроет блок сам),
    а бюджет остаётся; неудача /props не повторяется на каждый запрос."""
    calls: list = []

    def no_tag(*a, **k):
        calls.append(1)
        return ""

    monkeypatch.setattr(st, "_fetch_llamacpp_end_tag", no_tag)
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m", logger=LOG,
                         reasoning_mode="on", thinking_profile="llamacpp",
                         thinking_budget=2048,
                         thinking_budget_message="Хватит.")
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        prof.complete("п")
        prof.complete("п")
    assert len(calls) == 1
    assert all(c["reasoning"] == {
        "reasoning_budget_enabled": True,
        "reasoning_budget_tokens": 2048} for c in recorder)
    assert any("не удалось определить закрывающий тег" in r.getMessage()
               for r in caplog.records)


def test_profile_complete_llamacpp_without_message_skips_props(
        recorder, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("/props не нужен без текста завершения")

    monkeypatch.setattr(st, "_fetch_llamacpp_end_tag", boom)
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m",
                         reasoning_mode="on", thinking_profile="llamacpp",
                         reasoning_effort="low", thinking_budget=1024)
    prof.complete("п")
    assert recorder[0]["reasoning"] == {
        "reasoning_effort": "low",
        "reasoning_budget_enabled": True,
        "reasoning_budget_tokens": 1024}


# ══════════════════════════════════════════════════════════════════════
# Таймауты, повторы и потоки — один конфиг на конвейер
# ══════════════════════════════════════════════════════════════════════
def test_common_numbers_reach_profile(tmp_path, monkeypatch):
    """Своих дефолтов у стадии нет: STREAM_TIMEOUT и THREADS из общего .env
    доезжают до профиля стадии.

    Раньше стадия молча везла своё число (у проверки перевода стрим равнялся
    таймауту соединения, потоки отличались от скрипта к скрипту), поэтому
    «изменённый параметр» в логе выглядел чужим.
    """
    for k in ("TIMEOUT", "STREAM_TIMEOUT", "MAX_RETRIES", "MAX_TOKENS",
              "THREADS", "TEMPERATURE"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / "nums.env"
    env.write_text("HOST=http://h\nMODEL=m\nTIMEOUT=111\nSTREAM_TIMEOUT=999\n"
                   "MAX_RETRIES=5\nMAX_TOKENS=4096\n"
                   "THREADS=7\nTEMPERATURE=0.1\n",
                   encoding="utf-8")
    prof = resolve(str(env), stage="translate_check_llm")
    assert (prof.timeout, prof.stream_timeout) == (111, 999)
    assert (prof.max_retries, prof.max_tokens) == (5, 4096)
    assert prof.threads == 7
    assert prof.temperature == pytest.approx(0.1)


def test_stream_timeout_zero_means_connection_timeout(tmp_path, monkeypatch):
    """STREAM_TIMEOUT=0 — не «ждать ноль секунд», а то же число, что соединение."""
    for k in ("TIMEOUT", "STREAM_TIMEOUT"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / "t.env"
    env.write_text("HOST=http://h\nMODEL=m\nTIMEOUT=45\nSTREAM_TIMEOUT=0\n",
                   encoding="utf-8")
    prof = resolve(str(env))
    assert (prof.timeout, prof.stream_timeout) == (45, 45)


def test_threads_clamp_to_1_16(env_file):
    """Величина одна на весь конвейер, но поле то же 1–16."""
    assert resolve(env_file, threads=99).threads == 16
    assert resolve(env_file, threads=0).threads == 1


@pytest.mark.parametrize("mode,profile,effort,budget,needle", [
    ("on", "openai", "high", 0, "reasoning_effort=high"),
    ("off", "openai", "", 0, "reasoning_effort=none"),
    ("on", "anthropic", "", 4096, "budget_tokens"),
    ("default", "openai", "", 0, "ключей в запросе нет"),
], ids=["openai-on", "openai-off", "anthropic-budget", "server-default"])
def test_describe_profile_prints_real_keys(mode, profile, effort, budget,
                                           needle):
    """Лог стадии печатает реальные ключи payload, а не пересказ флагов."""
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m",
                         reasoning_mode=mode, thinking_profile=profile,
                         reasoning_effort=effort or None,
                         thinking_budget=budget)
    assert needle in " | ".join(st.describe_profile(prof))


def test_describe_profile_prints_llamacpp_effort_budget_and_message():
    """В логе llama.cpp — реальные ключи уровня, бюджета и текста завершения."""
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m",
                         reasoning_mode="on", thinking_profile="llamacpp",
                         reasoning_effort="low", thinking_budget=2048,
                         thinking_budget_message="Хватит.")
    text = " | ".join(st.describe_profile(prof))
    assert "reasoning_effort=low" in text
    assert "reasoning_budget_enabled=True" in text
    assert "reasoning_budget_tokens=2048" in text
    assert "reasoning_budget_message=Хватит." in text


def test_resolve_profile_logs_config(tmp_path, monkeypatch, caplog):
    """Строки о конфиге пишет resolve_profile — стадия их не дублирует."""
    for k in C.REASONING_ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / "log.env"
    env.write_text("HOST=http://h\nMODEL=m\nREASONING_MODE=on\n"
                   "REASONING_EFFORT=high\n", encoding="utf-8")
    log = logging.getLogger("test.log.profile")
    log.setLevel(logging.INFO)
    with caplog.at_level(logging.INFO, logger=log.name):
        st.resolve_profile(parser_with().parse_args(["--env_file", str(env)]),
                           logger=log)
    text = " | ".join(r.getMessage() for r in caplog.records)
    assert "Сервер: http://h/v1" in text
    # главное: в логе реальный ключ payload, а не «reasoning=off» от пустого флага
    assert "Рассуждения: включены" in text and "reasoning_effort=high" in text


# ══════════════════════════════════════════════════════════════════════
# complete_until: политика повторов одна и она не про исключения
# ══════════════════════════════════════════════════════════════════════
@pytest.fixture()
def answers(monkeypatch):
    """По списку ответов на вызов; None в списке — ошибка LLM."""
    box: dict = {"calls": 0, "want": []}

    def fake(base_url, model, messages, **kw):
        box["calls"] += 1
        return box["want"].pop(0)

    monkeypatch.setattr(st, "stream_chat_completion", fake)
    return box


def _stage(answers, **prof_kw):
    answers["calls"] = 0
    prof = st.LlmProfile(base_url="http://h:1/v1", model="m", **prof_kw)
    return st.Stage(name="translate_check_llm", logger=LOG, profile=prof)


def test_complete_until_repeats_until_found(answers):
    """Пустой результат — не ошибка, а повод спросить ещё раз (1 + attempts)."""
    answers["want"] = [("[]", None), ("[]", None), ('[{"t": 1}]', None)]
    stage = _stage(answers)
    text, err = st.complete_until(stage, "п", label="[p1]", attempts=2,
                                  accept=lambda t: bool(json.loads(t)))
    assert text == '[{"t": 1}]' and err is None and answers["calls"] == 3


def test_complete_until_zero_means_one_request(answers):
    """0 повторов — честный ответ «правок нет» не оплачивается вторым запросом."""
    answers["want"] = [("[]", None)]
    text, err = st.complete_until(_stage(answers), "п",
                                  accept=lambda t: bool(json.loads(t)))
    assert (text, err) == ("[]", None) and answers["calls"] == 1


def test_complete_until_last_answer_wins(answers):
    """Повторы кончились — последний ответ берётся как есть."""
    answers["want"] = [("", None), ("", None)]
    text, err = st.complete_until(_stage(answers), "п", attempts=1)
    assert text == "" and err is None and answers["calls"] == 2


def test_complete_until_error_returns_immediately(answers):
    """Ошибка LLM — сразу наружу: её считает политика MAX_RETRIES."""
    answers["want"] = [(None, "read timeout")]
    text, err = st.complete_until(_stage(answers), "п", attempts=5)
    assert (text, err) == (None, "read timeout") and answers["calls"] == 1


# ══════════════════════════════════════════════════════════════════════
# проверка промпт-файла (--check-prompt): вердикт вместо запроса
# ══════════════════════════════════════════════════════════════════════

_PC_CONTRACT = (
    ("prompt_pass1", "первый проход", ("chunk_text",)),
    ("prompt_pass2", "второй проход", ("chunk_text", "ner_json")),
)


def test_add_check_prompt_arg_default_none():
    """Флаг есть у стадий с промптом; по умолчанию его нет (обычный запуск)."""
    ap = argparse.ArgumentParser()
    st.add_check_prompt_arg(ap)
    assert ap.parse_args([]).check_prompt is None
    assert ap.parse_args(["--check-prompt", "tmp/pc.json"]).check_prompt \
        == "tmp/pc.json"


def test_check_prompt_writes_result_and_skips_llm(tmp_path, monkeypatch,
                                                  capsys):
    """--check-prompt: вердикт в файл, профиль не разрешается, логов стадии
    нет, предупреждения — только stderr предпросмотра."""
    def _boom(*a, **kw):
        raise AssertionError("профиль LLM в режиме проверки не нужен")

    monkeypatch.setattr(st, "resolve_profile", _boom)
    pf = tmp_path / "prompts" / "ner_prompt.txt"
    pf.parent.mkdir(parents=True)
    pf.write_text("<prompt_pass1>\n{chunk_text}\n</prompt_pass1>\n",
                  encoding="utf-8")
    out = tmp_path / "tmp" / "prompt_check.json"
    args = argparse.Namespace(check_prompt=str(out), prompt_file=str(pf))
    assert st.check_prompt(args, "ner", _PC_CONTRACT) is True
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["state"] == "file" and data["tags"] == ["prompt_pass1"]
    assert any("<prompt_pass2>" in x for x in data["problems"])
    assert not (tmp_path / "logs").exists()  # логов запусков нет
    assert "prompt_pass2" in capsys.readouterr().err


def test_check_prompt_refuses_to_overwrite_source(tmp_path, capsys):
    """--check-prompt, указывающий на сам промпт, файл не трогает.

    PATH — файл ОТЧЁТА, а промпт берётся из --prompt_file; перепутать их
    легко, и вердикт затирал проверяемый шаблон: стадия молча теряла
    промпт, получая JSON с «тег не найден»."""
    pf = tmp_path / "prompts" / "ner_prompt.txt"
    pf.parent.mkdir(parents=True)
    src = "<prompt_pass1>\n{chunk_text}\n</prompt_pass1>\n"
    pf.write_text(src, encoding="utf-8")
    args = argparse.Namespace(check_prompt=str(pf), prompt_file=str(pf))
    assert st.check_prompt(args, "ner", _PC_CONTRACT) is True
    assert pf.read_text(encoding="utf-8") == src, "промпт затёрт отчётом"
    assert "файл не тронут" in capsys.readouterr().err


def test_check_prompt_without_flag_is_noop():
    """Флага нет — обычный запуск: ничего не пишется, main() продолжает работу."""
    args = argparse.Namespace(check_prompt=None, prompt_file="prompts/x.txt")
    assert st.check_prompt(args, "ner", _PC_CONTRACT) is False


def test_complete_until_log_names_retries_not_attempts(answers, caplog):
    """Строка повтора называет НОМЕР ПОВТОРА, а не номер запроса.

    Было «повтор 2/3» при `RETRY_EMPTY=2`: читается как «попытка 2 из 3»,
    то есть как настройка `MAX_RETRIES` («Попыток запроса к LLM»), хотя это
    другая величина — дополнительные запросы при отсутствии правок. Своих
    повторов здесь ровно два, значит и предел — «из 2».
    """
    answers["want"] = [("[]", None), ("[]", None), ("[]", None)]
    stage = _stage(answers)
    with caplog.at_level(logging.INFO, logger=LOG.name):
        st.complete_until(stage, "п", label="[check]", attempts=2,
                          accept=lambda t: bool(json.loads(t)))
    lines = [r.getMessage() for r in caplog.records if "повтор" in r.getMessage()]
    assert lines[0].endswith("повтор 1 из 2"), lines
    assert lines[1].endswith("повтор 2 из 2"), lines
    # номера запросов (2 и 3) в строке не появляются
    assert all("/3" not in ln for ln in lines), lines


def test_complete_until_log_names_concrete_reason(answers, caplog):
    """Строка повтора называет КОНКРЕТНУЮ причину, а не перечень правил.

    Общее `note` перечисляло сразу три варианта («пустой массив,
    нераспарсенный ответ или отклонённые валидацией»), и по логу нельзя
    было понять, что случилось: модель честно ответила «правок нет» или
    вернула обрывок JSON, который лечится правкой промпта.
    """
    answers["want"] = [("", None), ("", None)]
    with caplog.at_level(logging.INFO, logger=LOG.name):
        st.complete_until(
            _stage(answers), "п", label="[check]", attempts=1,
            note="правок нет",
            detail=lambda t: "ответ не разобран как JSON-массив")
    lines = [r.getMessage() for r in caplog.records if "повтор" in r.getMessage()]
    assert lines and "ответ не разобран как JSON-массив" in lines[0], lines
    assert "пустой массив" not in lines[0], lines


def test_complete_until_detail_failure_does_not_break_stage(answers, caplog):
    """Сломанный `detail` не роняет стадию: объяснение — не работа."""
    answers["want"] = [("", None), ("", None)]

    def boom(_t):
        raise RuntimeError("объяснение сломалось")

    with caplog.at_level(logging.INFO, logger=LOG.name):
        text, err = st.complete_until(_stage(answers), "п", attempts=1,
                                      note="правок нет", detail=boom)
    assert (text, err) == ("", None)
    lines = [r.getMessage() for r in caplog.records if "повтор" in r.getMessage()]
    assert lines and "правок нет" in lines[0], lines
