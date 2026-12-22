#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Тесты реестра настроек `core/settings.py` — одного места истины.

Здесь три вещи: целостность реестра (ключи, имена, типы), совпадение его
метаданных и дефолтов с тем, что сегодня описано в `web/stages.py` (иначе
реестр становится вторым источником, а не первым), и чтение/запись общего
.env (слои, санитайзер, удаление пустого файла).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core import settings as S

#: входные файлы стадий: поле формы запуска, но и настройка тоже
#: (страница «Настройки» — общее значение по умолчанию для всех книг)
RUN_NAMES = {
    "input", "file", "action", "replacements", "cover", "epub_meta",
    "donate_file", "prompt_file",
}
#: диапазон глав — параметр запуска вне реестра: своих стадийных ключей нет
RANGE_NAMES = ("start", "end")
RANGE_STAGES = {"pipeline", "ner", "ner_check", "translate_check",
                "translate_check_llm", "compile", "wiki",
                "batch_replace"}
# старые имена LLM-полей стадий, которые свёрнуты в одну общую настройку
ALIAS = {"retries": "max_retries", "jobs": "threads"}
# поле выбора профиля LLM — не настройка реестра: состояние браузера стадии
PROFILE = "profile"
LLM_FIELDS = {"host", "model", "api_key", "temperature", "timeout",
              "stream_timeout", "max_retries", "retries", "max_tokens",
              "threads", "jobs"}
# то, что осталось параметрами запуска (не настройки): сверяем полноту
LLM_NAMES = {
    "host", "api_key", "model", "timeout", "stream_timeout", "max_retries",
    "max_tokens", "temperature", "threads",
    "reasoning_mode", "thinking_profile", "reasoning_effort", "thinking_budget",
    "thinking_budget_message", "llm_extra_body_json",
    # выбор провайдера — тоже общие LLM-ключи: маршрут относится к модели
    "provider_order", "provider_only", "provider_ignore",
    "provider_allow_fallbacks", "provider_country",
}


def norm(field_type, value) -> str:
    """Значение в форме сравнения: bool → «True»/«False», прочее — строка."""
    if field_type == "bool":
        if isinstance(value, bool):
            return str(value)
        return str(str(value or "").strip().lower() in ("1", "true", "yes", "on"))
    return str(value if value is not None else "")


# ════════════════════════════════════════════════════════════════════
# целостность реестра
# ════════════════════════════════════════════════════════════════════

def test_groups_shape():
    """Субвкладки и блоки: непустые, id уникальны, стадия-владелец есть.

    Настройки самого веб-сервера остаются в реестре последними блоками первой
    субвкладки — из них читает дефолты запуска сам сервер (web_values()), но на
    страницу они больше не попадают: это конфигурация машины, а не книги, и
    применяются только после перезапуска (см. test_server_blocks_hidden).
    """
    assert [g.id for g in S.groups()] == [
        "llm", "transfer", "glossary", "checks", "book"]
    ids = [b.id for g in S.groups() for b in g.blocks]
    assert len(ids) == len(set(ids)), "id блоков повторяются"
    assert [b.id for b in S.groups()[0].blocks][-2:] == ["server_net", "server_run"]
    for g in S.groups():
        assert g.title and g.blocks
        for b in g.blocks:
            assert b.title and b.settings


def test_payload_marks_llm_blocks():
    """Профиль LLM перекрывает поля только LLM-блоков, а не весь экран: у
    блока стоит флаг, по нему SPA и подставляет значения профиля."""
    payload = S.groups_payload()
    llm = {b["id"]: b.get("llm") for g in payload for b in g["blocks"]}
    assert {b for b in llm if llm[b]} == set(S.LLM_BLOCKS)


def test_provider_block_explains_itself():
    """Карточка «Выбор провайдера» объясняет себя сама: кому она нужна, что
    такое «запасные провайдеры» и чем разделять список — иначе это набор незнакомых
    ключей роутера. Справочные данные при этом остаются в справке."""
    blk = next(b for b in S.groups()[0].blocks if b.id == "llm_provider")
    assert [s.key for s in blk.settings] == [
        "PROVIDER_ORDER", "PROVIDER_ONLY", "PROVIDER_IGNORE",
        "PROVIDER_ALLOW_FALLBACKS", "PROVIDER_COUNTRY",
    ]
    assert "RouterAI" in blk.note and "OpenRouter" in blk.note
    assert "не читает" in blk.note  # локальный сервер их не касается
    assert "Справка" in blk.note  # детали — там, карточка не справочник
    labels = {s.key: s.label for s in blk.settings}
    assert labels["PROVIDER_ALLOW_FALLBACKS"] == (
        "Запасные провайдеры (allow_fallbacks)")
    helps = {s.key: s.help for s in blk.settings}
    assert "запятая" in helps["PROVIDER_ORDER"]  # чем разделять список
    assert "пробел" in helps["PROVIDER_ORDER"]
    assert "с приоритетом" in helps["PROVIDER_ALLOW_FALLBACKS"]
    assert "резервных" in helps["PROVIDER_COUNTRY"]


def test_payload_blocks_carry_note():
    """Пояснение блока доезжает до SPA вместе с карточкой (иначе SPA его не
    выведет), но только у блоков с пояснением: пустая строка не нужна."""
    payload = {b["id"]: b for g in S.groups_payload() for b in g["blocks"]}
    assert payload["llm_provider"]["note"].startswith("только для роутеров")
    assert not payload["llm_conn"].get("note")


def test_api_key_field_points_at_key_page():
    """У поля ключа есть адрес, где его берут: ссылка под полем, а не значение.

    Сам ключ API-ключа остаётся пустым дефолтом, в `.env` подпись не пишется, а
    подпись ссылки строится из метки поля («Получить API-ключ»)."""
    field = S.BY_KEY["API_KEY"].form_field()
    assert field["doc"] == "https://routerai.ru/p/D7G6RUQ5"
    assert field["secret"] is True and field["default"] == ""
    # адрес — только у поля ключа: остальные поля берутся со своего сервера
    assert [s.key for s in S.SETTINGS if s.doc] == ["API_KEY"]
    assert "https://routerai.ru" not in S.defaults()
    payload = S.block_payload("llm_conn")
    assert payload["fields"][1]["doc"] == field["doc"]
    assert "doc" not in payload["values"]


def test_server_blocks_hidden_from_page():
    """Веб-сервер со страницы настроек убран полностью: у своей машины нет
    места рядом с настройками книги (применяется только после перезапуска),
    но в реестре и в .env ключи WEB_* остаются."""
    payload = S.groups_payload()
    assert not set(S.SERVER_BLOCKS) & {b["id"] for g in payload
                                       for b in g["blocks"]}
    assert [g["id"] for g in payload] == [g.id for g in S.GROUPS]
    # ключи живы: лаунчер читает их из реестра, а не из своего второго списка
    assert [s.key for s in S.web_settings()][:4] == [
        "WEB_HOST", "WEB_PORT", "WEB_AUTH", "WEB_TOKEN"]


def test_glossary_check_lives_with_checks():
    """Проверка глоссария — стадия проверки, а не часть глоссария: блок живёт
    на субвкладке «Проверки», сама субвкладка глоссария — только создание."""
    by_group = {g.id: [b.id for b in g.blocks] for g in S.GROUPS}
    assert by_group["glossary"] == ["ner"]
    assert by_group["checks"][0] == "ner_check"
    # порядок стадий той же субвкладки не поменялся
    assert by_group["checks"][1] == "translate_check"


def test_web_values_layers():
    """web_values(): реестр → общий .env → окружение (тот же порядок, что и у
    остальных настроек); ключи — имена полей, числа и булевы — типизированы."""
    vals = S.web_values()
    assert list(vals) == [s.name for s in S.web_settings()]
    assert vals["web_host"] == "127.0.0.1" and vals["web_port"] == 8756
    assert vals["web_auth"] is False and vals["web_projects_dir"] == ""


def test_keys_unique():
    keys = [s.key for s in S.SETTINGS]
    assert len(keys) == len(set(keys)), "дубль ключа в реестре"


@pytest.mark.parametrize("key", sorted(s.key for s in S.SETTINGS))
def test_setting_key_matches_owner(key):
    """Ключ стадийной настройки — с префиксом стадии, общей — без него."""
    s = S.BY_KEY[key]
    if s.stage:
        assert key.startswith(f"{s.stage.upper()}_")
        assert s.key == f"{s.stage.upper()}_{s.name.upper()}"
    else:
        assert s.key == s.name.upper()


@pytest.mark.parametrize("kind", sorted({s.type for s in S.SETTINGS}))
def test_types_are_known(kind):
    assert kind in ("text", "number", "bool", "select", "textarea", "files",
                    "password", "hidden"), f"неизвестный тип поля {kind}"


def test_selects_have_options():
    for s in S.SETTINGS:
        if s.type == "select":
            assert s.options, f"{s.key}: select без вариантов"


def test_noenv_fields_are_hidden():
    """Чипсы (типы/поля) — состояние UI: скрытый тип и в .env не пишется."""
    assert {s.key for s in S.SETTINGS if s.noenv} == {
        "PIPELINE_NER_FIELDS", "NER_CHECK_TYPES", "NER_CHECK_FIELDS",
        "WIKI_TYPES"}
    for s in S.SETTINGS:
        if s.noenv:
            assert s.type == "hidden", f"{s.key}: noenv без type=hidden"


def test_llm_block_is_global():
    """LLM-настройки — общие: одна модель, одна параллельность, ретраи."""
    assert sorted(S.llm_values()) == sorted(LLM_NAMES)
    for name in LLM_NAMES:
        s = next(x for x in S.SETTINGS if x.name == name and not x.stage)
        assert s.stage == "", f"{name}: у LLM-настройки появился стадийный владелец"


def test_threads_single_value():
    """Потоки — одна величина на конвейер (была: 1 у ner_check, 4 у других)."""
    assert S.BY_KEY["THREADS"].default == "4"
    assert "threads" not in S.defaults("ner_check")


def test_tokenizer_setting_is_gone(tmp_path):
    """Счёт объёма один — встроенная оценка: выбора токенизатора в реестре нет.

    Ключ `TOKENIZER` и механизм динамических select-опций (его подмешивала
    только настройка токенизатора) убраны вместе с core/tokenize.py. Старый
    ключ в пользовательском .env игнорируется молча: реестр читает только свои
    ключи, отдельной миграции не нужно."""
    import dataclasses

    env = tmp_path / ".env"
    env.write_text("TOKENIZER=estimate\n", encoding="utf-8")
    assert "TOKENIZER" not in S.BY_KEY
    assert "dynamic" not in {f.name for f in dataclasses.fields(S.Setting)}
    assert "dynamic" not in S.BY_KEY["THREADS"].form_field()
    assert "tokenizer" not in S.llm_values(env_path=str(env))
    assert "tokenizer" not in S.defaults("translate_check")


def test_block_titles_are_stage_titles():
    """Карточка стадии на «Настройках» называется ровно как её запуск.

    Название стадии живёт в ОДНОМ месте (core.settings.STAGE_TITLES): пока оно
    было записано дважды, один прогон звался то «Глоссарий (NER)», то «Создание
    глоссария (LLM)», и карточка не узнавалась в списке запусков. Блоки самого
    веб-сервера — не стадии, у них свои названия."""
    from web.stages import STAGE_SPECS

    for b in (x for g in S.GROUPS for x in g.blocks):
        if b.id in S.LLM_BLOCKS or b.id in S.SERVER_BLOCKS:
            assert b.title and "(" not in b.id
            continue
        if b.id == "history":
            # блок настроек истории: не стадия, а общий блок на субвкладке
            # «Книга и файлы» (события автоточек)
            assert b.title
            continue
        assert b.id in S.STAGE_TITLES, f"блок {b.id} не стадия и не LLM/server"
        assert b.title == S.STAGE_TITLES[b.id], b.id
        assert STAGE_SPECS[b.id]["title"] == b.title, (
            f"{b.id}: карточка «{b.title}» ≠ запуск "
            f"«{STAGE_SPECS[b.id]['title']}»")


def test_stage_names_are_the_registry_owners():
    assert set(S.STAGES) == {
        "epub", "ner", "ner_check", "pipeline", "translate_check",
        "translate_check_llm", "wiki", "compile",
        "batch_replace"}


# ════════════════════════════════════════════════════════════════════
# реестр vs спеки стадий: один источник, а не второй
# ════════════════════════════════════════════════════════════════════

# Настройки, которые живут только в реестре: в форме стадии их нет, они
# правятся на странице «Настройки» (у конвейера это порог и n-граммы поиска
# терминов — руками в .env их не задают).
REGISTRY_ONLY = {"pipeline": (3, ["ner_threshold", "ner_ngram"])}


@pytest.mark.parametrize("stage", sorted(S.STAGES))
def test_registry_matches_stage_specs(stage):
    """Поля стадии в реестре равны тому, что описано в спеке."""
    from web.stages import STAGE_SPECS

    spec = STAGE_SPECS[stage]
    spec_names = [f["name"] for f in (spec.get("fields") or [])
                  if f["name"] not in LLM_FIELDS and f["name"] != PROFILE]
    at, extra = REGISTRY_ONLY.get(stage, (len(spec_names), []))
    expected = spec_names[:at] + extra + spec_names[at:]
    assert [s.name for s in S.stage_fields(stage)] == expected, \
        f"{stage}: порядок полей формы разошёлся с реестром"
    reg = {s.name: s for s in S.stage_fields(stage)}
    checked = 0
    for f in spec.get("fields") or []:
        name = f["name"]
        if name in LLM_FIELDS or name == PROFILE:
            continue
        got = reg.get(name)
        assert got is not None, f"{stage}.{name}: поля нет в реестре"
        checked += 1
        for k in ("label", "type", "min", "max", "step", "dir"):
            if k in f:
                assert str(f[k]) == str(getattr(got, k, "")), \
                    f"{stage}.{name}.{k}: спека {f[k]!r} ≠ реестр"
        assert tuple(f.get("options") or ()) == tuple(got.options or ()), \
            f"{stage}.{name}.options"
        assert {str(k): str(v) for k, v in (f.get("labels") or {}).items()} == \
            {str(k): str(v) for k, v in got.labels.items()}, \
            f"{stage}.{name}.labels"
        assert norm(f.get("type"), f.get("default")) == \
            norm(got.type, got.default), \
            f"{stage}.{name}: дефолт спеки {f.get('default')!r} ≠ реестр"
    assert checked + len(extra) == len(reg), (
        f"{stage}: в реестре {len(reg)} полей, в спеке сверено {checked} "
        f"(+{len(extra)} реестровых)")


def test_llm_stage_fields_are_uniform():
    """LLM-поля у стадий с моделью — ОДНИ на всех и в одном порядке.

    Раньше на каждую стадию был свой список: у ner ехал «retries», у
    конвейера — «jobs», --stream_timeout ни у кого не ехал и в сборке argv
    приравнивался к таймауту соединения. Страж не даёт спискам снова
    разъехаться: набор один, имена канонические (core.stage.add_llm_args).
    """
    sets = {stage: tuple(fields) for stage, fields in
            S.STAGE_LLM_FIELDS.items() if fields}
    assert len(set(sets.values())) == 1, (
        f"LLM-поля стадий разошлись: "
        + "; ".join(f"{s}={list(f)}" for s, f in sorted(sets.items())))
    fields = next(iter(sets.values()))
    # имена только канонические: старые «retries»/«jobs» в формах стадий больше
    # не появляются (они живы только как псевдонимы флагов CLI)
    assert not set(fields) & set(ALIAS), f"устаревшие имена в наборе: {fields}"
    for name in ("stream_timeout", "max_tokens", "threads"):
        assert name in fields, f"общее поле {name} выпало из набора стадий"


@pytest.mark.parametrize("stage", sorted(
    s for s, f in S.STAGE_LLM_FIELDS.items() if f))
def test_stage_argv_carries_full_llm_flag_set(stage, monkeypatch):
    """Сборка argv отдаёт стадии ВЕСЬ общий набор LLM-флагов, а не его часть.

    Каждый общий ключ — своим distinctive-значением: так видно, что он доехал
    до argv своим флагом, а не совпал с чужим числом (историческая болячка:
    --stream_timeout молча приравнивался к таймауту соединения).
    """
    import web.stages as W
    want = {"TEMPERATURE": "0.5", "TIMEOUT": "301", "STREAM_TIMEOUT": "901",
            "MAX_RETRIES": "5", "MAX_TOKENS": "4096", "RETRY_EMPTY": "2",
            "THREADS": "3", "HOST": "http://общий:9989", "MODEL": "м-из-конфига"}
    for k, v in want.items():
        monkeypatch.setenv(k, v)
    argv = W.build_command(stage, {"profile": S.PROFILE_DEFAULT}, {})
    for name, flag in W._LLM_FLAGS:  # noqa: SLF001 — сверяем сам список
        assert flag in argv, f"{stage}: общего флага {flag} в argv нет"
        # в argv едет значение общего конфига как есть (адрес /v1 допишет
        # resolve_profile уже в скрипте стадии)
        assert argv[argv.index(flag) + 1] == want[name.upper()], \
            f"{stage}: {flag} везёт не значение общего конфига"
    # ключ — не флаг: он уходит в окружение процесса
    assert "--api_key" not in argv


def test_profile_field_is_first_on_llm_stages():
    """Профиль LLM — первое поле формы LLM-стадии (не настройка реестра)."""
    for stage in sorted(S.STAGE_LLM_FIELDS):
        if not S.STAGE_LLM_FIELDS[stage]:
            continue
        fields = S.form_fields(stage)
        assert fields[0]["name"] == PROFILE, f"{stage}: профиль не первое поле"
        f = fields[0]
        assert f["type"] == "select" and f["noenv"] is True
        assert f["default"] == S.PROFILE_DEFAULT, f"{stage}: профиль не General"
        assert f["options"] and f["options"][0] == S.PROFILE_DEFAULT
        assert set(f["labels"]) == set(f["options"]), f"{stage}: подписи профилей"
        assert f["help"], f"{stage}: у поля профиля нет подсказки"


def test_profile_field_absent_on_plain_stages():
    """У стадий без модели поля профиля нет (эпуб/проверка/компиляция/замены)."""
    for stage, fields in S.STAGE_LLM_FIELDS.items():
        if fields:
            continue
        names = {f["name"] for f in S.form_fields(stage)}
        assert PROFILE not in names, f"{stage}: поле профиля не LLM-стадии"


def test_profile_field_tracks_profiles_file(global_env):
    """Варианты и подписи поля — текущие профили: General + созданные."""
    S.profile_create("Домашний", {"MODEL": "gemma/дом"})
    S.profile_create("Облако", {"MODEL": "gemma/облако"})
    f = S.form_fields("ner")[0]
    assert f["options"] == ("general", "p1", "p2")
    assert f["labels"] == {"general": "General", "p1": "Домашний",
                           "p2": "Облако"}
    # General — всегда первый: без выбора стадия идёт на общий конфиг
    assert f["options"].index(S.PROFILE_DEFAULT) == 0


def test_with_llm_takes_profile_from_form(global_env):
    """with_llm разбирает профиль по полям стадии: свой сервер у стадии — это профиль."""
    S.profile_create("Домашний", {
        "HOST": "http://дом:9989", "MODEL": "дом-модель", "THREADS": "9"})
    form = {"start": "1", "end": "5", "profile": "p1"}
    out = S.with_llm("ner", form)
    assert out["host"] == "http://дом:9989" and out["model"] == "дом-модель"
    assert out["threads"] == 9 and out["start"] == "1"
    # без поля — General (значения общего конфига)
    plain = S.with_llm("ner", {"start": "1"})
    assert plain["model"] == S.effective("MODEL")


def test_chapter_range_lives_outside_registry(global_env):
    """Диапазон глав — общий параметр запуска стадии, а не настройка книги."""
    assert set(S.RANGE_STAGES) == RANGE_STAGES
    for stage in sorted(RANGE_STAGES):
        fields = [f for f in S.form_fields(stage) if f["name"] in RANGE_NAMES]
        assert [f["name"] for f in fields] == list(RANGE_NAMES), stage
        assert all(f["noenv"] and f["default"] == "" for f in fields), stage
    assert not S.range_fields("epub"), "разметка epub диапазона не принимает"
    # своих ключей в реестре нет — в общий .env диапазон не пишется вовсе
    assert not [s.key for s in S.SETTINGS if s.name in RANGE_NAMES]
    assert S.write_values({"COMPILE_START": "1", "WIKI_END": "9"}) == []
    # условие режима — у самих полей: ner_check — только RAG, wiki — только главы
    assert S.range_applies("compile", {})
    assert S.range_applies("ner_check", {"passes": "rag"})
    assert not S.range_applies("ner_check", {"passes": "whole"})
    assert S.range_applies("wiki", {"source": "chapters"})
    assert not S.range_applies("wiki", {"source": "file"})


def test_chapter_range_rule():
    """Диапазон глав: конец не меньше начала, оба в пределах книги.

    Одно правило на сервер (этот модуль) и на клиент (UICore.chapterRangeError):
    иначе «64 – 3» доезжал до скрипта и ничего не делал молча."""
    err = S.chapter_range_error
    # пустые поля — не ошибка (вся книга, автоподхват делает форма)
    assert err("", "") == err(None, None) == err("", "5") == ""
    # порядок диапазона
    assert "больше конечной" in err("64", "3")
    assert err("3", "64") == ""
    assert err("7", "7") == ""
    # номер главы
    assert "с 1" in err("0", "5")
    assert "с 1" in err("1", "0")
    # пределы книги: конец и начало не больше последней главы
    assert "в книге всего 601" in err("1", "999", last=601)
    assert "в книге всего 601" in err("602", "999", last=601)
    assert err("1", "601", last=601) == ""
    assert "первая глава книги — 5" in err("3", "64", first=5, last=601)
    # границ нет (глав не нашли) — проверяется только порядок
    assert err("3", "64", first=None, last=None) == ""
    # не число — исключение: это не «диапазон кривой», а непонятный ввод
    for bad in ("abc", "1.5", "-2", "²"):
        with pytest.raises(ValueError, match="нужно целое число"):
            err(bad, "5")


def test_chapter_range_rule_matches_client():
    """Порядок и тексты ошибок те же, что в UICore.chapterRangeError (SPA).

    Клиент и сервер не могут разъехаться: перед запуском проверяет форма,
    после — API; разные правила значили бы «форма пропустила, сервер отверг».
    """
    import subprocess

    script = (
        "const U=require('./web/static/ui-core.js');"
        "const r=(a,b,mn,mx)=>{try{return U.chapterRangeError(a,b,{min:mn,max:mx})}"
        "catch(e){return 'ERR:'+e.message}};"
        "console.log(JSON.stringify(["
        "r('','',undefined,undefined),r('64','3',undefined,undefined),"
        "r('3','64',undefined,undefined),r('0','5',undefined,undefined),"
        "r('1','999',undefined,601),r('3','64',5,601),r('abc','5',undefined,undefined)"
        "]))"
    )
    try:
        out = subprocess.run(
            ["node", "-e", script], cwd=Path(__file__).resolve().parent.parent,
            capture_output=True, text=True, timeout=60, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("node недоступен")
    client = json.loads(out)
    assert client[0] == ""                        # пусто = вся книга
    assert "больше конечной" in client[1]        # 64 – 3
    assert client[2] == ""                        # 3 – 64
    assert "с 1" in client[3]
    assert "в книге всего 601" in client[4]
    assert "первая глава книги — 5" in client[5]
    assert client[6] == "«Начальная глава»: нужно целое число", \
        "не число — ошибка, как на сервере"


def test_run_params_are_regular_settings(global_env):
    """Входные файлы и режим стадии — обычные настройки, а не «только запуск».

    Раньше у них стоял флаг `run`, и `write_values` такие поля не писал: поле
    выглядело редактируемым на странице «Настройки», но правка нигде не
    сохранялась (первым это показал блок «Массовые замены»). Параметр запуска
    в реестре один — диапазон глав, он вне SETTINGS (RANGE_FIELDS).
    """
    assert "run" not in S.Setting.__dataclass_fields__, \
        "флага «только запуск» больше нет"
    names = {s.name for s in S.SETTINGS}
    assert not set(RANGE_NAMES) & names, "диапазон глав живёт вне реестра"
    assert not RUN_NAMES - names
    assert {"start", "cover", "donate_file"} <= {s.name for s in
                                                S.stage_fields("compile")}
    S.write_values({"COMPILE_MODE": "epub", "COMPILE_COVER": "c.png"})
    text = global_env.read_text(encoding="utf-8")
    assert "COMPILE_MODE=epub" in text
    assert "COMPILE_COVER=c.png" in text, "поле запуска — тоже настройка"
    # диапазон глав — единственное, чего в файле быть не может: его нет в
    # реестре вовсе (RANGE_FIELDS), чужие ключи запись игнорирует
    S.write_values({"COMPILE_MODE": "epub", "COMPILE_START": "1"})
    text = global_env.read_text(encoding="utf-8")
    assert "COMPILE_MODE=epub" in text
    assert "COMPILE_START" not in text, "параметр запуска — не настройка"


def test_form_field_shape():
    field = S.BY_KEY["NER_CHUNK_SIZE"].form_field()
    assert field["name"] == "chunk_size"
    assert field["type"] == "number"
    assert field["default"] == S.BY_KEY["NER_CHUNK_SIZE"].default
    assert field["label"].startswith("Размер чанка")
    secret = S.BY_KEY["API_KEY"].form_field()
    assert secret["secret"] is True and secret["type"] == "password"


# ════════════════════════════════════════════════════════════════════
# чтение слоёв
# ════════════════════════════════════════════════════════════════════

def test_effective_falls_back_to_registry(monkeypatch, tmp_path):
    monkeypatch.setenv("WEB_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.delenv("NER_CHUNK_SIZE", raising=False)
    assert S.effective("NER_CHUNK_SIZE") == S._coerce(
        S.BY_KEY["NER_CHUNK_SIZE"], S.BY_KEY["NER_CHUNK_SIZE"].default)
    assert S.file_values() == {}


def test_effective_file_over_registry(monkeypatch, tmp_path):
    env = tmp_path / "shared.env"
    env.write_text("NER_CHUNK_SIZE=1500\n", encoding="utf-8")
    monkeypatch.setenv("WEB_ENV_FILE", str(env))
    monkeypatch.delenv("NER_CHUNK_SIZE", raising=False)
    assert S.effective("NER_CHUNK_SIZE") == 1500
    assert S.stage_values("ner")["chunk_size"] == 1500


def test_env_alias_empty_for_changed_semantics(monkeypatch, tmp_path):
    """Смена смысла ключа не переносится через ENV_ALIAS.

    `TRANSLATE_CHECK_SENSITIVITY_STAGES=7` означал «семь разбросов книги», а
    поле с тем же именем означало бы «допуск 7%» — молча подставленное
    значение врало бы в разы. Такие ключи остаются в старом .env
    нечитаемыми, действуют дефолты реестра.
    """
    assert S.ENV_ALIAS == {}
    env = tmp_path / "shared.env"
    env.write_text("TRANSLATE_CHECK_SENSITIVITY=9\n"
                   "TRANSLATE_CHECK_SENSITIVITY_STAGES=7\n"
                   "TRANSLATE_CHECK_MIN_DELTA_TOKENS=150\n",
                   encoding="utf-8")
    monkeypatch.setenv("WEB_ENV_FILE", str(env))
    for key in ("TRANSLATE_CHECK_SENSITIVITY",
                "TRANSLATE_CHECK_SENSITIVITY_STAGES",
                "TRANSLATE_CHECK_SENSITIVITY_ORIGINAL",
                "TRANSLATE_CHECK_MIN_DELTA_TOKENS",
                "TRANSLATE_CHECK_TOLERANCE_STAGES",
                "TRANSLATE_CHECK_TOLERANCE_ORIGINAL"):
        monkeypatch.delenv(key, raising=False)
    assert S.effective("TRANSLATE_CHECK_TOLERANCE_STAGES") == 5
    assert S.effective("TRANSLATE_CHECK_TOLERANCE_ORIGINAL") == 20
    # новое имя в файле работает как обычно
    env.write_text("TRANSLATE_CHECK_TOLERANCE_ORIGINAL=35\n", encoding="utf-8")
    assert S.effective("TRANSLATE_CHECK_TOLERANCE_ORIGINAL") == 35


def test_effective_env_over_file(monkeypatch, tmp_path):
    env = tmp_path / "shared.env"
    env.write_text("NER_CHUNK_SIZE=1500\n", encoding="utf-8")
    monkeypatch.setenv("WEB_ENV_FILE", str(env))
    monkeypatch.setenv("NER_CHUNK_SIZE", "2000")
    assert S.effective("NER_CHUNK_SIZE") == 2000


def test_empty_file_value_does_not_shadow(monkeypatch, tmp_path):
    """Пустое значение в общем файле — не значение: остаётся реестр."""
    env = tmp_path / "shared.env"
    env.write_text("NER_CHUNK_SIZE=\n", encoding="utf-8")
    monkeypatch.setenv("WEB_ENV_FILE", str(env))
    monkeypatch.delenv("NER_CHUNK_SIZE", raising=False)
    assert S.effective("NER_CHUNK_SIZE") == S._coerce(
        S.BY_KEY["NER_CHUNK_SIZE"], S.BY_KEY["NER_CHUNK_SIZE"].default)


@pytest.mark.parametrize("raw,want", [("1", True), ("true", True), ("ON", True),
                                      ("0", False), ("off", False)])
def test_bool_reading(monkeypatch, tmp_path, raw, want):
    env = tmp_path / "shared.env"
    env.write_text(f"COMPILE_MODE=txt\nNER_CHECK_TYPES=\nWIKI_TOC={raw}\n",
                   encoding="utf-8")
    monkeypatch.setenv("WEB_ENV_FILE", str(env))
    monkeypatch.delenv("WIKI_TOC", raising=False)
    assert S.effective("WIKI_TOC") is want


def test_textarea_newlines_are_literals_in_file(monkeypatch, tmp_path):
    """В .env многострочное — одной строкой с литералом «\\n»."""
    env = tmp_path / "shared.env"
    lit = chr(92) + "n"          # литерал «\n» в одной строке файла
    env.write_text(f"TRANSLATE_CHECK_REGEXP_CHECKS=a{lit}b{lit}\n",
                   encoding="utf-8")
    monkeypatch.setenv("WEB_ENV_FILE", str(env))
    monkeypatch.delenv("TRANSLATE_CHECK_REGEXP_CHECKS", raising=False)
    assert S.effective("TRANSLATE_CHECK_REGEXP_CHECKS") == "a\nb"


# ════════════════════════════════════════════════════════════════════
# запись общего .env
# ════════════════════════════════════════════════════════════════════

@pytest.fixture()
def global_env(monkeypatch, tmp_path):
    """Общий .env во временной папке: писать test-данные в репо нельзя."""
    path = tmp_path / "shared.env"
    monkeypatch.setenv("WEB_ENV_FILE", str(path))
    return path


def test_write_values_keeps_registry_order(global_env):
    S.write_values({"NER_CHUNK_SIZE": "1500", "MODEL": "m/1",
                    "HOST": "http://x/v1"})
    lines = global_env.read_text(encoding="utf-8").splitlines()
    keys = [l.split("=", 1)[0] for l in lines if "=" in l and not l.startswith("#")]
    assert keys == ["HOST", "MODEL", "NER_CHUNK_SIZE"], keys
    assert lines[0].startswith("#")


def test_write_values_empty_removes_file(global_env):
    S.write_values({"MODEL": "m/1"})
    assert global_env.is_file()
    S.write_values({"MODEL": ""})
    assert not global_env.is_file(), "файл без отличий должен быть удалён"


@pytest.mark.parametrize("field,value,want", [
    ("MODEL", "  m/1  ", "m/1"),
    ("MODEL", "a # b", '"a # b"'),
    ("TRANSLATE_CHECK_REGEXP_CHECKS", "a\nb", "a\\nb"),

])
def test_sanitize(global_env, field, value, want):
    assert S.sanitize(S.BY_KEY[field], value) == want


def test_env_roundtrip_special_values(global_env, monkeypatch):
    """JSON с «#», кавычками и обратными слэшами и текст с кавычками
    переживают запись в .env и чтение обратно без потери символов."""
    raw = r'{"a": "x # y", "b": "C:\\tmp", "c": "say \"hi\""}'
    text = 'it\'s # "ok"'
    S.write_values({"LLM_EXTRA_BODY_JSON": raw,
                    "THINKING_BUDGET_MESSAGE": text})
    monkeypatch.delenv("LLM_EXTRA_BODY_JSON", raising=False)
    monkeypatch.delenv("THINKING_BUDGET_MESSAGE", raising=False)
    assert S.effective("LLM_EXTRA_BODY_JSON") == raw
    assert S.effective("THINKING_BUDGET_MESSAGE") == text


def test_profile_values_keep_special_chars(global_env, monkeypatch):
    """Профиль хранит значение как есть, а не в .env-кавычках: иначе JSON с
    «#» при чтении профиля получал бы лишние кавычки и не разбирался."""
    raw = r'{"a": "x # y", "c": "say \"hi\""}'
    text = 'it\'s # ok'
    S.write_values({"LLM_EXTRA_BODY_JSON": raw})
    prof = S.profile_create("JSON", {"LLM_EXTRA_BODY_JSON": raw,
                                     "THINKING_BUDGET_MESSAGE": text})
    assert prof["values"]["LLM_EXTRA_BODY_JSON"] == raw
    assert prof["values"]["THINKING_BUDGET_MESSAGE"] == text
    assert S.profile_values(prof["id"])["LLM_EXTRA_BODY_JSON"] == raw
    # копия профиля/новый профиль из General тоже не оборачивает значение
    copy = S.profile_create("Копия", base_id=prof["id"])
    assert copy["values"]["LLM_EXTRA_BODY_JSON"] == raw
    monkeypatch.delenv("LLM_EXTRA_BODY_JSON", raising=False)
    assert S.layered_values(prof["id"])["LLM_EXTRA_BODY_JSON"] == raw
    # числовое поле профиля форме тоже отдаётся числом, как у General
    S.profile_save_values(prof["id"], {"MAX_TOKENS": "512"})
    assert S.profile_display(prof["id"])["MAX_TOKENS"] == 512


def test_sanitize_escapes_hash_value(global_env):
    s = S.BY_KEY["LLM_EXTRA_BODY_JSON"]
    assert S.sanitize(s, '{"a": "x # y"}') == '"{\\"a\\": \\"x # y\\"}"'


def test_write_skips_noenv_keeps_zero(global_env):
    S.write_values({"WIKI_TOC": True, "WIKI_TOC_LINKS": "",
                    "WIKI_TYPES": ["person"]})
    text = global_env.read_text(encoding="utf-8")
    assert "WIKI_TOC=1" in text
    assert "WIKI_TOC_LINKS" not in text, "пустое значение не пишется"
    assert "WIKI_TYPES" not in text, "чипсы — состояние UI, не конфиг"


def test_groups_payload_masks_secrets(monkeypatch, global_env):
    """Секрет отдаётся маской по точке на символ значения: четыре точки на
    20-символьный ключ выглядели как обрезанный ввод; само значение в SPA
    по-прежнему не ездит."""
    global_env.write_text("API_KEY=secret-token\nWIKI_TOC=1\n", encoding="utf-8")
    monkeypatch.delenv("API_KEY", raising=False)
    payload = {f["name"]: f for g in S.groups_payload()
               for b in g["blocks"] for f in b["fields"]}
    assert payload["api_key"]["value"] == S.MASK_CHAR * len("secret-token")
    assert "secret-token" not in repr(payload)
    # модель не задана в файле → встроенный дефолт реестра, а не пустая строка
    assert payload["model"]["value"] == S.BY_KEY["MODEL"].default


# ════════════════════════════════════════════════════════════════════
# профили LLM: файл рядом с общим .env, значения — только переопределения
# ════════════════════════════════════════════════════════════════════


def test_profiles_file_sits_next_to_env(global_env):
    """Файл профилей — сосед общего .env: один каталог, один постоянный том."""
    assert S.profiles_file() == str(global_env.parent / S.PROFILES_NAME)
    assert not S.profiles_file().endswith(".env")


def test_profiles_general_first_and_builtin(global_env):
    """General — всегда первый и встроенный: его значения и есть общий .env."""
    profs = S.profiles()
    assert profs[0]["id"] == S.PROFILE_DEFAULT
    assert profs[0]["name"] == S.PROFILE_DEFAULT_TITLE and profs[0]["builtin"]
    empty = S.profile_get("")
    assert empty is not None and empty["builtin"] is True
    assert S.profile_get("нет-такого") is None


def test_profile_file_format(global_env):
    """Файл профилей — JSON с англоязычными ключами (entries/values/created),
    значения — ключи реестра; порядок списка = порядок в интерфейсе."""
    S.profile_create("Первый", {"HOST": "http://a:1"})
    S.profile_create("Второй", {"MODEL": "b"})
    import json as _json
    data = _json.loads(global_env.parent.joinpath(S.PROFILES_NAME)
                       .read_text(encoding="utf-8"))
    assert [p["id"] for p in data["profiles"]] == ["p1", "p2"]
    assert set(data["profiles"][0]) == {"id", "name", "values", "created",
                                        "updated"}
    assert data["profiles"][1]["values"] == {"MODEL": "b"}


def test_profiles_sorted_by_name(global_env):
    """Порядок в интерфейсе — алфавит имени (после General), а не порядок
    создания: файл хранит профили как завели, список же ищут глазами по имени.
    NFC и регистр не влияют на порядок."""
    S.profile_create("Ярослав")
    S.profile_create("домашний")
    S.profile_create("Beta")
    names = [p["name"] for p in S.profiles()]
    assert names == [S.PROFILE_DEFAULT_TITLE, "Beta", "домашний", "Ярослав"]
    # файл по-прежнему в порядке создания — сортируется только выдача
    import json as _json
    data = _json.loads(global_env.parent.joinpath(S.PROFILES_NAME)
                       .read_text(encoding="utf-8"))
    assert [p["name"] for p in data["profiles"]] == ["Ярослав", "домашний",
                                                      "Beta"]
    # переименование переставляет профиль в списке
    beta = next(p for p in S.profiles() if p["name"] == "Beta")
    S.profile_rename(beta["id"], "Альфа")
    assert [p["name"] for p in S.profiles()][1] == "Альфа"


def test_profiles_file_dies_with_last_profile(global_env):
    """Последний удалённый профиль убирает файл: пустой llm_profiles.json —
    не состояние, а мусор (тот же закон, что у пустого общего .env)."""
    prof = S.profile_create("Один")
    assert global_env.parent.joinpath(S.PROFILES_NAME).is_file()
    assert S.profile_delete(prof["id"]) is True
    assert not global_env.parent.joinpath(S.PROFILES_NAME).exists()
    assert S.profile_delete(prof["id"]) is False
    assert [p["id"] for p in S.profiles()] == [S.PROFILE_DEFAULT]


def test_profile_create_inherits_general(global_env):
    """Новый профиль без base создаётся значениями General, а не пустой
    формой: «свой сервер» иначе пришлось бы заполнять с нуля. Пустые ключи
    не копируются — они наследуют General и так."""
    S.write_values({"HOST": "http://общий:1", "MODEL": "общая-модель",
                    "MAX_RETRIES": "5"})
    prof = S.profile_create("Облако")
    assert prof["values"]["HOST"] == "http://общий:1"
    assert prof["values"]["MODEL"] == "общая-модель"
    assert prof["values"]["MAX_RETRIES"] == "5"
    assert "API_KEY" not in prof["values"]        # в General пусто
    # стадия с этим профилем видит те же значения
    form = S.llm_form("ner", prof["id"])
    assert form["host"] == "http://общий:1" and form["model"] == "общая-модель"
    # явные значения никто не перетирает
    other = S.profile_create("Дом", {"MODEL": "дом-модель"})
    assert other["values"] == {"MODEL": "дом-модель"}

def test_profile_create_from_selected(global_env):
    """Новый профиль копирует выбранный base: сначала его переопределения,
    потом донаследованные от General. Секрет — настоящий ключ base, но в
    payload он всё равно уходит маской (profile_display)."""
    S.write_values({"HOST": "http://общий:1", "MODEL": "общая-модель",
                    "TEMPERATURE": "0.3", "API_KEY": "ключ-general"})
    base = S.profile_create("Домашний", {"HOST": "http://дом:1",
                                         "API_KEY": "ключ-дом"})
    assert S.profile_values(base["id"]).get("TEMPERATURE") is None
    got = S.profile_create("Копия", base_id=base["id"])
    vals = got["values"]
    assert vals["HOST"] == "http://дом:1"
    assert vals["API_KEY"] == "ключ-дом"
    assert vals["TEMPERATURE"] == "0.3"        # донаследовано от General
    assert vals["MODEL"] == "общая-модель"
    disp = S.profile_display(got["id"])
    assert disp["API_KEY"] == S.MASK_CHAR * len("ключ-дом")
    assert "ключ-дом" not in repr(disp)
    # пустой base трактуется как General (слои: реестр → файл → окружение)
    S.write_values({"HOST": "http://другой:1"})
    from_g = S.profile_create("Из-General", base_id="")
    assert from_g["values"]["HOST"] == "http://другой:1"
    # несуществующий base — тоже General, без падения
    assert S.profile_create("Ещё", base_id="нет-такого")["values"]["HOST"] \
        == "http://другой:1"


def test_profile_save_one_field_keeps_others(global_env):
    """Страница «Настройки» сохраняет поля по одному: ключа в запросе нет —
    сохранённое переопределение остаётся (его не меняли), снимает его только
    пустое значение. До автосохранения страница всегда присылала вкладку
    целиком, и PUT одного поля молча стирал остальные."""
    S.write_values({"HOST": "http://общий:1", "MODEL": "общая-модель",
                    "MAX_RETRIES": "5", "API_KEY": "ключ-general"})
    prof = S.profile_create("Домашний", {"HOST": "http://дом:1",
                                         "MAX_RETRIES": "9",
                                         "API_KEY": "ключ-дом"})
    got = S.profile_save_values(prof["id"], {"MODEL": "дом-модель"})
    vals = got["values"]
    assert vals["MODEL"] == "дом-модель"
    assert vals["HOST"] == "http://дом:1" and vals["MAX_RETRIES"] == "9", vals
    # маска пароля — не правка: сохранённый ключ остаётся своим
    assert vals["API_KEY"] == "ключ-дом"
    # пустое значение переопределение снимает: поле снова наследует General
    got = S.profile_save_values(prof["id"], {"MAX_RETRIES": ""})
    assert "MAX_RETRIES" not in got["values"]
    assert got["values"]["HOST"] == "http://дом:1"


def test_profile_defaults_take_registry_defaults(global_env):
    """Образец нового профиля — эффективные значения, а не только то, что
    записано в общий .env: поле с дефолтом реестра тоже попадает в копию,
    иначе форма нового профиля выглядела бы пустой."""
    S.write_values({"HOST": "http://общий:1"})
    prof = S.profile_create("Копия")
    vals = prof["values"]
    assert vals["HOST"] == "http://общий:1"
    assert vals["THREADS"] == str(S.BY_KEY["THREADS"].default)
    # действительно пустые поля в профиль не пишутся: они наследуют General
    assert "TEMPERATURE" not in vals


def test_profiles_payload_values(global_env):
    """Payload профилей: у General — эффективные значения конфига, у прочих —
    только их переопределения; секрет отдаётся маской."""
    S.write_values({"HOST": "http://общий:1", "API_KEY": "ключ-general"})
    S.profile_create("Домашний", {"MODEL": "дом-модель", "API_KEY": "ключ-дом"})
    got = {p["id"]: p for p in S.profiles_payload()}
    assert set(got) == {S.PROFILE_DEFAULT, "p1"}
    assert got[S.PROFILE_DEFAULT]["values"]["HOST"] == "http://общий:1"
    assert got["p1"]["values"]["HOST"] == ""  # не задан → наследует General
    assert got["p1"]["values"]["MODEL"] == "дом-модель"
    assert got["p1"]["values"]["API_KEY"] == (
        S.MASK_CHAR * len("ключ-дом"))
    assert "ключ-дом" not in repr(got) and "ключ-general" not in repr(got)


# ══════════════════════════════════════════════════════════════════════
# Поля режима стадии: when / when_any / when_set
# ══════════════════════════════════════════════════════════════════════

def _by_name(stage: str) -> dict:
    """Поля формы стадии по имени — то, по чему фильтруется форма запусков."""
    return {s.name: s for s in S.stage_fields(stage)}


def test_applies_when(global_env):
    """when — условие по полю режима из самой формы; пустой режим не режет.

    Порог глоссария у конвейера больше не привязан к режиму: {ner_block}
    есть в запросе всех типов работы, включая полировку, поэтому поле
    видно всегда — условие проверяем на поле, где оно осталось."""
    f = _by_name("pipeline")["chunk_size"]
    assert S.applies(f, {"action": "1"}) is True      # перевод
    assert S.applies(f, {"action": "3"}) is True      # полировка
    assert S.applies(f, {"action": "2"}) is False     # редактура — глава целиком
    assert S.applies(f, {}) is True                   # режим не выбран
    # порог глоссария — общий для всех типов работы
    mc = _by_name("pipeline")["ner_min_count"]
    for action in ("1", "2", "3", "4", "5", "6", "7", "8"):
        assert S.applies(mc, {"action": action}) is True, action


def test_applies_when_any(global_env):
    """when_any — достаточно одного совпадения (маска epub: чанки ИЛИ маски)."""
    f = _by_name("epub")["chunk_mask"]
    assert S.applies(f, {"mode": "chunk", "rename_chapters": False})
    assert S.applies(f, {"mode": "toc", "rename_chapters": True})
    assert not S.applies(f, {"mode": "toc", "rename_chapters": False})


def test_applies_when_all_conditions(global_env):
    """Несколько условий when — И: оглавление wiki нужно только в md-файле."""
    f = _by_name("wiki")["toc"]
    assert S.applies(f, {"format": "md", "as_chapter": False})
    assert not S.applies(f, {"format": "rulate-md", "as_chapter": False})
    assert not S.applies(f, {"format": "md", "as_chapter": True})


def test_applies_when_any_wiki_type(global_env):
    """wiki: тип файлов один на вход и на вики-главу — поле нужно в обоих
    режимах, где его о чём-то спрашивают, и пропадает в чистом txt-режиме."""
    f = _by_name("wiki")["type"]
    assert S.applies(f, {"source": "chapters", "as_chapter": False})
    assert S.applies(f, {"source": "txt", "as_chapter": True})
    assert not S.applies(f, {"source": "txt", "as_chapter": False})


def test_applies_when_set(global_env):
    """when_set — поле-условие непустое: связи wiki считаются только с парами."""
    f = _by_name("wiki")["co_occurrence_top"]
    assert S.applies(f, {"co_occurrence_pairs": "Person:Person"})
    assert not S.applies(f, {"co_occurrence_pairs": "   "})


def test_applies_when_set_bool_field(global_env):
    """when_set у bool-поля — само значение: у чекбокса пустого значения нет,
    поэтому снятая галка читается как «поля не задано», а не как строка «0»."""
    f = _by_name("wiki")["co_occurrence_top"]
    assert S.applies(f, {"co_occurrence_pairs": True})
    assert not S.applies(f, {"co_occurrence_pairs": False})


@pytest.mark.parametrize("value,expected", [
    (True, True), (False, False), (1, True), (0, False),
    ("1", True), ("0", False), (" true ", True), ("TRUE", True),
    ("yes", True), ("on", True), ("no", False), ("false", False),
    ("", False), (None, False), ("   ", False),
])
def test_is_on_single_bool_coercion(value, expected):
    """Булево значение из любого слоя приводится одной функцией реестра."""
    assert S.is_on(value) is expected


def test_applicable_form_gives_bools(global_env):
    """bool-поля формы запусков реестр отдаёт настоящими bool: «0» из браузера
    или общего .env — выключено, а не «не задано»."""
    got = S.applicable_form("ner", {"two_pass": "0", "chunk_size": "5500"})
    assert got["two_pass"] is False and got["chunk_size"] == "5500"
    got = S.applicable_form("ner", {"two_pass": "1"})
    assert got["two_pass"] is True


def test_applicable_form_drops_other_modes_fields(global_env):
    """Из формы стадии уходят поля чужого режима; LLM-конфиг и профиль — нет."""
    got = S.applicable_form("ner_check", {
        "passes": "whole", "types": "Person", "request_budget": "65536",
        "rag_terms": "师父", "rag_budget": "1200", "start": "3", "end": "7",
        "host": "http://x/v1", "threads": "4", "profile": "p1"})
    assert got["types"] == "Person" and got["request_budget"] == "65536"
    for name in ("rag_terms", "rag_budget", "start", "end"):
        assert name not in got, name
    assert got["host"] == "http://x/v1" and got["profile"] == "p1"
    got = S.applicable_form("ner_check", {
        "passes": "rag", "types": "Person", "rag_terms": "师父", "start": "3"})
    assert "types" not in got and got["rag_terms"] == "师父"
    assert got["start"] == "3"


def test_applicable_form_without_mode(global_env):
    """Режим не выбран — резать поля нечем, форма приходит как есть."""
    form = {"types": "Person", "rag_terms": "师父", "start": "1"}
    assert S.applicable_form("ner_check", form) == form


def test_applicable_form_does_not_touch_original(global_env):
    """Фильтр не правит форму вызывающего (значения помнит браузер)."""
    form = {"passes": "whole", "rag_terms": "x"}
    S.applicable_form("ner_check", form)
    assert form["rag_terms"] == "x"


@pytest.mark.parametrize("key", [s.key for s in S.SETTINGS if s.type == "number"])
def test_noempty_only_for_token_fields(key):
    """Пустым не бывает только поле в ТОКЕНАХ: его метка — единственный
    источник единицы (§5), и признак берётся оттуда же."""
    s = S.BY_KEY[key]
    assert s.noempty is ("ТОКЕНЫ" in s.label)


@pytest.mark.parametrize("stage,key", [
    ("pipeline", "PIPELINE_CHUNK_SIZE"), ("ner", "NER_CHUNK_SIZE"),
    ("ner_check", "NER_CHECK_REQUEST_BUDGET"),
    ("translate_check_llm", "TRANSLATE_CHECK_LLM_REQUEST_BUDGET"),
    ("epub", "EPUB_CHUNK_SIZE"), ("wiki", "WIKI_CHUNK_SIZE"),
])
def test_applicable_form_fills_empty_token_field(global_env, stage, key):
    """Стёртое поле в токенах уезжает в запуск дефолтом реестра, а не пустой
    строкой: пустая строка в argv — ошибка argparse на ровном месте."""
    s = S.BY_KEY[key]
    got = S.applicable_form(stage, {s.name: ""})
    assert got[s.name] == str(s.default)
    assert S.applicable_form(stage, {s.name: "   "})[s.name] == str(s.default)
    assert S.applicable_form(stage, {s.name: "42"})[s.name] == "42"


def test_applicable_form_keeps_empty_symbol_field(global_env):
    """Пустое поле в символах/главах — законный смысл («без ограничения»),
    и правило про токены на него не распространяется."""
    assert S.applicable_form("compile", {"chunk_size": ""})["chunk_size"] == ""
    assert S.applicable_form("translate_check", {
        "tolerance_stages": ""})["tolerance_stages"] == ""


def test_token_field_fill_keeps_number(global_env):
    """Заполнение не трогает уже введённое число и не превращает его в текст."""
    got = S.applicable_form("pipeline", {"action": "1", "chunk_size": None})
    assert got["chunk_size"] == "7000"
    got = S.applicable_form("pipeline", {"action": "1", "chunk_size": 9000})
    assert got["chunk_size"] == 9000


# ════════════════════════════════════════════════════════════════════
# round-trip многострочных значений через общий .env
# ════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("key", [s.key for s in S.SETTINGS if s.type == "textarea"])
def test_textarea_defaults_survive_env_roundtrip(global_env, key):
    """Многострочная настройка живёт в .env одной строкой, где перенос —
    литерал «\\n», а обратно перенос разворачивает `display_value`. Поэтому
    внутри самого паттерна перевод строки пишется только как «\\x0a»:
    литерал «\\n» в значении — граница строки, и правило разрезалось пополам
    (со «(?<=\\n)» стадия умирала на «missing ), unterminated subpattern»)."""
    default = str(S.BY_KEY[key].default)
    S.write_values({key: default})
    assert S.effective(key) == default


def test_regexp_checks_default_has_no_literal_newline_inside_rule(global_env):
    """Встроенные правила не содержат литерал «\\n»: иначе их число после
    чтения конфига отличалось бы от числа правил в реестре."""
    raw = str(S.BY_KEY["TRANSLATE_CHECK_REGEXP_CHECKS"].default)
    lines = [l for l in raw.splitlines() if l.strip()]
    assert len(lines) == 6
    assert not any(S.NL_LIT in l for l in lines), \
        f"внутри паттерна перевод строки пишется «\\x0a»: {lines}"
    S.write_values({"TRANSLATE_CHECK_REGEXP_CHECKS": raw})
    assert len([l for l in str(S.effective("TRANSLATE_CHECK_REGEXP_CHECKS")).splitlines()
                if l.strip()]) == 6


def test_translate_check_llm_budget_defaults():
    """Дефолт бюджета проверки перевода LLM — 68000 токенов.

    Числа глав в запросе у стадии больше нет: пакет собирается только по
    бюджету, поэтому поле не возвращается в реестр."""
    assert S.BY_KEY["TRANSLATE_CHECK_LLM_REQUEST_BUDGET"].default == "68000"
    assert "TRANSLATE_CHECK_LLM_CHAPTERS_PER_REQUEST" not in S.BY_KEY
