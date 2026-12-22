#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""core/common.py — полное покрытие: P0-канон (главы, .env, промпты,
текст, NER-поиск), стрим LLM (мок транспорта core/transport.py),
determine_model, логирование, файловые утилиты, детектор зацикливания."""
import json
import os
import re
import threading
import time
import unicodedata
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import common as C  # noqa: E402
from core import transport as T  # noqa: E402
from conftest import SilentLog  # noqa: E402


# ══════════════════════════════════════════════════════════════════════
# parse_chapter_id / format_ranges — канон глав
# ══════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("name,expected", [
    ("00000_1_第1章", 1), ("0000_10_第10章", 10), ("000_100_x", 100),
    ("0_10000_x", 10000), ("00000_1", 1), ("_7_x", 7),
    ("000001_title", 1), ("12_title", 12), ("001_x", 1), ("1_x", 1),
    ("000001", 1), ("7", 7),
    ("chapter 5", None), ("", None), ("第1章", None),
])
def test_parse_chapter_id(name, expected):
    assert C.parse_chapter_id(name) == expected


def test_parse_chapter_id_consistency():
    # все форматы write_section (zeros = 6-len)
    for c in (1, 9, 10, 99, 100, 999, 1000, 9999, 10000, 123456):
        zeros = "0" * max(0, 6 - len(str(c)))
        assert C.parse_chapter_id(f"{zeros}_{c}_第{c}章") == c


def test_format_ranges():
    assert C.format_ranges([1, 2, 3, 5, 6, 7, 8]) == "1-3, 5-8"
    assert C.format_ranges([4]) == "4"
    assert C.format_ranges([]) == "—"


# ══════════════════════════════════════════════════════════════════════
# текст / CJK / n-граммы
# ══════════════════════════════════════════════════════════════════════
def test_get_ngrams():
    assert C.get_ngrams("abcab", 3) == {"abc", "bca", "cab"}
    assert C.get_ngrams("ab", 3) == {"ab"}
    assert C.get_ngrams("", 3) == set()


def test_get_ngrams_strip():
    assert C.get_ngrams("  ABC ", 3) == {"abc"}


def test_normalize_for_search():
    assert C.normalize_for_search("Ци Чжаопин") == C.normalize_for_search("ци  чжаопин!")
    assert C.normalize_for_search("Линь Шуя") != C.normalize_for_search("Линь Шуи")


def test_split_text_smart_limits():
    text = ("АБВ. " * 200 + "\n") * 20  # ~100k символов
    chunks = C.split_text_smart(text, target_tokens=7000, multiplier=1.3)
    hard = int(7000 * 1.3)
    assert all(C.estimate_tokens(c) <= hard + 60 for c in chunks)
    assert sum(len(c) for c in chunks) >= len(text)  # ничего не потеряно


def test_split_text_smart_long_line():
    one_line = ("Предложение номер раз. " * 500) + "\n"  # длиннее hard limit
    hard = int(1000 * 1.2)
    chunks = C.split_text_smart(one_line, target_tokens=1000, multiplier=1.2)
    assert len(chunks) > 1
    # грань: на каждое предложение добавляется « \n», но current_len считает
    # только оценку предложения — реальный чанк чуть больше hard limit
    # запас +10% начисляется и на границы предложений внутри чанка
    assert all(C.estimate_tokens(c) <= hard + 250 for c in chunks)
    assert sum(len(c) for c in chunks) >= len(one_line)


def test_split_text_smart_small():
    assert C.split_text_smart("короткий текст", target_tokens=7000) == ["короткий текст"]


def test_split_text_smart_with_logger_and_flush():
    # несколько строк, каждая меньше hard, но сумма превышает —
    # покрывает flush-ветку по накоплению
    text = "\n".join(f"строка текста номер {i}." for i in range(50))
    chunks = C.split_text_smart(text, target_tokens=100, multiplier=1.5,
                                logger=SilentLog())
    assert len(chunks) > 1
    assert all(C.estimate_tokens(c) <= int(100 * 1.5) + 30 for c in chunks)


# ══════════════════════════════════════════════════════════════════
# estimate_tokens — язык-осведомлённая оценка (ТОКЕНЫ)
# ══════════════════════════════════════════════════════════════════
# Ожидаемые значения сняты с оценщика, калиброванного по токенизатору
# Gemma 4 31b (106 языков, 2,15 млн символов); те же векторы сторожит
# tests/tools/lite-tokens.test.mjs — зеркало Lite обязано совпадать.
@pytest.mark.parametrize("text,expected", [
    ("", 0),                       # пустая строка
    ("   \n  ", 1),                # 7 пробельных символов — почти ноль (0.03)
    ("Привет, мир! Это тестовый русский текст.", 15),
    ("林凡说。", 4),      # CJK: 0.96 на иероглиф и знак конца
    ("こんにちは", 3),             # каны — 0.53/символ
    ("안녕하세요", 4),              # хангыль — 0.71/символ
    ("สวัสดี", 4),                 # тайский — 0.47/символ
    ("Xin chào", 3),      # вьетнамская латиница с диакритикой — 0.29
    ("مرحبا بالعالم", 7),         # арабский — 0.5/символ
    ("नमस्ते दुनिया", 6),          # деванагари — 0.43
    ("Բարև", 4),               # армянский (вне таблицы) — фолбэк 0.73
    ("2026", 5),                   # цифры — 1 токен на цифру
    ("😀🔥", 1),                    # эмодзи — 0.35/символ
])
def test_estimate_tokens_scripts(text, expected):
    assert C.estimate_tokens(text) == expected


def test_estimate_tokens_scripts_ratio():
    # один смысл по длине: иероглиф стоит токен, русский символ — треть
    # токена (замер), поэтому китайский всё ещё втрое объёмнее
    assert C.estimate_tokens("字" * 100) > 2.5 * C.estimate_tokens("ж" * 100)
    # неучтённая письменность считается с запасом против кириллицы
    assert C.estimate_tokens("Բ" * 100) > C.estimate_tokens("ж" * 100)
    # пробельный пробег токенизатор почти не замечает
    assert C.estimate_tokens(" " * 50) < C.estimate_tokens("ж" * 10)


def test_is_cjk():
    assert C.is_cjk("第") and C.is_cjk("あ") and C.is_cjk("한")
    assert not C.is_cjk("Я")
    assert C.is_cjk_string("第1章") and not C.is_cjk_string("Глава 1")


def test_is_cjk_ranges():
    assert C.is_cjk("𠀀")      # расширение B
    assert C.is_cjk("㐀")      # расширение A
    assert C.is_cjk("豈")      # совместимость
    assert not C.is_cjk("")
    assert not C.is_cjk("A")


def test_is_cjk_string_edge():
    assert not C.is_cjk_string("")
    assert not C.is_cjk_string("а第")   # ровно 50% — не больше половины
    assert C.is_cjk_string("第一")


def test_build_smart_regex():
    assert C.build_smart_regex("").search("что угодно") is None
    rx = C.build_smart_regex("Линь Шуй")
    assert rx.search("это Линь   Шуй идёт")
    assert not rx.search("Линь Шуи")


def test_find_exact_match():
    assert C.find_exact_match("Тут есть Линь  Шуй.", "линь шуй")
    assert not C.find_exact_match("текст", "")
    assert not C.find_exact_match("", "термин")
    assert not C.find_exact_match("Линь Шуи", "Линь Шуй")


# ══════════════════════════════════════════════════════════════════════
# extract_term_context — контекст термина из чанка
# ══════════════════════════════════════════════════════════════════════
def test_extract_term_context_cjk():
    text = "李小明走进大殿。殿内站着许多人。李小明微微一笑。"
    ctx = C.extract_term_context(text, "李小明", 300)
    # только предложение с термином, самое длинное из найденных
    assert ctx == "李小明走进大殿。"


def test_extract_term_context_latin():
    text = "John walked into the hall. Many people stood inside. John smiled."
    ctx = C.extract_term_context(text, "John", 300)
    assert ctx == "John walked into the hall."


def test_extract_term_context_whitespace_tolerant():
    # термин с пробелами; в тексте слова разделены по-другому
    # (двойные пробелы/перенос строки) — пробелы схлопываются
    text = "Линь  Шуй шёл домой. Потом Линь\nШуй вернулся."
    ctx = C.extract_term_context(text, "Линь Шуй", 300)
    assert ctx == "Потом Линь Шуй вернулся."


def test_extract_term_context_max_len_trim():
    # длинное предложение без границ — окно вокруг термина
    text = "前 " * 10 + "ТЕРМИН " + "后 " * 10
    ctx = C.extract_term_context(text, "ТЕРМИН", 20)
    assert len(ctx) <= 20 and "ТЕРМИН" in ctx


def test_extract_term_context_single_sentence():
    # соседнее предложение не берётся — только предложение с термином
    text = "Короткое. Второе предложение влезло бы, но не нужно."
    ctx = C.extract_term_context(text, "Короткое", 300)
    assert ctx == "Короткое."


def test_extract_term_context_disabled_and_missing():
    assert C.extract_term_context("текст ТЕРМИН текст", "ТЕРМИН", 0) == ""
    assert C.extract_term_context("текст ТЕРМИН текст", "ТЕРМИН", None) == ""
    assert C.extract_term_context("текст", "ТЕРМИН", 300) == ""  # нет вхождения
    assert C.extract_term_context("", "ТЕРМИН", 300) == ""
    assert C.extract_term_context("текст", "", 300) == ""


def test_extract_term_context_closing_quotes():
    """Закрывающие кавычки/скобки после знака конца — часть предыдущего
    предложения (не начинают следующее)."""
    text = "Он сказал: «Привет, Джон!» И ушёл."
    ctx = C.extract_term_context(text, "Джон", 300)
    assert ctx == "Он сказал: «Привет, Джон!»"
    # кавычка без знака конца внутри — не обрывает предложение
    text2 = "Затем громкий «привет, Джон» разнёсся по залу. Тишина."
    ctx2 = C.extract_term_context(text2, "Джон", 300)
    assert ctx2 == "Затем громкий «привет, Джон» разнёсся по залу."


def test_extract_term_context_multilang_ends():
    """Знаки конца любых языков: арабский ؟, деванагари ।, армянский ։."""
    text = "مرحبا جون كيف حالك. جون ذهب إلى البيت؟"
    ctx = C.extract_term_context(text, "جون", 300)
    assert ctx == "مرحبا جون كيف حالك."
    ctx2 = C.extract_term_context("Сегодня Джон пришёл। Завтра уйдёт.",
                                  "Джон", 300)
    assert ctx2 == "Сегодня Джон пришёл।"  # граница по ।, знак в предложении


def test_extract_term_context_fuzzy_fallback():
    """Точного вхождения нет — нечёткий фолбэк по предложениям
    (n-граммное перекрытие + longest match, порог threshold).
    Напр. «Линь Шуй» найдётся в «Линь-Шуй» (пунктуация вырезана)."""
    text = "Утром Линь-Шуй собрался в дорогу. Погода была ясная."
    # без порога — фолбэк выключен, термин не найден
    assert C.extract_term_context(text, "Линь Шуй", 300) == ""
    ctx = C.extract_term_context(text, "Линь Шуй", 300, threshold=0.75)
    assert ctx == "Утром Линь-Шуй собрался в дорогу."
    # далеко не похожее предложение не берётся
    ctx2 = C.extract_term_context(text, "Чжао Минь", 300, threshold=0.75)
    assert ctx2 == ""


def test_extract_term_context_fuzzy_cjk_exact_only():
    """CJK-термин — только точный поиск (фолбэк не срабатывает)."""
    text = "李晓明走进大殿。"
    assert C.extract_term_context(text, "李小明", 300,
                                  threshold=0.75) == ""
    assert C.extract_term_context(text, "李晓明", 300,
                                  threshold=0.75) == "李晓明走进大殿。"


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("a  b", "a··b"),
        ("\tтаб", "\\tтаб"),   # таб — текстовая метка: ⇥ рендерится стрелкой
        ("a\n\nb", "a⏎\n⏎\nb"),      # перенос остаётся переносом, метка перед ним
        ("a\r\nb", "a␍⏎\nb"),
        ("", ""),
        (None, ""),
        (7, "7"),
        ("·⏎", "·⏎"),                    # уже размеченное не меняется
    ],
)
def test_mark_whitespace(raw, expect):
    r"""Пробелы видимы (·, 	, ␍, ⏎) — предпросмотр и отчёт замен."""
    assert C.mark_whitespace(raw) == expect


def test_trim_rule_left():
    """Правила замен: у «->» срезается только её пробельный хвост;
    пробелы паттерна значимы и внутри, и перед ним."""
    assert C.trim_rule_left("Хунг ") == "Хунг"
    assert C.trim_rule_left(" Хунг") == " Хунг"   # ведущий пробел — часть паттерна
    assert C.trim_rule_left(" +$") == " +$"        # хвостовые пробелы строк
    assert C.trim_rule_left("^  ") == "^  "          # отступ строки
    assert C.trim_rule_left("  $ ") == "  $"          # хвостовые пробелы
    assert C.trim_rule_left("^ ") == "^"              # хвост у стрелки — паддинг
    assert C.trim_rule_left("^ +") == "^ +"            # обычный regex
    assert C.trim_rule_left("") == ""
    assert C.trim_rule_left("   ") == ""


def test_trim_rule_right():
    """Правая часть: паддинг убирается, но « -> » (только пробелы) —
    значимая замена (сжатие пробелов)."""
    assert C.trim_rule_right(" Хун") == "Хун"
    assert C.trim_rule_right("Хун ") == "Хун"
    assert C.trim_rule_right(" ") == " "
    assert C.trim_rule_right("  ") == "  "
    assert C.trim_rule_right("") == ""


def test_loop_detection_patterns():
    ok = "Обычный текст перевода без повторов, просто длинное предложение."
    assert not any(r.search(ok) for r in C._LOOP_RES)
    assert C._LOOP_RES[0].search("аб" * 80)                      # 1–3 симв.
    assert C._LOOP_RES[2].search(("фраза из четырёх слов, ") * 30)  # 16+
    assert C._LOOP_RES[2].search(
        ("очень длинное предложение из шестнадцати символов и более, ") * 12)


# ══════════════════════════════════════════════════════════════════════
# .env / конфигурация серверов
# ══════════════════════════════════════════════════════════════════════
def test_parse_dotenv(tmp_path):
    p = tmp_path / ".env"
    p.write_text('# comment\nLOCAL_HOST="http://h:9989"\nexport X=1\nEMPTY=\n', encoding="utf-8")
    d = C.parse_dotenv(str(p))
    assert d["LOCAL_HOST"] == "http://h:9989"
    assert d["X"] == "1"
    assert C.parse_dotenv(str(tmp_path / "nope.env")) == {}


def test_parse_dotenv_full(tmp_path):
    p = tmp_path / ".env"
    p.write_text(
        "# комментарий\n"
        "\n"
        "export EXPORTED=значение\n"
        "QUOTED=\"в кавычках\"\n"
        "SINGLE='одинарные'\n"
        "без_равенства\n"
        "EMPTY=\n",
        encoding="utf-8")
    data = C.parse_dotenv(str(p))
    assert data["EXPORTED"] == "значение"
    assert data["QUOTED"] == "в кавычках"
    assert data["SINGLE"] == "одинарные"
    assert "без_равенства" not in data
    assert data["EMPTY"] == ""
    assert C.parse_dotenv(str(tmp_path / "нет.env")) == {}
    assert C.parse_dotenv(None) == {}


def test_parse_dotenv_comment_and_dollar(tmp_path):
    """Синтаксис .env (AGENTS §7): `#` вне кавычек — комментарий, в кавычках —
    обычный символ; `${VAR}` не раскрывается (интерполяции сознательно нет)."""
    p = tmp_path / ".env"
    p.write_text(
        "INLINE=значение # комментарий\n"
        'HASH_QUOTED="a # b"\n'
        "DOLLAR=a${OTHER}c\n"
        "OTHER=x\n",
        encoding="utf-8")
    data = C.parse_dotenv(str(p))
    assert data["INLINE"] == "значение"
    assert data["HASH_QUOTED"] == "a # b"
    assert data["DOLLAR"] == "a${OTHER}c"


def test_system_env_file(monkeypatch, tmp_path):
    """system_env_file: WEB_ENV_FILE перекрывает всё (и возвращается даже
    без файла — это цель создания в редакторе «Настроек»); без переменной —
    корневой .env репо, а не .env книги: общий конфиг и файл книги — РАЗНЫЕ
    слои, подъём вверх от папки проекта больше не нужен. Пути нет всегда:
    «файла ещё нет» — не «конфиг не настроен».
    """
    monkeypatch.delenv("WEB_ENV_FILE", raising=False)
    monkeypatch.setattr(C, "_REPO_ROOT", str(tmp_path / "repo"))
    monkeypatch.chdir(tmp_path)
    # ни общего, ни cwd-файла — путь всё равно общий: это цель создания
    assert C.system_env_file() == str(tmp_path / "repo" / ".env")
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    (root / ".env").write_text("HOST=x", encoding="utf-8")
    assert C.system_env_file() == str(root / ".env")
    # cwd с .env — только когда общего файла нет
    (tmp_path / ".env").write_text("A=1", encoding="utf-8")
    assert C.system_env_file() == str(root / ".env")
    (root / ".env").unlink()
    assert C.system_env_file() == str(tmp_path / ".env")
    # WEB_ENV_FILE (Docker: projects/.env в томе) — даже если файла нет
    monkeypatch.setenv("WEB_ENV_FILE", str(tmp_path / "vol" / ".env"))
    assert C.system_env_file() == str(tmp_path / "vol" / ".env")


def test_env_files_single_file(tmp_path, monkeypatch):
    """Файл конфига один: собственного .env у книги нет — подъём вверх
    от папки книги не должен находить её же копию общего файла."""
    monkeypatch.delenv("WEB_ENV_FILE", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(C, "_REPO_ROOT", str(root))
    monkeypatch.chdir(root)
    shared = root / ".env"
    shared.write_text("HOST=http://shared\n", encoding="utf-8")
    book = root / "projects" / "ACTIVE" / "book"
    (book / "chapters").mkdir(parents=True)
    assert C.env_files() == [str(shared)]
    # файл в папке книги — не слой
    (book / ".env").write_text("MODEL=книжная\n", encoding="utf-8")
    assert C.env_files() == [str(shared)]
    assert C.load_env() == {"HOST": "http://shared"}
    # явный --env_file заменяет общий файл собой; несуществующий — слои те же
    one = tmp_path / "manual.env"
    one.write_text("A=1", encoding="utf-8")
    assert C.env_files(explicit=str(one)) == [str(one)]
    assert C.env_files(explicit=str(tmp_path / "нет.env")) == [str(shared)]


def test_get_server_config(monkeypatch):
    """Сервер, ключ и модель — общие ключи; стадийные игнорируются."""
    for k in ("HOST", "API_KEY", "MODEL", "NER_HOST", "NER_MODEL"):
        monkeypatch.delenv(k, raising=False)
    cfg = C.get_server_config({"HOST": "http://h", "MODEL": "m"})
    assert cfg == {"host": "http://h", "api_key": "", "model": "m"}
    # legacy-ключи профилей игнорируются
    assert C.get_server_config({"LOCAL_HOST": "x"})["host"] == ""
    assert C.get_server_config({"HOST": "http://h", "NER_HOST": "http://ner",
                                "NER_MODEL": "нер",
                                "NER_API_KEY": "нер-ключ"}) == {
        "host": "http://h", "api_key": "", "model": ""}
    assert C.get_server_config({}) == {"host": "", "api_key": "", "model": ""}


def test_get_server_config_environment_wins(monkeypatch):
    """Канон §7: os.environ приоритетнее .env (Docker env_file → окружение)."""
    for k in ("HOST", "API_KEY", "MODEL", "NER_HOST"):
        monkeypatch.delenv(k, raising=False)
    cfg = C.get_server_config({"HOST": "http://file", "API_KEY": "fk",
                               "MODEL": "fm"})
    assert cfg == {"host": "http://file", "api_key": "fk", "model": "fm"}
    monkeypatch.setenv("HOST", "http://env")
    monkeypatch.setenv("MODEL", "env-m")
    cfg = C.get_server_config({"HOST": "http://file", "API_KEY": "fk",
                               "MODEL": "fm"})
    assert cfg["host"] == "http://env" and cfg["model"] == "env-m"
    # ключ файла для чужого хоста не подставляется при env-HOST'е
    assert cfg["api_key"] == "fk"
    # стадийный ключ окружения игнорируется: сервер один на весь запуск
    monkeypatch.setenv("NER_HOST", "http://ner")
    assert C.get_server_config({"HOST": "http://file"})["host"] == "http://env"
    # пустые значения окружения = отсутствуют (файл остаётся)
    monkeypatch.setenv("HOST", "  ")
    assert C.get_server_config({"HOST": "http://file"})["host"] == "http://file"


def test_env_overlay(monkeypatch):
    """env_overlay: перечисленные ключи перекрываются непустыми
    значениями os.environ (канон §7: окружение > файл); остальные
    ключи файла не трогаются, лишние из окружения не подмешиваются."""
    for k in ("HOST", "MODEL", "NER_HOST"):
        monkeypatch.delenv(k, raising=False)
    env = {"HOST": "http://file", "MODEL": "fm", "KEY": "v"}
    assert C.env_overlay(env, ["HOST"]) == {
        "HOST": "http://file", "MODEL": "fm", "KEY": "v"}
    monkeypatch.setenv("HOST", "http://env")
    assert C.env_overlay(env, ["HOST"]) == {
        "HOST": "http://env", "MODEL": "fm", "KEY": "v"}
    # пустое значение окружения = отсутствует (файл остаётся)
    monkeypatch.setenv("HOST", "   ")
    assert C.env_overlay(env, ["HOST"])["HOST"] == "http://file"
    # ключ из окружения вне списка не подмешивается; исходный dict
    # не мутируется (стадийные LLM-ключи в список не входят в принципе)
    monkeypatch.setenv("NER_HOST", "http://ner")
    assert C.env_overlay(env, ["HOST"])["HOST"] == "http://file"
    assert env["HOST"] == "http://file"



def test_get_server_config_remote(monkeypatch):
    for k in ("HOST", "API_KEY", "MODEL"):
        monkeypatch.delenv(k, raising=False)
    env = {"HOST": "https://r", "API_KEY": "k", "MODEL": "m"}
    cfg = C.get_server_config(env)
    assert cfg == {"host": "https://r", "api_key": "k", "model": "m"}
    assert C.get_server_config({}) == {"host": "", "api_key": "", "model": ""}


def test_print_env_help(capsys):
    C.print_env_help()
    out = capsys.readouterr().out
    assert "HOST=" in out and "MODEL=" in out and ".env" in out
    assert "LOCAL_HOST=" not in out and "REMOTE_HOST=" not in out


# ══════════════════════════════════════════════════════════════════════
# промпты
# ══════════════════════════════════════════════════════════════════════
def test_load_prompt(tmp_path):
    p = tmp_path / "prompt.txt"
    p.write_text("  промпт с пробелами  \n", encoding="utf-8")
    assert C.load_prompt(str(p)) == "промпт с пробелами"
    assert C.load_prompt(str(tmp_path / "нет.txt")) is None
    assert C.load_prompt(None) is None
    empty = tmp_path / "пусто.txt"
    empty.write_text("   \n", encoding="utf-8")
    assert C.load_prompt(str(empty)) is None


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="под root читается файл с любым режимом — OSError не получить")
def test_load_prompt_oserror(tmp_path):
    p = tmp_path / "закрытый.txt"
    p.write_text("секрет", encoding="utf-8")
    os.chmod(p, 0)
    try:
        assert C.load_prompt(str(p), SilentLog()) is None
    finally:
        os.chmod(p, 0o644)


def test_get_tagged_prompt():
    content = "pre\n<translate>\nTR\n</translate>\n<polish>\nPL\n</polish>"
    assert C.get_tagged_prompt(content, "translate") == "TR"
    assert C.get_tagged_prompt(content, "polish") == "PL"
    assert C.get_tagged_prompt(content, "redact") is None


def test_get_tagged_prompt_edge():
    assert C.get_tagged_prompt("", "translate") is None
    assert C.get_tagged_prompt("без тегов", "translate") is None
    assert C.get_tagged_prompt("<t>\nмногострочно\n</t>", "t") == "многострочно"


# ══════════════════════════════════════════════════════════════════════
# файловые утилиты
# ══════════════════════════════════════════════════════════════════════
def test_atomic_write(tmp_path):
    target = tmp_path / "вложенная" / "папка" / "файл.txt"
    C.atomic_write(str(target), "содержимое")
    assert target.read_text(encoding="utf-8") == "содержимое"
    C.atomic_write(str(target), "замена")
    assert target.read_text(encoding="utf-8") == "замена"
    assert not list(target.parent.glob("*.tmp"))


def test_atomic_write_through_symlink(tmp_path):
    """Симлинк-цель: запись идёт в реальный файл, симлинк сохраняется
    (docker: /app/.env → env.d/.env)."""
    real = tmp_path / "env.d" / ".env"
    real.parent.mkdir()
    real.write_text("HOST=old\n", encoding="utf-8")
    link = tmp_path / ".env"
    link.symlink_to(real)
    C.atomic_write(str(link), "HOST=new\n")
    # симлинк не заменён файлом; цель обновлена
    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == "HOST=new\n"
    assert not list(real.parent.glob("*.tmp"))


def test_atomic_write_failure(tmp_path, monkeypatch):
    target = tmp_path / "файл.txt"

    def boom(*a, **k):
        raise OSError("диск отвалился")

    monkeypatch.setattr(C.os, "replace", boom)
    with pytest.raises(OSError):
        C.atomic_write(str(target), "данные")
    assert not target.exists()
    assert not list(tmp_path.glob("*.tmp"))  # временный файл убран


def test_read_text_safe_cp1251(tmp_path):
    p = tmp_path / "win.txt"
    p.write_bytes("Привет, мир".encode("cp1251"))
    assert C.read_text_safe(str(p)) == "Привет, мир"
    u = tmp_path / "utf.txt"
    u.write_text("Привет", encoding="utf-8")
    assert C.read_text_safe(str(u)) == "Привет"


def test_read_text_safe_gb18030(tmp_path):
    """Китайские GBK/GB18030-исходники не теряются."""
    p = tmp_path / "zh.txt"
    p.write_bytes("第一章 测试".encode("gb18030"))
    assert C.read_text_safe(str(p)) == "第一章 测试"


# ══════════════════════════════════════════════════════════════════════
# прогресс для web (emit_progress / web_progress_enabled)
# ══════════════════════════════════════════════════════════════════════
def test_web_progress_enabled_by_env(monkeypatch):
    monkeypatch.delenv("WEB_PROGRESS", raising=False)
    assert C.web_progress_enabled() is False
    monkeypatch.setenv("WEB_PROGRESS", "1")
    assert C.web_progress_enabled() is True
    monkeypatch.setenv("WEB_PROGRESS", "0")
    assert C.web_progress_enabled() is False


def test_emit_progress_noop_without_env(capsys):
    """CLI-режим (без флага) — stdout пуст, tqdm как раньше."""
    C.emit_progress(3, 10, "Перевод")
    out = capsys.readouterr().out
    assert out == ""


def test_emit_progress_json(monkeypatch, capsys):
    monkeypatch.setenv("WEB_PROGRESS", "1")
    C.emit_progress(3, 10, "Перевод")
    out = capsys.readouterr().out
    assert out.startswith(C.PROGRESS_PREFIX)
    ev = json.loads(out[len(C.PROGRESS_PREFIX):].strip())
    assert ev == {"type": "progress", "label": "Перевод",
                  "done": 3, "total": 10}


def test_emit_progress_total_none(monkeypatch, capsys):
    """total=None → "total": null (неопределённый бар)."""
    monkeypatch.setenv("WEB_PROGRESS", "1")
    C.emit_progress(5, None, "")
    out = capsys.readouterr().out
    ev = json.loads(out[len(C.PROGRESS_PREFIX):].strip())
    assert ev["total"] is None
    assert ev["done"] == 5


def test_emit_progress_flush_and_unicode(monkeypatch, capsys):
    """Кириллица в label без &#39;\u0026#39;ASCII-искажений."""
    monkeypatch.setenv("WEB_PROGRESS", "1")
    C.emit_progress(1, 2, "Проверка глоссария")
    out = capsys.readouterr().out
    assert "Проверка глоссария" in out
    assert r"\u043f" not in out  # ensure_ascii=False


# ══════════════════════════════════════════════════════════════════════
# главы: карта / поиск файла
# ══════════════════════════════════════════════════════════════════════
def test_build_chapter_map(tmp_path):
    (tmp_path / "00000_1_第1章").mkdir()
    (tmp_path / "0000_10_第10章").mkdir()
    (tmp_path / "junk").mkdir()
    m = C.build_chapter_map(str(tmp_path))
    assert set(m) == {1, 10}


def test_build_chapter_map_duplicates_and_files(tmp_path):
    (tmp_path / "00000_1_a").mkdir()
    (tmp_path / "1_b").mkdir()                 # дубль номера 1
    (tmp_path / "5_x").write_text("", encoding="utf-8")  # файл, не папка
    m = C.build_chapter_map(str(tmp_path))
    assert len(m[1]) == 2 and set(m) == {1}
    assert C.build_chapter_map(str(tmp_path / "нет")) == {}


def test_build_chapter_map_order_is_numeric(tmp_path):
    """Порядок ключей — по номеру главы, а не по имени папки.

    Алфавит ставит «00000_100…» раньше «00000_1_…»: «0» < «_». Любой обход
    .items() без своего sorted() начинал с сотых глав (боевая книга: 16
    потоков брали 100–114, а 1–9 ждали конца книги).
    """
    for n in (1, 2, 3, 9, 10, 12, 100, 101, 414):
        (tmp_path / f"00000_{n}_第{n}章").mkdir()
    assert sorted(os.listdir(tmp_path))[0].startswith("00000_100")  # алфавит
    assert list(C.build_chapter_map(str(tmp_path))) == [
        1, 2, 3, 9, 10, 12, 100, 101, 414]


@pytest.mark.parametrize("change", ["rename", "rewrite", "new", "delete"])
def test_dir_fingerprint_sees_any_change(tmp_path, change):
    """Отпечаток каталога видит переименование, правку и удаление файла.

    mtime самого каталога тут не свидетель: переименование внутри и
    перезапись файла его не меняют, а грубая метка времени (FAT) не меняется
    и при добавлении файла — кеши web-слоя брали её и устаревали.
    """
    d = tmp_path / "source"
    d.mkdir()
    f = d / "book.epub"
    f.write_bytes(b"x")
    before = C.dir_fingerprint(d)
    if change == "rename":
        f.rename(d / "book2.epub")
    elif change == "rewrite":
        f.write_bytes(b"y")           # тот же размер
    elif change == "new":
        (d / "meta.yaml").write_text("t: 1\n", encoding="utf-8")
    else:
        f.unlink()
    assert C.dir_fingerprint(d) != before


def test_dir_fingerprint_stable_and_missing(tmp_path):
    """Повторный вызов даёт тот же отпечаток; папки нет — пустой кортеж."""
    d = tmp_path / "prompts"
    d.mkdir()
    (d / "a.txt").write_text("раз", encoding="utf-8")
    (d / "b.txt").write_text("два", encoding="utf-8")
    assert C.dir_fingerprint(d) == C.dir_fingerprint(d)
    assert [row[0] for row in C.dir_fingerprint(d)] == ["a.txt", "b.txt"]
    assert C.dir_fingerprint(tmp_path / "нет") == ()


def test_compile_chapter_texts(tmp_path):
    root = tmp_path / "chapters"
    d1 = root / "00000_1_a"
    d2 = root / "00000_2_b"
    d1.mkdir(parents=True)
    d2.mkdir()
    (d1 / "chapter.txt").write_text("раз\n", encoding="utf-8")
    (d2 / "chapter.txt").write_text("два\n", encoding="utf-8")
    out = tmp_path / "all.txt"
    info = C.compile_chapter_texts(str(root), str(out), want="chapter")
    assert info["written"] == 2 and info["missing"] == []
    assert out.read_text(encoding="utf-8") == "раз\n\nдва\n"
    info2 = C.compile_chapter_texts(str(root), str(tmp_path / "one.txt"),
                                    want="chapter", start=2, end=2)
    assert info2["written"] == 1
    assert (tmp_path / "one.txt").read_text(encoding="utf-8") == "два\n"


def test_compile_chapter_text_in_memory(tmp_path):
    """compile_chapter_text — склейка в память без записи файла."""
    root = tmp_path / "chapters"
    d1 = root / "00000_1_a"
    d2 = root / "00000_2_b"
    d1.mkdir(parents=True)
    d2.mkdir()
    (d1 / "chapter.txt").write_text("раз\n", encoding="utf-8")
    (d2 / "chapter.txt").write_text("два\n", encoding="utf-8")
    text, info = C.compile_chapter_text(str(root), want="chapter")
    assert info["written"] == 2 and info["missing"] == []
    assert text == "раз\n\nдва\n"
    # файл не создаётся
    assert not list(tmp_path.glob("*.txt"))
    # диапазон глав
    text2, info2 = C.compile_chapter_text(str(root), want="chapter",
                                          start=2, end=2)
    assert info2["written"] == 1 and text2 == "два\n"


def test_read_chapter_titles(tmp_path):
    """read_chapter_titles: первая непустая строка файла главы."""
    root = tmp_path / "chapters"
    d1 = root / "00000_1_a"
    d2 = root / "00000_2_b"
    d1.mkdir(parents=True)
    d2.mkdir()
    (d1 / "polished.txt").write_text("\n\nГлава 1 Начало\n\nТекст\n",
                                      encoding="utf-8")
    (d2 / "polished.txt").write_text("Глава 2 Продолжение\n\nТекст\n",
                                      encoding="utf-8")
    titles = C.read_chapter_titles(str(root), want="polished")
    assert titles == {1: "Глава 1 Начало", 2: "Глава 2 Продолжение"}
    # файлов нужного типа нет → пусто (strict_types без fallback)
    assert C.read_chapter_titles(str(root), want="translated") == {}


def test_first_nonempty_line_chunk_cut(tmp_path):
    """Разрез на границе 4096 байт не портит первую строку (utf-8).

    Многобайтовый символ «Ж» переживает границу чанка — декодируется
    ТОЛЬКО первая строка, а не весь буфер (иначе utf-8 падает и
    фолбек cp1251 даёт «Р“Р»Р°РІР°»-кракозябры).
    """
    head = "Глава 1. Проиграл всё\n\n".encode()
    filler = "Текст главы. ".encode() * 120
    buf = head + filler
    assert len(buf) < 4095
    buf += b"x" * (4095 - len(buf))
    buf += "Ж".encode() + "\nхвост".encode()
    p = tmp_path / "polished.txt"
    p.write_bytes(buf)
    assert C._first_nonempty_line(str(p)) == "Глава 1. Проиграл всё"
    # пустые строки перед заголовком — тоже корректно
    p2 = tmp_path / "p2.txt"
    p2.write_bytes(b"\n\n" + head + b"\n")
    assert C._first_nonempty_line(str(p2)) == "Глава 1. Проиграл всё"
    # реально cp1251 — фолбек работает
    p3 = tmp_path / "p3.txt"
    p3.write_bytes("Глава 2. Побить его\n".encode("cp1251"))
    assert C._first_nonempty_line(str(p3)) == "Глава 2. Побить его"


def test_write_chapter_titles(tmp_path):
    """write_chapter_titles: замена первой строки, остальное сохраняется."""
    root = tmp_path / "chapters"
    d1 = root / "00000_1_a"
    d1.mkdir(parents=True)
    (d1 / "polished.txt").write_text("\nГлава 1 Старое\n\nТекст\n",
                                      encoding="utf-8")
    res = C.write_chapter_titles(str(root), "polished", {1: "Глава 1 Новое"})
    assert res["updated"] == [1] and res["missing"] == []
    text = (d1 / "polished.txt").read_text(encoding="utf-8")
    assert text == "\nГлава 1 Новое\n\nТекст\n"
    # отсутствующая глава — в missing, файл не трогается
    res2 = C.write_chapter_titles(str(root), "polished", {2: "Глава 2"})
    assert res2["missing"] == [2]
    # пустой заголовок — missing
    res3 = C.write_chapter_titles(str(root), "polished", {1: "  "})
    assert res3["missing"] == [1]


def test_find_chapter_file_priority(tmp_path):
    d = tmp_path / "00000_1_x"
    d.mkdir()
    (d / "chapter.txt").write_text("zh", encoding="utf-8")
    (d / "polished.txt").write_text("ru", encoding="utf-8")
    (d / "translated.txt").write_text("draft", encoding="utf-8")
    p, w = C.find_chapter_file(str(d), 1, "polished")
    assert p is not None
    assert Path(p).name == "polished.txt" and not w
    p, _ = C.find_chapter_file(str(d), 1, "chapter")
    assert p is not None
    assert Path(p).name == "chapter.txt"
    # fallback: единственный безопасный
    d2 = tmp_path / "00000_2_x"
    d2.mkdir()
    (d2 / "weird_name.txt").write_text("ru", encoding="utf-8")
    (d2 / "translated.txt").write_text("draft", encoding="utf-8")
    p, _ = C.find_chapter_file(str(d2), 2, "polished")
    assert p is not None
    assert Path(p).name == "weird_name.txt"


def test_find_chapter_file_strict_dup(tmp_path):
    d = tmp_path / "c"
    d.mkdir()
    # два файла под один паттерн (^polished\.txt$, IGNORECASE)
    (d / "polished.txt").write_text("б", encoding="utf-8")
    (d / "Polished.txt").write_text("а", encoding="utf-8")
    p, warns = C.find_chapter_file(str(d), 1, "polished", strict=True)
    assert p is None and warns[0].startswith("[FATAL]")
    # без strict — первый по алфавиту + предупреждение
    p, warns = C.find_chapter_file(str(d), 1, "polished")
    assert p is not None
    assert Path(p).name == "Polished.txt"
    assert warns and "КОНФЛИКТ" in warns[0]


def test_find_chapter_file_conflict_with_logger(tmp_path):
    d = tmp_path / "c"
    d.mkdir()
    (d / "polished.txt").write_text("а", encoding="utf-8")
    (d / "Polished.txt").write_text("б", encoding="utf-8")
    log = SilentLog()
    p, warns = C.find_chapter_file(str(d), 1, "polished", logger=log)
    assert p is not None and warns and "КОНФЛИКТ" in warns[0]


def test_find_chapter_file_pattern_cache_same_result(tmp_path):
    """Кеш скомпилированных шаблонов не меняет выбор файла.

    `re.match(pat, …)` со строкой идёт через внутренний кеш `re` на 512
    записей: на книге из 6000 глав своих шаблонов больше, и на каждом обходе
    они перекомпилировались заново (1.5 c из 1.7 на read_chapter_titles).
    Тест держит главное: с кешем находится тот же файл и те же
    предупреждения, в том числе для повторного вызова (попадание в кеш).
    """
    d = tmp_path / "c"
    d.mkdir()
    (d / "chapter1_translated.txt").write_text("п", encoding="utf-8")
    for _ in range(3):  # первый — промах, следующие — попадания
        p, warns = C.find_chapter_file(str(d), 1, "translated")
        assert p is not None
        assert os.path.basename(p) == "chapter1_translated.txt"
        assert warns == []
    # дубли ловятся так же, как без кеша (strict → FATAL): второй файл
    # под ТОТ ЖЕ шаблон — смена регистра (^chapter1_translated\.txt$, IGNORECASE)
    (d / "Chapter1_translated.txt").write_text("п2", encoding="utf-8")
    p, warns = C.find_chapter_file(str(d), 1, "translated", strict=True)
    assert p is None and warns and "FATAL" in warns[0]


def test_find_chapter_file_strict_types_no_fallback(tmp_path):
    d = tmp_path / "c"
    d.mkdir()
    (d / "chapter.txt").write_text("zh", encoding="utf-8")
    p, warns = C.find_chapter_file(str(d), 1, "polished", strict_types=True)
    assert p is None and warns and "fallback" in warns[0]


def test_find_chapter_file_fallback_skips_known_types(tmp_path):
    """Откат не подставляет файл ДРУГОГО типа конвейера.

    На книге с одним `chapter.txt` в папке запрос `polished` возвращал
    оригинал, и удаление перевода в web стирало исходники (boevoy случай:
    три DELETE по 6018 главам оставили 373 файла). Откат существует для
    файлов НЕИЗВЕСТНОГО имени (`weird_name.txt`), а не для подмены типа.
    """
    d = tmp_path / "c"
    d.mkdir()
    (d / "chapter.txt").write_text("zh", encoding="utf-8")
    for want in ("polished", "redacted", "translated"):
        p, _ = C.find_chapter_file(str(d), 1, want)
        assert p is None, f"want={want} подставил {p}"
    # легаси-имя тоже не подставляется под другой запрос
    d2 = tmp_path / "c2"
    d2.mkdir()
    (d2 / "chapter9_polished.txt").write_text("ru", encoding="utf-8")
    p, _ = C.find_chapter_file(str(d2), 9, "chapter")
    assert p is None
    # а своё имя находится без отката
    p, _ = C.find_chapter_file(str(d2), 9, "polished")
    assert p is not None and Path(p).name == "chapter9_polished.txt"
    # откат жив для неизвестного имени (ради него и написан)
    d3 = tmp_path / "c3"
    d3.mkdir()
    (d3 / "weird_name.txt").write_text("ru", encoding="utf-8")
    p, _ = C.find_chapter_file(str(d3), 3, "polished")
    assert p is not None and Path(p).name == "weird_name.txt"


def test_compile_chapter_text_no_type_substitution(tmp_path):
    """Сборка не выдаёт оригинал за перевод (want=polished без polished.txt)."""
    root = tmp_path / "chapters"
    d1 = root / "00000_1_a"
    d2 = root / "00000_2_b"
    d1.mkdir(parents=True)
    d2.mkdir()
    (d1 / "chapter.txt").write_text("第1章 中文\n", encoding="utf-8")
    (d2 / "chapter.txt").write_text("第2章 中文\n", encoding="utf-8")
    (d2 / "polished.txt").write_text("Глава 2 перевод\n", encoding="utf-8")
    text, info = C.compile_chapter_text(str(root), want="polished")
    assert info["written"] == 1
    assert info["missing"] == [1]
    assert text == "Глава 2 перевод\n"


def test_write_chapter_titles_no_type_substitution(tmp_path):
    """Запись заголовка не правит файл чужого типа.

    Вкладка «Главы» с типом `chapter` на папке без `chapter.txt` правила
    через откат `polished.txt`: готовый перевод терял заголовок и получал
    китайский заглавие оригинала.
    """
    root = tmp_path / "chapters"
    d1 = root / "00000_1_a"
    d1.mkdir(parents=True)
    pol = d1 / "polished.txt"
    pol.write_text("Глава 1 Готовая\n\nТекст\n", encoding="utf-8")
    res = C.write_chapter_titles(str(root), "chapter", {1: "第1章 原题"})
    assert res["updated"] == [] and res["missing"] == [1]
    assert pol.read_text(encoding="utf-8") == "Глава 1 Готовая\n\nТекст\n"
    # свой файл правится как раньше
    res = C.write_chapter_titles(str(root), "polished", {1: "Глава 1 Новая"})
    assert res["updated"] == [1] and res["missing"] == []
    assert pol.read_text(encoding="utf-8") == "Глава 1 Новая\n\nТекст\n"


def test_find_chapter_file_blacklist(tmp_path):
    d = tmp_path / "c"
    d.mkdir()
    (d / "raw.txt").write_text("сырьё", encoding="utf-8")
    (d / "итоговый.txt").write_text("текст", encoding="utf-8")
    p, _ = C.find_chapter_file(str(d), 1, "polished")
    assert p is not None
    assert Path(p).name == "итоговый.txt"   # raw в блэклисте


def test_find_chapter_file_ambiguous_safe(tmp_path):
    d = tmp_path / "c"
    d.mkdir()
    (d / "один.txt").write_text("1", encoding="utf-8")
    (d / "два.txt").write_text("2", encoding="utf-8")
    p, warns = C.find_chapter_file(str(d), 1, "polished")
    assert p is None and warns


def test_find_chapter_file_no_dir(tmp_path):
    p, warns = C.find_chapter_file(str(tmp_path / "нет"), 1)
    assert p is None and warns == []


def test_find_chapter_file_chapter_want(tmp_path):
    d = tmp_path / "c"
    d.mkdir()
    (d / "chapter5.txt").write_text("x", encoding="utf-8")
    p, _ = C.find_chapter_file(str(d), 5, "chapter")
    assert p is not None
    assert Path(p).name == "chapter5.txt"


# ══════════════════════════════════════════════════════════════════════
# NER: загрузка и поиск
# ══════════════════════════════════════════════════════════════════════
_NER_SAMPLE = [
    {"term": "陈阳", "aliases": ["陳陽"], "translation": "Чэнь Ян",
     "type": "Person (male)"},
    {"term": "Linh Thuy", "aliases": [], "translation": "Линь Шуй",
     "type": "Person (female)"},
    {"term": "", "translation": "пустой термин пропускается", "type": "x"},
]


def _write_ner(tmp_path):
    p = tmp_path / "ner.json"
    p.write_text(json.dumps(_NER_SAMPLE, ensure_ascii=False), encoding="utf-8")
    return str(p)


def test_load_and_find_ner(tmp_path):
    ner = [
        {"term": "陈阳", "aliases": ["陳陽"], "translation": "Чэнь Ян", "type": "Person (male)"},
        {"term": "Linh Thuy", "translation": "Линь Шуй", "type": "Person (female)"},
    ]
    p = tmp_path / "ner.json"
    p.write_text(json.dumps(ner, ensure_ascii=False), encoding="utf-8")
    data, automaton = C.load_ner_data(str(p), 3, SilentLog())
    assert len(data) == 2
    # CJK-термин найден через alias (точное совпадение)
    s, cnt = C.find_relevant_ner("陳陽 вошёл в зал", data, 0.7, 3,
                                 "term,translation,type", automaton=automaton)
    assert cnt == 1 and "Чэнь Ян" in s
    # не-CJK термин найден в ОРИГИНАЛЬНОМ написании (n-граммы)
    s, cnt = C.find_relevant_ner("Linh Thuy ушла", data, 0.7, 3,
                                 "term,translation,type", automaton=automaton)
    assert cnt == 1
    # translation НЕ является поисковым ключом (историческая семантика:
    # ner-блок собирается по оригинальному тексту)
    s, cnt = C.find_relevant_ner("Линь Шуй ушла", data, 0.7, 3,
                                 "term,translation,type", automaton=automaton)
    assert cnt == 0
    s, cnt = C.find_relevant_ner("ничего нет", data, 0.7, 3,
                                 "term,translation,type", automaton=automaton)
    assert cnt == 0 and s == "[]"


def test_find_relevant_ner_string_count(tmp_path):
    """count-строки в ner.json не ломают поиск и порог (регрессия
    артефакта [FAIL: bad operand type for unary -: 'str'])."""
    ner = [
        {"term": "陈阳", "translation": "Чэнь Ян",
         "type": "Person (male)", "count": "5"},   # строка!
        {"term": "白虎", "translation": "Байху",
         "type": "Creature", "count": 50},
        {"term": "苏星宇", "translation": "Су Синюй",
         "type": "Person (male)", "count": "abc"},  # мусор → 0
    ]
    p = tmp_path / "ner.json"
    p.write_text(json.dumps(ner, ensure_ascii=False), encoding="utf-8")
    data, automaton = C.load_ner_data(str(p), 3, SilentLog())
    # load_ner_data нормализует count к int
    by_term = {d["term"]: d["count"] for d in data}
    assert by_term["陈阳"] == 5 and by_term["白虎"] == 50
    assert by_term["苏星宇"] == 0
    # find_relevant_ner с порогом терпит строки
    s, cnt = C.find_relevant_ner("白虎", data, 0.7, 3,
                                 "term,translation,type",
                                 automaton=automaton, min_count=10)
    assert cnt == 1 and "白虎" in s


def test_find_relevant_ner_min_count(tmp_path):
    """min_count: термины с count ниже порога не попадают в блок."""
    ner = [
        {"term": "陈阳", "translation": "Чэнь Ян", "type": "Person (male)",
         "count": 3},
        {"term": "白虎", "translation": "Байху", "type": "Creature",
         "count": 50},
    ]
    p = tmp_path / "ner.json"
    p.write_text(json.dumps(ner, ensure_ascii=False), encoding="utf-8")
    data, automaton = C.load_ner_data(str(p), 3, SilentLog())
    # порог 10: 陈阳 (3) отсекается, 白虎 (50) остаётся
    s, cnt = C.find_relevant_ner("陈阳 и 白虎", data, 0.7, 3,
                                 "term,translation,type",
                                 automaton=automaton, min_count=10)
    assert cnt == 1 and "白虎" in s and "陈阳" not in s
    # порог 0 (по умолчанию) — оба попадают
    s2, cnt2 = C.find_relevant_ner("陈阳 и 白虎", data, 0.7, 3,
                                   "term,translation,type",
                                   automaton=automaton)
    assert cnt2 == 2 and "陈阳" in s2


def test_load_ner_data_missing_and_broken(tmp_path):
    log = SilentLog()
    data, automaton = C.load_ner_data(str(tmp_path / "нет.json"), 3, log)
    assert data == [] and automaton is None
    bad = tmp_path / "битый.json"
    bad.write_text("{не json", encoding="utf-8")
    data, automaton = C.load_ner_data(str(bad), 3, log)
    assert data == [] and automaton is None


def test_aliases_participate_in_fuzzy_search(tmp_path):
    """Алиас ищется в тексте наравне с термином, включая падежные формы.

    Раньше нечёткий проход смотрел только на term: «Нет Неудачницы» не
    находило запись с `aliases: ["Неудачница"]`, хотя сам термин находился
    в любом падеже — альтернативные написания выпадали из поиска."""
    p = tmp_path / "ner.json"
    p.write_text(json.dumps([
        {"term": "黑猫", "translation": "Чёрная Кошка",
         "type": "Person (female)", "count": 10,
         "aliases": ["Неудачница", "Felicia Hardy"]},
        {"term": "陈阳", "translation": "Чэнь Ян", "type": "Person (male)",
         "count": 50, "aliases": ["陳陽"]},
    ], ensure_ascii=False), encoding="utf-8")
    data, automaton = C.load_ner_data(str(p), 3, SilentLog())

    def found(text):
        s, _ = C.find_relevant_ner(text, data, 0.7, 3, "term,translation",
                                   automaton=automaton)
        return [e["term"] for e in json.loads(s)]

    # точная форма и падежи алиаса (кириллица)
    for text in ("Пришла Неудачница", "Нет Неудачницы",
                 "с Неудачницей", "Неудачницу"):
        assert found(text) == ["黑猫"], f"алиас не найден: {text}"
    # латиница-алиас и CJK-алиас (термин CJK — алиас тоже ищется)
    assert found("Здесь Felicia Hardy") == ["黑猫"]
    assert found("陳陽 пришёл") == ["陈阳"]
    # посторонний текст ничего не находит
    assert found("Обычный текст без имён") == []


def test_alias_only_match_via_fuzzy_keeps_term(tmp_path):
    """В блок попадает ТЕРМИН записи, а не сработавший алиас: LLM нужна
    каноническая пара term→translation."""
    p = tmp_path / "ner.json"
    p.write_text(json.dumps([
        {"term": "黑猫", "translation": "Чёрная Кошка",
         "aliases": ["Неудачница"], "count": 5},
    ], ensure_ascii=False), encoding="utf-8")
    data, automaton = C.load_ner_data(str(p), 3, SilentLog())
    s, n = C.find_relevant_ner("Нет Неудачницы", data, 0.7, 3,
                               "term,translation,aliases",
                               automaton=automaton)
    assert n == 1
    entry = json.loads(s)[0]
    assert entry["term"] == "黑猫"
    assert entry["translation"] == "Чёрная Кошка"
    assert entry["aliases"] == ["Неудачница"]


def test_load_ner_data_skips_empty_term(tmp_path):
    data, _ = C.load_ner_data(_write_ner(tmp_path), 3, SilentLog())
    assert [d["term"] for d in data] == ["陈阳", "Linh Thuy"]


def test_alias_list_normalizes_shapes():
    """aliases в ner.json бывает пустой строкой (очистка ячейки «Глоссария»
    старым клиентом) или одиночным именем: обе формы — список строк."""
    assert C.alias_list(None) == []
    assert C.alias_list("") == []
    assert C.alias_list("  ") == []
    assert C.alias_list("Чэнь") == ["Чэнь"]
    assert C.alias_list(["a", " b ", ""]) == ["a", "b"]
    assert C.alias_list(("a",)) == ["a"]


def test_ner_fields_normalized_on_load(tmp_path):
    """Запись глоссария приводится к рабочему виду: поля-строки — строки,
    count — int, aliases — список, _votes_* — объекты. Иначе `normalize`,
    `.strip()`, `.items()` и `by_type` падали на первой же кривой записи."""
    p = tmp_path / "ner.json"
    p.write_text(json.dumps([
        {"term": 123, "translation": 42, "type": {"a": 1},
         "aliases": "", "count": "7", "_votes_type": "Person"},
        {"term": "Т", "translation": ["а", "б"],
         "aliases": {"a": 1}, "_votes_type": None},
    ], ensure_ascii=False), encoding="utf-8")
    data, automaton = C.load_ner_data(str(p), 3, SilentLog())
    assert [d["term"] for d in data] == ["123", "Т"]
    first, second = data
    assert first["translation"] == "42" and first["count"] == 7
    assert first["type"] == '{"a": 1}' and "aliases" not in first
    assert first["_votes_type"] == {}, "голоса-строка — пустые голоса"
    assert second["translation"] == "а, б", "список склеивается через запятую"
    assert "aliases" not in second, "объект в aliases — мусор, не имена"
    # поиск и промпт-запись на таких данных работают
    C.find_relevant_ner("Текст Т", data, 0.7, 3, "term,type",
                        automaton=automaton)
    assert C.find_relevant_ner("Т", data, 0.7, 3, "term", min_count=0)
    assert C.format_ner_record(first)["term"] == "123"


def test_load_ner_data_bad_root(tmp_path):
    """Корень ner.json — не список: глоссарий не грузится, а не падает.

    Стадия обязана работать без словаря (как при отсутствии файла):
    объект/строка/число/null в корне не должны ронять запуск."""
    log = SilentLog()
    for payload in ({"a": 1}, "abc", 42, None):
        p = tmp_path / "ner.json"
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        assert C.load_ner_data(str(p), 3, log) == ([], None)


def test_load_ner_data_skips_non_dict_records(tmp_path):
    """Не-объекты и записи без term пропускаются, остальные читаются."""
    p = tmp_path / "ner.json"
    p.write_text(json.dumps([
        {"term": "Хороший", "translation": "Х"}, "abc", None, 5,
        {"term": "   "}, {"translation": "без термина"},
    ], ensure_ascii=False), encoding="utf-8")
    data, _ = C.load_ner_data(str(p), 3, SilentLog())
    assert [d["term"] for d in data] == ["Хороший"]


def test_load_ner_data_all_variants_empty(tmp_path):
    """Все термины нормализуются в пустое (пробелы, пунктуация):
    автомата нет, поиск возвращает пустой результат, а не падает.

    `make_automaton()` на пустом дереве — не ошибка библиотеки, а
    AttributeError уже на первом поиске."""
    p = tmp_path / "ner.json"
    p.write_text(json.dumps([{"term": "..."}], ensure_ascii=False),
                 encoding="utf-8")
    data, automaton = C.load_ner_data(str(p), 3, SilentLog())
    assert len(data) == 1 and automaton is None
    assert C.find_relevant_ner("текст", data, 0.7, 3, "term",
                               automaton=automaton) == ("[]", 0)


def test_ner_patch_aliases_always_list():
    """Патч aliases ложится списком, даже если в записи лежала строка:
    иначе в поле попадал JSON-текст и книга снова не грузилась."""
    item = {"term": "Т", "translation": "Тэ", "aliases": "Т"}
    applied, skipped = C.apply_ner_patches(
        [item], [{"term": "Т", "field": "aliases", "old": "Т",
                  "new": '["Тэ"]', "status": "принять"}])
    assert len(applied) == 1 and skipped == 0
    assert item["aliases"] == ["Тэ"], "поле — список, а не JSON-строка"
    # пустой список в патче — правка не применяется, а не портит запись
    item2 = {"term": "Т", "translation": "Тэ"}
    _a, skipped2 = C.apply_ner_patches(
        [item2], [{"term": "Т", "field": "aliases", "old": "",
                   "new": "[]", "status": "принять"}])
    assert skipped2 == 1 and "aliases" not in item2


def test_load_ner_data_tolerates_bad_aliases(tmp_path):
    """Строка в aliases не роняет загрузку всей стадии (§ предпросмотр
    на книге с `"aliases": ""`): термин читается, вариантов нет."""
    p = tmp_path / "ner.json"
    p.write_text(json.dumps([
        {"term": "古一", "translation": "Древний", "aliases": ""},
        {"term": "黑猫", "translation": "Чёрная Кошка", "aliases": "Кошка"},
        {"term": "Thor", "translation": "Тор", "aliases": ["Тор"]},
    ], ensure_ascii=False), encoding="utf-8")
    data, automaton = C.load_ner_data(str(p), 3, SilentLog())
    assert [d["term"] for d in data] == ["古一", "黑猫", "Thor"]
    # одиночное имя — вариант поиска наравне со списком
    s, cnt = C.find_relevant_ner("Кошка пришла", data, 0.7, 3,
                                 "term,translation", automaton=automaton)
    assert cnt == 1 and "Чёрная Кошка" in s
    # пустая строка — ни одного лишнего варианта
    s2, cnt2 = C.find_relevant_ner("古一 здесь", data, 0.7, 3,
                                   "term,translation", automaton=automaton)
    assert cnt2 == 1 and "Древний" in s2


def test_load_ner_data_regex_fallback(tmp_path, monkeypatch):
    """Без pyahocorasick — кортеж-фолбэк, поиск продолжает работать."""
    monkeypatch.setitem(sys.modules, "ahocorasick", None)
    data, automaton = C.load_ner_data(_write_ner(tmp_path), 3, SilentLog())
    assert isinstance(automaton, tuple) and automaton[0] == "regex_fallback"
    s, cnt = C.find_relevant_ner("陳陽 здесь", data, 0.7, 3,
                                 "term,translation,type", automaton=automaton)
    assert cnt == 1 and "Чэнь Ян" in s


def test_regex_fallback_prefix_overlap(tmp_path, monkeypatch):
    """Фолбэк находит ВСЕ варианты, включая короткий термин-префикс
    внутри длинного (регэксп-чередование их теряет, Aho-Corasick — нет)."""
    monkeypatch.setitem(sys.modules, "ahocorasick", None)
    ner = [
        {"term": "系统", "translation": "Система", "type": "Object"},
        {"term": "系统管理员", "translation": "Администратор", "type": "Person"},
    ]
    p = tmp_path / "ner.json"
    p.write_text(json.dumps(ner, ensure_ascii=False), encoding="utf-8")
    data, automaton = C.load_ner_data(str(p), 3, SilentLog())
    assert isinstance(automaton, tuple) and automaton[0] == "regex_fallback"
    s, cnt = C.find_relevant_ner("系统管理员", data, 0.7, 3,
                                 "term,translation", automaton=automaton)
    assert cnt == 2
    assert {e["term"] for e in json.loads(s)} == {"系统", "系统管理员"}
    # то же без фолбэка (Aho-Corasick) — результат идентичен
    data2, ac = C.load_ner_data(str(p), 3, SilentLog())
    s2, cnt2 = C.find_relevant_ner("系统管理员", data2, 0.7, 3,
                                   "term,translation", automaton=ac)
    assert cnt2 == 2 and {e["term"] for e in json.loads(s2)} == {"系统", "系统管理员"}


def test_find_relevant_ner_aliases_field(tmp_path):
    """aliases в выдаче — только когда поле выбрано в ner_fields:
    единственный способ включить/выключить алиасы в блоке."""
    data, automaton = C.load_ner_data(_write_ner(tmp_path), 3, SilentLog())
    # поле не выбрано → алиасов нет
    s, _ = C.find_relevant_ner("陳陽 здесь", data, 0.7, 3, "term,translation",
                               automaton=automaton)
    assert "aliases" not in json.loads(s)[0]
    # поле выбрано → есть
    s, _ = C.find_relevant_ner("陳陽 здесь", data, 0.7, 3,
                               "term,aliases,translation",
                               automaton=automaton)
    assert json.loads(s)[0]["aliases"] == ["陳陽"]


def test_find_relevant_ner_dedup_and_fuzzy(tmp_path):
    # два варианта одного термина → дедуп по term в выдаче
    tn = C.normalize_for_search("Линь Шуй")
    data = [
        {"term": "Линь Шуй", "translation": "Линь Шуй", "type": "Person",
         "_term_norm": tn, "_ngrams": C.get_ngrams(tn), "_len": 8},
        {"term": "Линь Шуй", "translation": "Линь Шуй (дубль)", "type": "Person",
         "_term_norm": tn, "_ngrams": C.get_ngrams(tn), "_len": 8},
    ]
    s, cnt = C.find_relevant_ner("Линь Шуй пришла", data, 0.7, 3,
                                 "term,translation", automaton=None)
    assert cnt == 1  # дубль схлопнут


def test_find_relevant_ner_fuzzy_match():
    # термин не входит подстрокой (последний символ искажён), но
    # n-граммы почти совпадают и longest_match ≥ 0.8 длины термина
    term = "abcdefghij"
    tn = C.normalize_for_search(term)
    data = [{"term": term, "translation": "перевод", "type": "Artifact",
             "_term_norm": tn, "_ngrams": C.get_ngrams(tn), "_len": len(term)}]
    text = "zz abcdefghiX yy"
    s, cnt = C.find_relevant_ner(text, data, 0.8, 3, "term", automaton=None)
    assert cnt == 1


def test_find_relevant_ner_empty_inputs(tmp_path):
    data, automaton = C.load_ner_data(_write_ner(tmp_path), 3, SilentLog())
    assert C.find_relevant_ner("", data, 0.7, 3, "term") == ("[]", 0)


def test_find_relevant_ner_ngram_threshold(tmp_path):
    """Не-CJK термин с опечаткой находит по n-граммам ниже порога."""
    data, automaton = C.load_ner_data(_write_ner(tmp_path), 3, SilentLog())
    # точное нахождение
    _, cnt = C.find_relevant_ner("Linh Thuy ушла", data, 0.7, 3, "term",
                                 automaton=automaton)
    assert cnt == 1
    # слишком высокий порог для зашумлённого текста — не находит
    _, cnt = C.find_relevant_ner("zzzz", data, 0.99, 3, "term",
                                 automaton=automaton)
    assert cnt == 0


def test_find_relevant_ner_block_field_order(tmp_path):
    """Порядок полей записи {ner_block} — term, aliases, type, translation.

    Набор полей выбирает форма (ner_fields), а порядок в JSON задаёт
    ядро: с порядком чипсов записи ключи шли type → translation →
    aliases и менялись от стадии к стадии."""
    data, automaton = C.load_ner_data(_write_ner(tmp_path), 3, SilentLog())
    s, _ = C.find_relevant_ner("陳陽 здесь", data, 0.7, 3,
                               "term,type,translation,aliases,count",
                               automaton=automaton)
    assert list(json.loads(s)[0]) == ["term", "aliases", "type",
                                      "translation", "count"], \
        "term → aliases → type → translation, прочие поля — за ними"
    s, _ = C.find_relevant_ner("陳陽 здесь", data, 0.7, 3,
                               "translation,aliases,term",
                               automaton=automaton)
    assert list(json.loads(s)[0]) == ["term", "aliases", "translation"]


# ══════════════════════════════════════════════════════════════════════
# МОКИ ДЛЯ stream_chat_completion
# ══════════════════════════════════════════════════════════════════════
class _FakeResp:
    """Заглушка ResponseStream из core/transport.py (тот же контракт)."""

    def __init__(self, lines=(), status=200, headers=None):
        self._lines = list(lines)
        self.status_code = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_lines(self):
        yield from self._lines


def _sse(parts, finish: str | None = "stop", done=True, raw_extra=(),
         space=" "):
    """Собирает SSE-строки тела ответа: дельты [+ data: [DONE]].

    finish — finish_reason последнего чанка (""/None — признака конца нет
    вовсе): ответ засчитывается только по finish_reason, один [DONE] или
    закрытое тело — уже обрыв. done — дописать data: [DONE]. space — «» для
    серверов, которые пишут «data:{...}» без пробела. raw_extra — служебные
    строки (комментарии, event:, id:) в начале тела.
    """
    prefix = ("data:" + space).encode()
    lines = list(raw_extra)
    last = len(parts) - 1
    for i, p in enumerate(parts):
        choice: dict = {"delta": {"content": p}}
        if finish and i == last:
            choice["finish_reason"] = finish
        lines.append(prefix + json.dumps({"choices": [choice]},
                                         ensure_ascii=False).encode("utf-8"))
    if done:
        lines.append(prefix + b"[DONE]")
    return lines


def _patch_post(monkeypatch, lines=(), status=200, capture=None):
    """Мок единого шва транспорта: core.common.open_stream(url, headers=…,
    payload=…, connect_timeout=…, read_timeout=…). В capture — прежние ключи
    (json/timeout), чтобы проверки payload не переписывать."""

    def fake_open_stream(url, *, headers=None, payload=None,
                        connect_timeout=None, read_timeout=None):
        if capture is not None:
            capture.update(url=url, headers=headers or {}, json=payload or {},
                           timeout=(connect_timeout, read_timeout))
        return _FakeResp(lines, status)

    monkeypatch.setattr(C, "open_stream", fake_open_stream)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """time.sleep в ретраях — мгновенно."""
    monkeypatch.setattr(C.time, "sleep", lambda *_a, **_k: None)
    yield


# ══════════════════════════════════════════════════════════════════════
# stream_chat_completion
# ══════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("variant", ["done", "no_done", "no_space"])
def test_stream_success(monkeypatch, variant):
    """Успех — он же для разного кадра: stop + [DONE], один stop, «data:» без пробела."""
    if variant == "done":
        lines = _sse(["Привет, ", "мир!"])
        want = "Привет, мир!"
    elif variant == "no_done":
        lines = _sse(["Готово"], done=False)
        want = "Готово"
    else:
        lines = _sse(["Привет, ", "мир!"], space="")
        want = "Привет, мир!"
    cap = {}
    _patch_post(monkeypatch, lines, capture=cap)
    text, err = C.stream_chat_completion("http://h/v1", "m", [{"role": "user", "content": "x"}])
    assert err == "" and text is not None
    assert want == text
    # payload и заголовки
    assert cap["url"] == "http://h/v1/chat/completions"
    assert cap["json"]["stream"] is True
    assert cap["json"]["model"] == "m"
    assert cap["json"]["max_tokens"] == 65536
    # рассуждения не заданы: никаких reasoning-полей — дефолт сервера
    assert "reasoning" not in cap["json"]
    assert "reasoning_effort" not in cap["json"]
    assert "Authorization" not in cap["headers"]            # api_key пуст


def test_stream_payload_options(monkeypatch):
    cap = {}
    _patch_post(monkeypatch, _sse(["ок"]), capture=cap)
    C.stream_chat_completion("http://h/v1", "m", [], api_key="СЕКРЕТ",
                             reasoning={"reasoning_effort": "low"},
                             temperature=0.2, max_tokens=1024)
    assert cap["headers"]["Authorization"] == "Bearer СЕКРЕТ"
    assert cap["json"]["reasoning_effort"] == "low"
    assert cap["json"]["temperature"] == 0.2
    assert cap["json"]["max_tokens"] == 1024


def test_stream_provider_key_passes_through(monkeypatch):
    """Выбор провайдера уходит отдельным ключом тела; пустой — не едет вовсе."""
    cap = {}
    _patch_post(monkeypatch, _sse(["ок"]), capture=cap)
    C.stream_chat_completion("http://h/v1", "m", [],
                             provider={"order": ["deepinfra"],
                                       "allow_fallbacks": False})
    assert cap["json"]["provider"] == {"order": ["deepinfra"],
                                       "allow_fallbacks": False}
    cap2 = {}
    _patch_post(monkeypatch, _sse(["ок"]), capture=cap2)
    C.stream_chat_completion("http://h/v1", "m", [], provider={})
    assert "provider" not in cap2["json"]


def test_stream_reasoning_keys_pass_through(monkeypatch):
    """Ключи рассуждений уходят в payload как есть.

    Способ передачи у провайдеров разный (openai — reasoning_effort,
    anthropic — thinking, ollama — think), поэтому в стрим едет готовый dict
    профиля; пустой dict — «не трогаем» (дефолт сервера)."""
    cap = {}
    _patch_post(monkeypatch, _sse(["ок"]), capture=cap)
    C.stream_chat_completion("http://h/v1", "m", [],
                             reasoning={"reasoning_effort": "none"})
    assert cap["json"]["reasoning_effort"] == "none"

    cap2 = {}
    _patch_post(monkeypatch, _sse(["ок"]), capture=cap2)
    C.stream_chat_completion("http://h/v1", "m", [], reasoning={})
    assert "reasoning_effort" not in cap2["json"]
    assert "reasoning" not in cap2["json"]


def test_stream_cut_by_max_tokens(monkeypatch):
    _patch_post(monkeypatch, _sse(["текст"], finish="length", done=False))
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and err == "Cut by max_tokens"


def test_stream_loop_detected(monkeypatch):
    _patch_post(monkeypatch, _sse(["аб" * 80]))  # 160 символов повтора
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and err == "Loop detected"


def test_stream_interrupted(monkeypatch):
    """Тело закрылось, finish_reason не пришёл — это обрыв, а не ответ."""
    _patch_post(monkeypatch, _sse(["кусок"], finish=None, done=False))
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and err == "Stream interrupted"


def test_stream_done_without_finish_reason(monkeypatch):
    """Один [DONE] — не признак конца генерации.

    Шлюз, у которого upstream оборвался, закрывает тело собственным [DONE];
    раньше такой огрызок уходил в файл главы как полный перевод."""
    _patch_post(monkeypatch, [b"data: [DONE]"])
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and err == "Ended without finish_reason"

    _patch_post(monkeypatch, _sse(["начало"], finish=None))
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and err == "Ended without finish_reason"


@pytest.mark.parametrize("reason", ["stop", "end_turn", "stop_sequence",
                                   "eos_token"])
def test_stream_finish_done_reasons(monkeypatch, reason):
    """finish_reason конца генерации понимаются по-разному, все — успех."""
    _patch_post(monkeypatch, _sse(["весь текст"], finish=reason))
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert err == "" and text == "весь текст"


@pytest.mark.parametrize("reason", ["content_filter", "pause", "tail"])
def test_stream_unknown_finish_reason(monkeypatch, reason):
    """Неизвестный finish_reason — не «успех»: огрызок с таким концом опаснее ретрая."""
    _patch_post(monkeypatch, _sse(["огрызок"], finish=reason))
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and err == f"Stopped: {reason}"


def test_stream_empty_response(monkeypatch):
    _patch_post(monkeypatch, _sse([""]))
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and err == "Empty response"


def test_stream_http_error(monkeypatch):
    _patch_post(monkeypatch, [], status=500)
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and err == "HTTP 500"


def test_stream_http_401_no_retry(monkeypatch):
    """401/403/404 — НЕ ретраим (битый ключ/запрос)."""
    calls = {"n": 0}

    def fake_open_stream(url, **kw):
        calls["n"] += 1
        return _FakeResp([], status=401)

    monkeypatch.setattr(C, "open_stream", fake_open_stream)
    text, err = C.stream_chat_completion("h", "m", [], max_retries=5)
    assert text is None and err == "HTTP 401" and calls["n"] == 1


def test_stream_http_429_retries_with_retry_after(monkeypatch):
    """429 ретраится; Retry-After уважается (sleep замокан)."""
    calls = {"n": 0}

    def fake_open_stream(url, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResp([], status=429, headers={"Retry-After": "3"})
        return _FakeResp(_sse(["после паузы"]))

    monkeypatch.setattr(C, "open_stream", fake_open_stream)
    text, err = C.stream_chat_completion("h", "m", [], max_retries=3)
    assert err == "" and text == "после паузы" and calls["n"] == 2


def test_stream_http_500_retries_then_fails(monkeypatch):
    """5xx ретраится до исчерпания попыток."""
    calls = {"n": 0}

    def fake_open_stream(url, **kw):
        calls["n"] += 1
        return _FakeResp([], status=503)

    monkeypatch.setattr(C, "open_stream", fake_open_stream)
    text, err = C.stream_chat_completion("h", "m", [], max_retries=3)
    assert text is None and err == "HTTP 503" and calls["n"] == 3


def test_stream_max_tokens_falls_back_to_max_completion(monkeypatch):
    """OpenAI reasoning-модели отвергают max_tokens → один повтор с новым
    полем, без траты попытки повтора (даже при max_retries=1)."""
    calls = []

    def fake_open_stream(url, *, headers=None, payload=None,
                         connect_timeout=None, read_timeout=None):
        calls.append(dict(payload or {}))
        if len(calls) == 1:
            body = (b'{"error":{"message":"Unsupported parameter: \'max_tokens\' '
                    b'is not supported with this model. Use \'max_completion_tokens\' instead."}}')
            return _FakeResp([body], status=400)
        return _FakeResp(_sse(["готово"]))

    monkeypatch.setattr(C, "open_stream", fake_open_stream)
    text, err = C.stream_chat_completion(
        "https://api.openai.com/v1", "gpt-5", [], max_tokens=1024,
        max_retries=1)
    assert err == "" and text == "готово"
    assert len(calls) == 2
    assert calls[0]["max_tokens"] == 1024
    assert "max_completion_tokens" in calls[1]
    assert calls[1]["max_completion_tokens"] == 1024
    assert "max_tokens" not in calls[1]


def test_stream_other_400_does_not_switch_max_tokens(monkeypatch):
    """Обычный 400 не повторяется и поле запроса не меняет."""
    calls = []

    def fake_open_stream(url, *, headers=None, payload=None,
                         connect_timeout=None, read_timeout=None):
        calls.append(dict(payload or {}))
        return _FakeResp([b'{"error":{"message":"bad model"}}'], status=400)

    monkeypatch.setattr(C, "open_stream", fake_open_stream)
    text, err = C.stream_chat_completion("http://h/v1", "m", [],
                                         max_retries=3)
    assert text is None and err == "HTTP 400" and len(calls) == 1
    assert "max_tokens" in calls[0] and "max_completion_tokens" not in calls[0]


def test_stream_service_lines_ignored(monkeypatch):
    """Комментарии, служебные поля, пустые строки и usage-чанк — не данные и не ошибки."""
    lines = [
        b": keep-alive",                      # комментарий сервера
        b"event: ping",                        # служебное поле
        b"id: 7", b"retry: 5000",             # служебные поля
        b"",                                   # пустая строка
        b"data: " + json.dumps({"choices": []}).encode(),  # usage-чанк
    ] + _sse(["нормально"])
    _patch_post(monkeypatch, lines)
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert err == "" and text == "нормально"


def test_stream_keepalive_data_frames(monkeypatch):
    """Кадр data: из одних пробелов — keep-alive, а не битое событие и не текст."""
    lines = ([b"data: ", b"", b"data:  \t", b""]
             + _sse(["текст"], finish=None, done=False) + [b"", b"data:", b""]
             + _sse(["!"], finish="stop") + [b""])
    _patch_post(monkeypatch, lines)
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert err == "" and text == "текст!"


def test_stream_broken_event_is_interruption(monkeypatch):
    """Неразобранное событие — обрыв: молча пропустить его = потерять кусок."""
    _patch_post(monkeypatch, [b"data: {broken json", b"data: [DONE]"])
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and err.startswith("Stream interrupted (битое SSE-событие")


def test_stream_error_event_is_interruption(monkeypatch):
    """Ошибка роутера внутри 200-го ответа — несданный кусок, а не пустой чанк."""
    lines = _sse(["начало"], finish=None, done=False) + [
        b"data: " + json.dumps({"error": {"message": "upstream timeout"}},
                               ensure_ascii=False).encode(),
        b"data: [DONE]"]
    _patch_post(monkeypatch, lines)
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert text is None and "error в потоке" in err and "upstream timeout" in err


@pytest.mark.parametrize("shape,bodies,want", [
    ("delta.content", [{"choices": [{"index": 0, "delta": {"content": "целиком"},
                                     "finish_reason": "stop"}]}], "целиком"),
    ("completions text", [{"choices": [{"index": 0, "text": "целиком",
                                        "finish_reason": "stop"}]}], "целиком"),
    ("блоки контента", [{"choices": [
        {"index": 0, "delta": {"content": [{"type": "text", "text": "блок1 "},
                                           {"type": "text", "text": "блок2"}]},
         "finish_reason": "stop"},
        {"index": 1, "delta": {"content": "чужая выборка"}}]}], "блок1 блок2"),
    ("не нулевой index", [{"choices": [{"index": 1, "delta": {"content": "нужное"},
                                       "finish_reason": "stop"}]}], "нужное"),
    ("рассуждения мимо", [{"choices": [{"index": 0, "delta": {
                             "reasoning_content": "думаю…"}}]},
                         {"choices": [{"index": 0, "delta": {"content": "ответ"},
                                       "finish_reason": "stop"}]}], "ответ"),
])
def test_stream_answer_shapes(monkeypatch, shape, bodies, want):
    """Формы ответа, кроме канонической delta.content, читаются, а не теряются."""
    _patch_post(monkeypatch, [b"data: " + json.dumps(b, ensure_ascii=False)
                              .encode("utf-8") for b in bodies])
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert err == "" and text == want


def test_stream_multiline_event(monkeypatch):
    """Одно событие, разложенное на несколько data:-строк, читается целиком."""
    body = ('{"choices": [{"delta": {"content": \n"весь текст"}, '
            '"finish_reason": "stop"}]}')
    _patch_post(monkeypatch, [b"data: " + ln.encode("utf-8")
                             for ln in body.split("\n")])
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1)
    assert err == "" and text == "весь текст"


@pytest.mark.parametrize("case,lines,want", [
    ("пустые строки между событиями",
     [b'data: {"a": 1}', b"", b"data: [DONE]", b""], ['{"a": 1}', "[DONE]"]),
    ("сервер экономит пустую строку",
     [b'data: {"a": 1}', b"data: [DONE]"], ['{"a": 1}', "[DONE]"]),
    ("data: без пробела",
     [b'data:{"a": 1}', b"data:[DONE]"], ['{"a": 1}', "[DONE]"]),
    ("кадр \r\n",
     [b'data: {"a": 1}\r', b"data: [DONE]\r"], ['{"a": 1}', "[DONE]"]),
    ("data-строка с отступом",
     [b'   data: {"a": 1}'], ['{"a": 1}']),
    ("комментарии и служебные поля",
     [b": keep-alive", b"event: message", b"id: 1", b"retry: 5000",
      b'data: {"a": 1}'], ['{"a": 1}']),
    ("текстовые строки вместо байтов",
     ['data: {"a": 1}'], ['{"a": 1}']),
    ("пустое тело", [], []),
    ("одни пустые строки", [b"", b""], []),
    # keep-alive-кадры: значение пусто или из одних пробелов — не данные
    # (настоящий пробел дельты приходит внутри JSON, а не голым кадром)
    ("пустое значение data", [b"data: ", b"data:", b"data:  \t"], []),
    ("keep-alive между деловыми событиями",
     [b'data: {"a": 1}', b"data: ", b"", b"data: [DONE]"],
     ['{"a": 1}', "[DONE]"]),
])
def test_iter_sse_events_framing(case, lines, want):
    """Кадры SSE: события отдаются целыми, комментарии и служебные поля — мимо."""
    assert list(C.iter_sse_events(lines)) == want


def test_iter_sse_events_joins_multiline_event():
    """Несколько data:-строк одного события склеиваются переводом строки."""
    lines = [b'data: {"a":', b'data:  1}', b""]
    assert list(C.iter_sse_events(lines)) == ['{"a":\n 1}']


def test_stream_timeouts_and_retry_success(monkeypatch):
    calls = {"n": 0}

    def fake_open_stream(url, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise C.ReadTimeout()
        if calls["n"] == 2:
            raise C.ConnectTimeout()
        if calls["n"] == 3:
            raise C.BrokenStream()
        return _FakeResp(_sse(["успех после ретраев"]))

    monkeypatch.setattr(C, "open_stream", fake_open_stream)
    text, err = C.stream_chat_completion("h", "m", [], max_retries=5)
    assert err == "" and text == "успех после ретраев" and calls["n"] == 4


def test_stream_timeout_exhausts_retries(monkeypatch):
    def fake_open_stream(*a, **k):
        raise C.ReadTimeout()

    monkeypatch.setattr(C, "open_stream", fake_open_stream)
    text, err = C.stream_chat_completion("h", "m", [], max_retries=2,
                                         stream_timeout=900)
    assert text is None and err == "Read timeout (900s)"


def test_stream_generic_exception_and_logger(monkeypatch, caplog):
    def fake_open_stream(*a, **k):
        raise RuntimeError("всё сломалось")

    monkeypatch.setattr(C, "open_stream", fake_open_stream)
    log = SilentLog()
    text, err = C.stream_chat_completion("h", "m", [], max_retries=1,
                                         logger=log, label="[ТЕСТ]")
    assert text is None and err == "всё сломалось"


# ══════════════════════════════════════════════════════════════════════
# determine_model
# ══════════════════════════════════════════════════════════════════════
class _ModelsResp:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status

    def json(self):
        return {"data": self._data}


def test_determine_model_from_arg():
    assert C.determine_model("модель-х") == "модель-х"


def test_determine_model_empty_raises():
    # автоопределение убрано — пусто = SystemExit
    with pytest.raises(SystemExit):
        C.determine_model("")


def test_determine_model_none_raises():
    with pytest.raises(SystemExit):
        C.determine_model(None, SilentLog())


# ══════════════════════════════════════════════════════════════════════
# логирование
# ══════════════════════════════════════════════════════════════════════
def test_setup_logging(tmp_path):
    out = tmp_path / "стадия.txt"
    logger, log_name = C.setup_logging(str(out), logger_name="тест.стадия")
    assert log_name == str(tmp_path / "стадия.log")
    assert os.path.isfile(log_name)
    n_handlers = len(logger.handlers)
    assert n_handlers == 2
    # повторный вызов не дублирует хендлеры
    logger2, _ = C.setup_logging(str(out), logger_name="тест.стадия")
    assert len(logger2.handlers) == n_handlers
    logger.info("сообщение")
    for h in logger.handlers:
        h.flush()
    assert "сообщение" in Path(log_name).read_text(encoding="utf-8")


def test_log_argv(tmp_path):
    """Фактическая команда запуска пишется в лог (shlex.join)."""
    out = tmp_path / "запуск.txt"
    logger, log_name = C.setup_logging(str(out), logger_name="тест.argv")
    C.log_argv(logger, argv=["python3", "cli/ner.py", "--chunk_size 1"
                             .replace(" ", "=")])
    for h in logger.handlers:
        h.flush()
    text = Path(log_name).read_text(encoding="utf-8")
    assert "Запуск: python3 cli/ner.py --chunk_size=1" in text


def test_log_argv_masks_secrets(tmp_path):
    """Значения --api_key/--token в лог НЕ попадают;
    --max_tokens — лимит ответа, не секрет: в лог попадает как есть"""
    out = tmp_path / "секрет.txt"
    logger, log_name = C.setup_logging(str(out), logger_name="тест.секрет")
    C.log_argv(logger, argv=[
        "python3", "cli/translate_book.py", "--api_key", "СЕКРЕТ-КЛЮЧ",
        "--model", "модель", "--host", "http://h",
        "--token=ТОКЕН", "--timeout", "300",
        "--max_tokens", "65536", "--max-tokens=1024",
    ])
    for h in logger.handlers:
        h.flush()
    text = Path(log_name).read_text(encoding="utf-8")
    assert "СЕКРЕТ-КЛЮЧ" not in text and "ТОКЕН" not in text
    assert "--api_key '••••'" in text  # shlex.join берёт значение в кавычки
    assert "'--token=••••'" in text
    assert "--model 'модель'" in text and "http://h" in text
    # max_tokens — не секрет: значение видно в логе
    assert "65536" in text and "--max-tokens=1024" in text
    assert "--max_tokens '••••'" not in text


# ══════════════════════════════════════════════════════════════════════
# предпросмотр запроса (preview_request_payload / write / logger)
# ══════════════════════════════════════════════════════════════════════

def test_preview_request_payload_chars_and_meta():
    """Сводка символов И токенов по ролям + total; meta — только если задана."""
    messages = [{"role": "system", "content": "сист"},
                {"role": "user", "content": "юзер"}]
    p = C.preview_request_payload("ner", "Pass1 · чанк 1/3", "модель",
                                  messages, meta={"chunks": 3})
    assert p["stage"] == "ner" and p["model"] == "модель"
    assert p["label"] == "Pass1 · чанк 1/3"
    assert p["chars"] == {"system": 4, "user": 4, "total": 8}
    # токены — та же статистика оценкой (estimate_tokens), единица — ТОКЕНЫ
    assert set(p["tokens"]) == {"system", "user", "total"}
    assert p["tokens"]["total"] == p["tokens"]["system"] + p["tokens"]["user"]
    assert all(v >= 1 for v in p["tokens"].values())
    assert p["meta"] == {"chunks": 3}
    assert p["messages"] is messages
    # без meta ключа нет (не пустой словарь)
    p2 = C.preview_request_payload("wiki", "L", None, [])
    assert "meta" not in p2 and p2["model"] == "" and p2["chars"]["total"] == 0
    assert p2["tokens"] == {"total": 0}


def test_preview_request_write_roundtrip(tmp_path):
    """write_preview_request: атомарная JSON-запись; кириллица
    сохраняется как есть (ensure_ascii=False)."""
    payload = C.preview_request_payload(
        "pipeline", "Перевод · чанк 1/2", "модель-х",
        [{"role": "user", "content": "Переведи: 主角"}],
        meta={"mode": "translate"})
    path = tmp_path / "preview.json"
    C.write_preview_request(str(path), payload)
    raw = path.read_text(encoding="utf-8")
    assert "Переведи: 主角" in raw  # без \\u-экранирования
    import json as _json
    assert _json.loads(raw) == payload


def test_preview_logger_stderr_only():
    """preview_logger: только stderr-хендлер, propagate выключен —
    записи не утекают в файловый лог запуска (mode="w")."""
    import logging
    log = C.preview_logger("тест")
    assert log.handlers, "должен быть хотя бы один хендлер"
    assert all(getattr(h, "stream", None) is sys.stderr
               for h in log.handlers)
    assert not any(isinstance(h, logging.FileHandler)
                   for h in log.handlers)
    assert log.propagate is False


def test_preview_logger_follows_current_stderr():
    """Поток берётся в момент записи: логгер, созданный ДО подмены
    sys.stderr (соседний тест, захват вывода, перехват в web-запуске),
    пишет в текущий поток, а не в давно закрытый исходный."""
    import io
    log = C.preview_logger("тест-поток")  # создан на «настоящем» stderr
    buf = io.StringIO()
    old, sys.stderr = sys.stderr, buf
    try:
        log.warning("⚠️ промпт: нет тега")
    finally:
        sys.stderr = old
    assert "нет тега" in buf.getvalue()


def test_output_tail_keeps_reason_not_header():
    """Причина сбоя — в конце вывода: шапка запуска (log_argv, разделитель)
    в ответ не попадает, иначе 500 символов уходят на неё целиком."""
    header = "INFO: Запуск: cli/translate_book.py --mode translate " + "x" * 900
    reason = ("ERROR: ❌ ПРЕДПРОСМОТР: вход пуст — chapter.txt")
    out = C.output_tail("", f"{header}\n{reason}")
    assert out.endswith(reason)
    assert not out.startswith("INFO: Запуск")
    assert len(out) <= 500


def test_output_tail_joins_both_streams_and_empty():
    """stderr и stdout — оба источника причины: у стадий ошибка бывает
    в stdout, у превью-логгера — в stderr («пустой stderr → пусто» теряло бы её)."""
    assert C.output_tail("ERROR: бум", "") == "ERROR: бум"
    assert C.output_tail("", "ERROR: бум") == "ERROR: бум"
    assert "бум" in C.output_tail("ERROR: бум", "Traceback")
    assert C.output_tail("", "") == ""
    assert C.output_tail(None, None) == ""


# ══════════════════════════════════════════════════════════════════════
# flex_fragment_pattern / find_fragment_owner (переаттестация цитат)
# ══════════════════════════════════════════════════════════════════════

def test_flex_fragment_pattern_matches_typography():
    """Мягкий паттерн: кавычки «»/"", тире, многоточие и пробелы
    эквивалентны; обычный текст работает как re.escape."""
    pat = C.flex_fragment_pattern('Он сказал: «стой… стрелять» — и замолчал')
    text = 'Он сказал: "стой... стрелять" - и замолчал сразу'
    assert re.search(pat, text)
    # короткий репрезентативный набор
    assert re.search(C.flex_fragment_pattern("а — б"), "а – б")
    assert re.search(C.flex_fragment_pattern("а «б»"), 'а "б"')
    # пробелы становятся \s+, остальное — re.escape
    assert C.flex_fragment_pattern("просто текст") == "просто\\s+текст"
    # точка не становится «любым символом»
    assert not re.search(C.flex_fragment_pattern("а.б"), "аXб")


def test_find_fragment_owner_unique(tmp_path):
    """Цитата ровно в одной главе → её номер; claimed исключается."""
    ch_dir = tmp_path / "chapters"
    for num, text in {1: "начало текст без цитаты.", 2: "здесь уникальная фраза про дракона.",
                      3: "третья глава тоже без неё."}.items():
        d = ch_dir / f"00000_{num}_t"
        d.mkdir(parents=True)
        (d / "polished.txt").write_text(text, encoding="utf-8")
    cmap = C.build_chapter_map(str(ch_dir), SilentLog())
    ch, why = C.find_fragment_owner(cmap, "уникальная фраза про дракона",
                                    claimed=1, want="polished")
    assert (ch, why) == (2, None)
    # claimed совпадает с владельцем → не кандидат, ничего не найдено
    ch, why = C.find_fragment_owner(cmap, "уникальная фраза про дракона",
                                    claimed=2, want="polished")
    assert ch is None and why is not None and "не найдена" in why


def test_find_fragment_owner_ambiguous_and_short(tmp_path):
    """Несколько равных совпадений → None; короткие цитаты не ищутся."""
    ch_dir = tmp_path / "chapters"
    frag = "повторяющаяся фраза в двух главах книги"
    for num, text in {1: f"вот {frag} тут.", 2: "пусто.", 3: f"и {frag} здесь."}.items():
        d = ch_dir / f"00000_{num}_t"
        d.mkdir(parents=True)
        (d / "polished.txt").write_text(text, encoding="utf-8")
    cmap = C.build_chapter_map(str(ch_dir), SilentLog())
    ch, why = C.find_fragment_owner(cmap, frag, want="polished")
    assert ch is None and why is not None and "не однозначно" in why
    # короткий фрагмент
    ch, why = C.find_fragment_owner(cmap, "пусто.", want="polished")
    assert ch is None and why is not None and "короче" in why


# ══════════════════════════════════════════════════════════════════════
# REASONING / THINKING: реестр профилей провайдеров
# ══════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("profile,mode,effort,budget,expect", [
    # openai: уровень и есть весь режим; «включено» без уровня отправляет
    # DEFAULT_REASONING_EFFORT — без ключа гибридные модели считают, что
    # рассуждений нет (живой роутер: 3 токена ответа, reasoning_tokens=0)
    ("openai", "default", "", 0, {}),
    ("openai", "on", "", 0, {"reasoning_effort": "low"}),
    ("openai", "default", "medium", 0, {"reasoning_effort": "medium"}),
    ("openai", "off", "", 0, {"reasoning_effort": "none"}),
    ("openai", "on", "high", 0, {"reasoning_effort": "high"}),
    # anthropic: с бюджетом — enabled, без бюджета — adaptive (enabled без
    # budget_tokens API отвергает, а Claude 4.7+ не поддерживает enabled)
    ("anthropic", "default", "", 0, {}),
    ("anthropic", "on", "", 2048,
     {"thinking": {"type": "enabled", "budget_tokens": 2048}}),
    ("anthropic", "on", "", 0, {"thinking": {"type": "adaptive"}}),
    ("anthropic", "off", "", 2048, {"thinking": {"type": "disabled"}}),
    # qwen: ключ живёт в шаблоне чата
    ("qwen", "on", "high", 0,
     {"chat_template_kwargs": {"thinking": True, "enable_thinking": True}}),
    ("qwen", "off", "", 0,
     {"chat_template_kwargs": {"thinking": False, "enable_thinking": False}}),
    # dashscope: без бюджета шлюз считает его нулевым и отвечает 400
    ("dashscope", "on", "", 4096,
     {"enable_thinking": True, "thinking_budget": 4096}),
    ("dashscope", "on", "", 0,
     {"enable_thinking": True, "thinking_budget": 8192}),
    ("dashscope", "off", "", 0, {"enable_thinking": False}),
    # ollama /v1/chat/completions: reasoning_effort (think там не читается)
    ("ollama", "off", "high", 0, {"reasoning_effort": "none"}),
    ("ollama", "on", "", 0, {"reasoning_effort": "low"}),
    ("ollama", "on", "high", 0, {"reasoning_effort": "high"}),
    ("ollama", "default", "", 0, {}),
    ("ollama", "default", "medium", 0, {"reasoning_effort": "medium"}),
    # openrouter: только ОДНО из effort и max_tokens; off не шлёт уровень
    ("openrouter", "default", "", 0, {}),
    ("openrouter", "default", "medium", 0,
     {"reasoning": {"effort": "medium"}}),
    ("openrouter", "on", "low", 2048,
     {"reasoning": {"enabled": True, "effort": "low"}}),
    ("openrouter", "on", "", 2048,
     {"reasoning": {"enabled": True, "max_tokens": 2048}}),
    ("openrouter", "on", "", 0, {"reasoning": {"enabled": True}}),
    ("openrouter", "on", "none", 2048,
     {"reasoning": {"effort": "none"}}),
    ("openrouter", "off", "high", 2048,
     {"reasoning": {"enabled": False}}),
])
def test_reasoning_fields_matrix(profile, mode, effort, budget, expect):
    assert C.reasoning_fields(mode, profile, effort, budget) == expect


def test_reasoning_fields_llamacpp_effort_budget_and_message():
    """llama.cpp: reasoning_effort уходит top-level (как у openai), плюс
    жёсткий бюджет и текст завершения; пустой уровень не отправляется.
    reasoning_budget_enabled — мастер-выключатель бюджета: без него
    llama.cpp с --reasoning-budget-enable (по умолчанию выключен) молча
    игнорирует reasoning_budget_tokens."""
    assert C.reasoning_fields("on", "llamacpp", "low", 2048) == {
        "reasoning_effort": "low",
        "reasoning_budget_enabled": True,
        "reasoning_budget_tokens": 2048}
    assert C.reasoning_fields("on", "llamacpp", "", 2048,
                              "Хватит размышлять.") == {
        "reasoning_budget_enabled": True,
        "reasoning_budget_tokens": 2048,
        "reasoning_budget_message": "Хватит размышлять."}
    # сообщение без бюджета — для сервера с --reasoning-budget
    assert C.reasoning_fields("on", "llamacpp", "", 0,
                              "  Хватит.  ") == {
        "reasoning_budget_enabled": True,
        "reasoning_budget_message": "Хватит."}
    assert C.reasoning_fields("on", "llamacpp", "", 0, "") == {}
    # явный уровень в режиме решения сервера тоже уходит
    assert C.reasoning_fields("default", "llamacpp", "low", 2048,
                              "Хватит.") == {"reasoning_effort": "low"}
    assert C.reasoning_fields("default", "llamacpp", "", 2048,
                              "Хватит.") == {}
    # none выключает и не шлёт бюджет
    assert C.reasoning_fields("on", "llamacpp", "none", 2048,
                              "Хватит.") == {"reasoning_effort": "none"}
    assert C.reasoning_fields("off", "llamacpp", "low", 2048,
                              "Хватит.") == {"reasoning_effort": "none"}


def test_reasoning_fields_unknown_profile_is_openai():
    assert C.reasoning_fields("off", "neizvestno", "", 0) == (
        {"reasoning_effort": "none"})
    assert C.reasoning_fields("default", "", "", 0) == {}


def test_reasoning_fields_unknown_mode_is_default():
    """Неизвестный режим — не трогать запрос, а не угадывать."""
    assert C.reasoning_fields("galochka", "anthropic", "", 0) == {}


def test_reasoning_fields_all_sends_every_key():
    """«all» — отдельный осознанный режим: ключи всех профилей разом."""
    fields = C.reasoning_fields("on", "all", "low", 2048, "Хватит.")
    assert set(fields) == {
        "reasoning_effort", "thinking", "chat_template_kwargs",
        "enable_thinking", "thinking_budget", "reasoning",
        "reasoning_budget_enabled", "reasoning_budget_tokens",
        "reasoning_budget_message"}
    assert fields["reasoning_effort"] == "low"
    assert fields["reasoning_budget_enabled"] is True
    assert fields["reasoning_budget_tokens"] == 2048
    assert fields["reasoning_budget_message"] == "Хватит."


def test_reasoning_settings_env_over_file(monkeypatch):
    """Окружение перекрывает файл точечно, по ключу (AGENTS §7)."""
    for k in C.REASONING_ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("REASONING_MODE", "on")
    assert C.reasoning_settings({
        "REASONING_MODE": "off", "THINKING_PROFILE": "qwen",
        "REASONING_EFFORT": "low", "THINKING_BUDGET": "1024",
        "THINKING_BUDGET_MESSAGE": "  Хватит.  ",
    }) == {"mode": "on", "profile": "qwen", "effort": "low",
          "budget": 1024, "budget_message": "Хватит."}


def test_reasoning_settings_defaults_and_bad_budget(monkeypatch):
    for k in C.REASONING_ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    assert C.reasoning_settings({}) == {"mode": "default", "profile": "openai",
                                       "effort": "", "budget": 0,
                                       "budget_message": ""}
    assert C.reasoning_settings({"THINKING_BUDGET": "не число"})["budget"] == 0


def test_extra_body_fields_json(monkeypatch):
    """Свои поля тела (LLM_EXTRA_BODY_JSON) — JSON-объект, едет как есть.

    Битый JSON и не-объект запрос не ломают: {} и предупреждение в лог —
    стадия уходит с обычным запросом."""
    import logging
    log = logging.getLogger("test.extra.body")
    log.addHandler(logging.NullHandler())
    monkeypatch.delenv(C.EXTRA_BODY_ENV_KEY, raising=False)
    assert C.extra_body_fields({}, log) == {}
    assert C.extra_body_fields(
        {"LLM_EXTRA_BODY_JSON": '{"top_k": 5, "seed": 1}'}, log) == {
        "top_k": 5, "seed": 1}
    assert C.extra_body_fields({"LLM_EXTRA_BODY_JSON": "{top_k: 5}"}, log) == {}
    assert C.extra_body_fields({"LLM_EXTRA_BODY_JSON": "[1, 2]"}, log) == {}
    # окружение деплоя перекрывает файл
    monkeypatch.setenv(C.EXTRA_BODY_ENV_KEY, '{"a": 1}')
    assert C.extra_body_fields({"LLM_EXTRA_BODY_JSON": '{"b": 2}'}, log) == {
        "a": 1}


# ══════════════════════════════════════════════════════════════════
# ВЫБОР ПРОВАЙДЕРА: факультативный ключ `provider`
# ══════════════════════════════════════════════════════════════════
class _ProbeResp:
    """Ответ транспорта для проверок: статус и всё тело целиком."""

    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_lines(self):
        return iter(self._body.split(b"\n"))


def _probe_with(monkeypatch, *, status=200, body=b"", raise_with=None):
    """Мок транспорта проверки: возвращает (увиденные аргументы, отчёт)."""
    seen = {}

    def fake_get(url, *, headers=None, timeout=None):
        seen.update(url=url, headers=headers or {}, timeout=timeout)
        if raise_with is not None:
            raise raise_with
        return _ProbeResp(status, body)

    monkeypatch.setattr(C, "open_get", fake_get)
    return seen


@pytest.mark.parametrize("host,expect", [
    ("http://x:9989", "http://x:9989/v1"),
    ("http://x:9989/", "http://x:9989/v1"),
    ("http://x:9989/v1", "http://x:9989/v1"),
    ("https://routerai.ru/api/v1/", "https://routerai.ru/api/v1"),
    ("", "/v1"),
])
def test_server_base_url(host, expect):
    assert C.server_base_url(host) == expect


def test_probe_server_ok(monkeypatch):
    """Живой сервер: адрес берётся из HOST, ключ — Bearer, модель ищется без
    учёта регистра, таймаут проверки короткий (не рабочий)."""
    seen = _probe_with(monkeypatch, body=b'{"data":[{"id":"A/Model"},{"id":"x"}]}')
    out = C.probe_server("http://127.0.0.1:9999", "k", model="a/model")
    assert seen["url"] == "http://127.0.0.1:9999/v1/models"
    assert seen["headers"] == {"Authorization": "Bearer k"}
    assert seen["timeout"] == C.PROBE_TIMEOUT
    assert out["ok"] and out["status"] == 200
    assert out["models"] == 2 and out["has_model"] is True
    assert out["error"] == "" and out["ms"] >= 0


def test_probe_server_no_key_and_no_model(monkeypatch):
    """Без ключа заголовок не шлётся вовсе; без модели в конфиге сравнивать
    нечего — has_model остаётся None, а не False."""
    seen = _probe_with(monkeypatch, body=b'{"data":[{"id":"a"}]}')
    out = C.probe_server("http://x:1")
    assert seen["headers"] == {}
    assert out["ok"] and out["models"] == 1 and out["has_model"] is None


def test_probe_server_model_missing(monkeypatch):
    """Сервер жив, модели из конфига в списке нет — это отдельный вердикт."""
    _probe_with(monkeypatch, body=b'{"data":[{"id":"a"},{"id":"b"}]}')
    out = C.probe_server("http://x:1", model="c")
    assert out["ok"] and out["has_model"] is False


@pytest.mark.parametrize("body", [b"", b"not json", b'{"data": null}', b"[]"])
def test_probe_server_body_not_parseable(monkeypatch, body):
    """Неразобранное тело — не ошибка: сервер жив, моделей ноль."""
    _probe_with(monkeypatch, body=body)
    out = C.probe_server("http://x:1")
    assert out["ok"] and out["models"] == 0 and out["has_model"] is None


def test_probe_server_http_error(monkeypatch):
    """Не 200 — ответ роутера часто объясняет причину, его и показываем."""
    _probe_with(monkeypatch, status=401, body=b'{"error":"invalid key"}')
    out = C.probe_server("http://x:1")
    assert not out["ok"] and out["status"] == 401
    assert out["error"].startswith("HTTP 401") and "invalid key" in out["error"]


@pytest.mark.parametrize("exc,part", [
    (C.ConnectTimeout("x"), "соединение не установлено"),
    (C.ReadTimeout("x"), "ответ не пришёл"),
    (C.BrokenStream("x"), "оборвалось"),
    (T.TransportError("иная причина"), "иная причина"),
])
def test_probe_server_transport_errors(monkeypatch, exc, part):
    """Ошибки транспорта — человеческий текст без имён библиотек."""
    _probe_with(monkeypatch, raise_with=exc)
    out = C.probe_server("http://x:1", timeout=5)
    assert not out["ok"] and part in out["error"]

def test_provider_list():
    """Список идентификаторов: разделители любые, регистр — нижний, пусто → []."""
    assert C.provider_list("") == []
    assert C.provider_list(None) == []
    assert C.provider_list("  ") == []
    assert C.provider_list("DeepInfra, Google ") == ["deepinfra", "google"]
    assert C.provider_list("anthropic;azure openai") == [
        "anthropic", "azure", "openai"]


@pytest.mark.parametrize("env_data,expect", [
    # пусто — ключ не отправляется вовсе: балансирует роутер
    ({}, {}),
    ({"PROVIDER_ORDER": "deepinfra"}, {"order": ["deepinfra"]}),
    # allow_fallbacks без order бессмысленен, а true — и так дефолт
    ({"PROVIDER_ALLOW_FALLBACKS": "0"}, {}),
    ({"PROVIDER_ORDER": "deepinfra", "PROVIDER_ALLOW_FALLBACKS": "1"},
     {"order": ["deepinfra"]}),
    ({"PROVIDER_ORDER": "deepinfra", "PROVIDER_ALLOW_FALLBACKS": "0"},
     {"order": ["deepinfra"], "allow_fallbacks": False}),
    ({"PROVIDER_ONLY": "openai", "PROVIDER_IGNORE": "google",
      "PROVIDER_COUNTRY": "RU"},
     {"only": ["openai"], "ignore": ["google"], "country": "ru"}),
])
def test_provider_settings_matrix(monkeypatch, env_data, expect):
    for k in C.PROVIDER_KEYS:
        monkeypatch.delenv(k, raising=False)
    assert C.provider_settings(env_data) == expect


def test_provider_settings_env_over_file(monkeypatch):
    """Окружение перекрывает файл точечно — те же слои, что у рассуждений."""
    for k in C.PROVIDER_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PROVIDER_ONLY", "yandex")
    assert C.provider_settings({"PROVIDER_ONLY": "openai",
                                "PROVIDER_COUNTRY": "us"}) == {
        "only": ["yandex"], "country": "us"}


@pytest.mark.parametrize("bad", ["много", None, "-5"])
def test_reasoning_fields_bad_budget_is_zero(bad):
    """Нечисловой бюджет — 0 (не отправляем), а не падение стадии.

    Значения мусорные намеренно: budget объявлен object, приводит его
    _as_budget — и не имеет права ронять стадию."""
    fields = C.reasoning_fields("on", "anthropic", "", bad)
    assert fields == {"thinking": {"type": "adaptive"}}
    fields = C.reasoning_fields("on", "dashscope", "", bad)
    assert fields == {"enable_thinking": True, "thinking_budget": 8192}


# ══════════════════════════════════════════════════════════════════════
# ner_pick_non_voted: одно значение не голосующих полей (NER_NON_VOTED_MODE)
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "mode,old,new,want",
    [
        ("last", "первое", "второе", "второе"),
        ("first", "первое", "второе", "первое"),
        ("longest", "короткое", "длинное значение", "длинное значение"),
        ("shortest", "короткое", "длинное значение", "короткое"),
        # пустое значение — не соперник: непустое побеждает в любом режиме
        ("last", "", "значение", "значение"),
        ("first", "значение", "", "значение"),
        ("longest", None, "значение", "значение"),
        ("shortest", "", None, ""),
        # пробелы по краям не влияют на длину: значения сравниваются чищеными
        ("shortest", "  а  ", "абв", "а"),
    ],
)
def test_ner_pick_non_voted(mode, old, new, want):
    """Режим выбора значения поля notes (реестр действует только на него)."""
    assert C.ner_pick_non_voted(old, new, mode) == want


@pytest.mark.parametrize(
    "mode,cap,want",
    [
        ("longest", 7, "длинное"),      # победитель обрезан по потолку
        ("longest", 0, "длинное значение"),   # 0 — без ограничения
        ("last", 7, "длинное значение"),      # прочие режимы не обрезают
        ("longest", "abc", "длинное значение"),  # битый потолок — как 0
    ],
)
def test_ner_pick_non_voted_max_len(mode, cap, want):
    """NER_NON_VOTED_MAX_LEN (СИМВОЛЫ) обрезает только «самое длинное»."""
    assert C.ner_pick_non_voted("короткое", "длинное значение", mode, cap) == want


def test_ner_pick_non_voted_is_nfc():
    """И старое, и новое значение проходят NFC (§7): «и» + ударение ≠ «и»."""
    composed = unicodedata.normalize("NFC", "формат")
    decomposed = unicodedata.normalize("NFD", "формат")
    assert C.ner_pick_non_voted(composed, decomposed, "first") == composed


# ──────────────────────────────────────────────────────────────────────
# FTS5: битый запрос — пустой результат + предупреждение (тихая пустота
# неотличима от «совпадений нет»)
# ──��───────────────────────────────────────────────────────────────────
class _WarnLog:
    def __init__(self):
        self.warns = []

    def warning(self, m):
        self.warns.append(m)


def test_fts_broken_query_warns_with_logger():
    db = C.build_fts_index("Линь Шуй вошла в зал.", 100)
    lg = _WarnLog()
    assert C.fts_search_all(db, '"незакрытая', lg) == []
    assert C.fts_search_first(db, '"незакрытая', lg) is None
    assert C.fts_search_ids_all(db, '"незакрытая', lg) == set()
    assert len(lg.warns) == 3
    assert all("FTS5-запрос не выполнен" in w for w in lg.warns)
    # нормальный запрос — без предупреждений
    assert C.fts_search_all(db, '"Линь Шуй"', lg)
    assert len(lg.warns) == 3
    # без logger — тихая совместимость (старые вызовы)
    assert C.fts_search_all(db, '"незакрытая') == []
    db.close()


def test_parse_rag_suggestions_list_field_json():
    """Составное поле (aliases) в ответе LLM — JSON-строкой, а не repr:
    diff_ner_records сравнивает json.dumps записи с new, apply_ner_patches
    разбирает new через json.loads."""
    out = C.parse_rag_suggestions(
        '[{"term": "林", "aliases": ["Куньлунь", "Гора"], "reason": "r"}]',
        fields=("type", "translation", "aliases"))
    assert out == [{"term": "林", "reason": "r",
                    "aliases": '["Куньлунь", "Гора"]'}]
    items = {"林": {"term": "林", "aliases": ["Куньлунь"]}}
    patches = C.diff_ner_records(out, items, ["aliases"])
    assert len(patches) == 1
    assert patches[0]["old"] == '["Куньлунь"]'
    assert patches[0]["new"] == '["Куньлунь", "Гора"]'
    # round-trip: патч применяется и даёт список, а не строку
    items2 = [{"term": "林", "aliases": ["Куньлунь"]}]
    applied, _ = C.apply_ner_patches(
        items2, [C.review_entry(p) for p in patches])
    assert applied and items2[0]["aliases"] == ["Куньлунь", "Гора"]


def test_review_entry_unknown_status_rejected():
    """Незнакомый непустой статус — «отклонить» с предупреждением
    (опечатка человека не превращает правку в применяемую); пустой
    статус legacy-патчей — «принять»."""
    lg = _WarnLog()
    e = C.review_entry({"term": "A", "field": "notes", "old": "x",
                        "new": "y", "status": "принято"}, logger=lg)
    assert e is not None and e["status"] == C.REVIEW_REJECT
    assert any("принято" in w for w in lg.warns)
    e0 = C.review_entry({"term": "A", "field": "notes", "old": "x",
                         "new": "y"})
    assert e0 is not None and e0["status"] == C.REVIEW_ACCEPT
    e5 = C.review_entry({"term": "A", "field": "notes", "old": "x",
                         "new": "y", "status": " ПРИНЯТЬ "})
    assert e5 is not None and e5["status"] == C.REVIEW_ACCEPT


# ══════════════════════════════════════════════════════════════════════
# проверка промпт-файла стадии (prompt_check_result / write_prompt_check)
# ══════════════════════════════════════════════════════════════════════

_PC_CONTRACT = (
    ("prompt_pass1", "первый проход (извлечение глоссария)", ("chunk_text",)),
    ("prompt_pass2", "второй проход", ("chunk_text", "ner_json")),
)


def test_prompt_check_none_without_file():
    """Пустой выбор — не проблема: стадия честно на встроенном промпте."""
    res = C.prompt_check_result("ner", "", _PC_CONTRACT)
    assert res["state"] == "none" and res["problems"] == []
    assert "встроенным" in res["notes"][0]


def test_prompt_check_missing_file_is_problem():
    res = C.prompt_check_result("ner", "prompts/nope.txt", _PC_CONTRACT)
    assert res["state"] == "missing" and res["tags"] == []
    assert res["problems"] == ["файл промпта не найден: prompts/nope.txt"]


def test_prompt_check_empty_file_is_problem(tmp_path):
    f = tmp_path / "p.txt"
    f.write_text("   \n\n", encoding="utf-8")
    res = C.prompt_check_result("ner", str(f), _PC_CONTRACT)
    assert res["state"] == "empty" and len(res["problems"]) == 1
    assert res["mtime"] is not None


def test_prompt_check_untagged_file(tmp_path):
    """Файл без тегов — проблема, а не «промпт целиком» (режим убран)."""
    f = tmp_path / "p.txt"
    f.write_text("Просто текст промпта без разметки", encoding="utf-8")
    res = C.prompt_check_result("wiki", str(f), _PC_CONTRACT)
    assert res["state"] == "file" and res["tags"] == []
    assert len(res["problems"]) == 1 and "нет ни одного тега" in res["problems"][0]


def test_prompt_check_reports_all_stage_modes(tmp_path):
    """Проверяются ВСЕ теги стадии: формы выбирают один режим, а честный
    отчёт обязан показать и остальные (тега нет, переменной нет)."""
    f = tmp_path / "p.txt"
    f.write_text("<prompt_pass1>\n{chunk_text}\n</prompt_pass1>\n",
                 encoding="utf-8")
    res = C.prompt_check_result("ner", str(f), _PC_CONTRACT)
    assert res["tags"] == ["prompt_pass1"]
    assert any("<prompt_pass2>" in p for p in res["problems"])
    assert res["notes"] == []

    f.write_text("<prompt_pass1>\n{chunk_text}\n</prompt_pass1>\n"
                 "<prompt_pass2>\n{chunk_text}\n{ner_json}\n</prompt_pass2>\n",
                 encoding="utf-8")
    res = C.prompt_check_result("ner", str(f), _PC_CONTRACT)
    assert res["problems"] == [] and res["tags"] == ["prompt_pass1",
                                                    "prompt_pass2"]


def test_prompt_check_missing_variable_names_it(tmp_path):
    f = tmp_path / "p.txt"
    f.write_text("<prompt_pass1>\n{chunk_text}\n</prompt_pass1>\n"
                 "<prompt_pass2>\n{chunk_text}\n</prompt_pass2>\n",
                 encoding="utf-8")
    res = C.prompt_check_result("ner", str(f), (
        ("prompt_pass1", "первый проход", ("chunk_text",)),
        ("prompt_pass2", "второй проход", ("chunk_text", "ner_json")),
    ))
    assert res["problems"] == ["в <prompt_pass2> (второй проход) нет "
                               "переменной {ner_json}"]


def test_prompt_check_json_tags_notes_and_breakage(tmp_path):
    """wiki: служебного JSON-тега может не быть (это note), но битый JSON —
    уже проблема."""
    contract = (("prompt_wiki_article", "статья вики",
                 ("translation", "relations_label")),)
    jt = ("wiki_markers", "wiki_type_order")
    f = tmp_path / "w.txt"
    f.write_text("<prompt_wiki_article>\n{translation} {relations_label}"
                 "\n</prompt_wiki_article>\n"
                 "<wiki_markers>\n{битый\n</wiki_markers>\n",
                 encoding="utf-8")
    res = C.prompt_check_result("wiki", str(f), contract, jt)
    assert res["problems"] and "битый JSON" in res["problems"][0]
    assert res["notes"] == ["служебного тега <wiki_type_order> нет — "
                            "значение встроенное"]

    f.write_text("<prompt_wiki_article>\n{translation} {relations_label}"
                 "\n</prompt_wiki_article>\n"
                 "<wiki_markers>\n[\"#\", \"#\"]\n</wiki_markers>\n"
                 "<wiki_type_order>\n[]\n</wiki_type_order>\n",
                 encoding="utf-8")
    res = C.prompt_check_result("wiki", str(f), contract, jt)
    assert res["problems"] == [] and res["notes"] == []
    assert set(res["tags"]) == {"prompt_wiki_article", "wiki_markers",
                                "wiki_type_order"}


def test_prompt_check_stale_placeholders_are_problems(tmp_path):
    """Плейсхолдер, который стадия больше не подставляет, — проблема, а не
    молчание: подстановки нет, и литерал уходит в запрос модели."""
    contract = (("polish", "полировка", ("original_text", "ner_block")),)
    stale = (("female_names", "справочник полов убран"),
             ("male_names", "справочник полов убран"))
    f = tmp_path / "p.txt"
    f.write_text("<polish>\nЖ:\n{female_names}\n{original_text}\n"
                 "{ner_block}\n</polish>\n", encoding="utf-8")
    res = C.prompt_check_result("pipeline", str(f), contract, stale=stale)
    assert len(res["problems"]) == 1
    assert "{female_names}" in res["problems"][0]
    # male_names в файле нет — о нём и замечания нет
    assert not any("{male_names}" in p for p in res["problems"])
    # чистый файл — ни одного замечания
    f.write_text("<polish>\n{original_text}\n{ner_block}\n</polish>\n",
                 encoding="utf-8")
    assert C.prompt_check_result("pipeline", str(f), contract,
                                 stale=stale)["problems"] == []


def test_write_prompt_check_writes_readable_json(tmp_path):
    out = tmp_path / "tmp" / "prompt_check.json"
    C.write_prompt_check(str(out), {"stage": "ner", "problems": ["нет тега"]})
    assert json.loads(out.read_text(encoding="utf-8"))["problems"] == ["нет тега"]


# ══════════════════════════════════════════════════════════════════════
# ОТМЕТКИ «ОТВЕТ ИДЁТ» (_Heartbeat, одна нить на логгер)
# ══════════════════════════════════════════════════════════════════════
class _ListLog:
    """Логгер-копиlka: info (...) с форматом %-строки складывается в lines."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self._lock = threading.Lock()

    def info(self, msg, *args) -> None:
        with self._lock:
            self.lines.append(msg % args if args else msg)


def _sleep(seconds: float) -> None:
    """Ожидание в тестах незаметно для фикстуры `_no_sleep`.

    Фикстура гасит `C.time.sleep`, а `C.time` — тот же модуль, что `time`
    здесь; ждём через событие threads, чтобы тесты отметок не зависели от
    подмены."""
    threading.Event().wait(seconds)


def test_heartbeat_one_line_for_many_parallel_requests():
    """16 параллельных запросов дают ОДНУ строку за паузу, а не 16.

    Стадия держит до 16 потоков; с нитью отметок на каждый запрос лог
    получал залп одинаковых строк с одним счётом, и в нём терялся любой
    другой вывод."""
    log = _ListLog()
    gate = threading.Event()

    def worker() -> None:
        with C._Heartbeat(log, "[check]", 0.01):
            gate.wait(timeout=5)

    ts = [threading.Thread(target=worker) for _ in range(16)]
    for t in ts:
        t.start()
    deadline = time.monotonic() + 5
    while len(log.lines) < 2 and time.monotonic() < deadline:
        _sleep(0.01)
    gate.set()
    for t in ts:
        t.join(timeout=5)
    # отметок должно быть НЕ БОЛЬШЕ, чем пауз: за время работы запросов
    # по одной на поток их было бы в 16 раз больше
    assert 1 <= len(log.lines) <= 20, log.lines
    assert all("ответ идёт" in line for line in log.lines)


def test_heartbeat_silent_without_logger_or_interval():
    with C._Heartbeat(None, "[check]", 0.01):
        pass
    log = _ListLog()
    with C._Heartbeat(log, "[check]", 0):   # 0 — молчать
        pass
    assert log.lines == []


def test_heartbeat_stops_after_last_request():
    """Нить живёт, пока идёт хоть один запрос, и умирает с последним."""
    log = _ListLog()
    ticker = C._tick(log)
    gate = threading.Event()

    def worker() -> None:
        with C._Heartbeat(log, "[check]", 0.01):
            gate.wait(timeout=5)

    t = threading.Thread(target=worker)
    t.start()
    deadline = time.monotonic() + 5
    while not log.lines and time.monotonic() < deadline:
        _sleep(0.01)
    assert log.lines, "пока запрос идёт, отметка обязана появиться"
    gate.set()
    t.join(timeout=5)
    assert ticker._live == 0
    deadline = time.monotonic() + 5
    while ticker._thread is not None and time.monotonic() < deadline:
        _sleep(0.01)
    assert ticker._thread is None, "нить отметок осталась жить без запросов"


def test_heartbeat_ticker_is_shared_per_logger():
    a, b = _ListLog(), _ListLog()
    assert C._tick(a) is C._tick(a)
    assert C._tick(a) is not C._tick(b)


def test_heartbeat_writes_only_to_stage_log_file(tmp_path, capsys, monkeypatch):
    """Отметка идёт в ФАЙЛ лога стадии, а не в ленту запуска.

    Сторожу `web/pipeline.py` хватает отпечатка файла; человеку в ленте
    нужны события, а не пульс. Тикер пишет через логгер-двойник с одним
    файловым хендлером. В CLI stdout — терминал, там отметка полезна."""
    logger, log_path = C.setup_logging(str(tmp_path / "check.txt"))
    monkeypatch.setenv("WEB_PROGRESS", "1")   # web-режим: лента = stdout
    gate = threading.Event()
    ticker = C._tick(logger)
    ticker._file_log = ticker._file_only(logger)

    def worker() -> None:
        with C._Heartbeat(logger, "[check]", 0.01):
            gate.wait(timeout=5)

    t = threading.Thread(target=worker)
    t.start()
    deadline = time.monotonic() + 5
    while ticker._live == 0 and time.monotonic() < deadline:
        _sleep(0.01)
    _sleep(0.05)
    gate.set()
    t.join(timeout=5)

    assert "ответ идёт" in open(log_path, encoding="utf-8").read(), \
        "отметка обязана попасть в файл лога стадии"
    assert "ответ идёт" not in capsys.readouterr().out, \
        "лента запуска (stdout) отметками не засоряется"


# ══════════════════════════════════════════════════════════════════════
# КОНЕЦ ПРЕДЛОЖЕНИЯ (ends_sentence)
# ══════════════════════════════════════════════════════════════════════
def test_ends_sentence_basic():
    assert C.ends_sentence("Он ушёл.")
    assert C.ends_sentence("Он ушёл!")
    assert C.ends_sentence("Кто там?")
    assert C.ends_sentence("Стоп…")
    assert not C.ends_sentence("И тут он")
    assert not C.ends_sentence("Глава 12")


def test_ends_sentence_ignores_trailing_space():
    assert C.ends_sentence("Он ушёл.   \n\n  ")
    assert not C.ends_sentence("Он ушёл")


def test_ends_sentence_other_scripts():
    """Знаки всех письменностей: проверка не привязана к языку перевода."""
    for tail in ("结尾だ。", "終わり！", "نهاية؟", "अंत।", "أكمل ۔",
                 "끝。", "สิ้นสุด。", "ጨረሰ።", "།", "᠃"):
        assert C.ends_sentence(tail), tail


def test_ends_sentence_closing_quotes_and_brackets():
    """Реплика, закончившаяся кавычкой или скобкой, — закончена."""
    for tail in ("«Да»", "«Да!»", "(ушёл)", "«Сказал: „да“»", "[8]"):
        assert C.ends_sentence(tail), tail


def test_ends_sentence_empty_is_not_whole():
    for t in ("", "   ", "\n\n", None):
        assert not C.ends_sentence(t)


def test_sentence_end_chars_cover_common_scripts():
    """Набор не сводится к «.!?»: в нём есть CJK, арабский, данда."""
    for ch in "。！？؟۔।།᠃":
        assert ch in C.SENTENCE_END_CHARS, ch


# ══════════════════════════════════════════════════════════════════════
# границы чанков и смещения глав (подпись чанка главами книги)
# ══════════════════════════════════════════════════════════════════════
def test_split_text_smart_spans_same_chunks_as_split():
    """Границы не меняют разбивку: спан-версия — тот же результат."""
    text = ("Предложение номер раз. " * 400) + "\n" + ("Строка.\n" * 20)
    assert (C.split_text_smart_spans(text, target_tokens=500)[0]
            == C.split_text_smart(text, target_tokens=500))


def test_split_text_smart_spans_cover_short_line_segments():
    """Длинная строка режется по предложениям — спаны указывают на них.

    Разделители (пробелы между предложениями) в чанк не попадают, поэтому
    спаны не обязаны покрывать текст встык, но обязаны быть внутри него,
    идти по возрастанию и указывать на настоящий кусок строки.
    """
    text = "Первое предложение. Второе предложение! Третье? " * 60 + "\n"
    chunks, spans = C.split_text_smart_spans(text, target_tokens=200,
                                             multiplier=1.3)
    assert len(chunks) == len(spans) > 1
    prev = 0
    for (start, end), chunk in zip(spans, chunks):
        assert 0 <= start <= end <= len(text)
        assert start >= prev
        prev = start
        # первое слово чанка стоит там, куда указывает спан
        first_word = chunk.split()[0]
        assert text[start:end].startswith(first_word[:4])


def test_compile_chapter_text_offsets(tmp_path):
    """offsets: номер главы и её место в склеенном тексте (для подписи чанков)."""
    root = tmp_path / "chapters"
    for num, body in ((1, "первая\n"), (2, "вторая глава\n")):
        d = root / f"00000_{num}_x"
        d.mkdir(parents=True)
        (d / "chapter.txt").write_text(body, encoding="utf-8")
    text, info = C.compile_chapter_text(str(root), want="chapter")
    offsets = info["offsets"]
    assert [cid for cid, _, _ in offsets] == [1, 2]
    for cid, start, end in offsets:
        body = text[start:end]
        assert body == ("первая\n" if cid == 1 else "вторая глава\n")
    # между главами ровно один разделитель склейки
    assert text[offsets[0][2]:offsets[1][1]] == "\n"


def test_compile_chapter_text_offsets_respect_range(tmp_path):
    """Диапазон глав: смещения считаются по собранному тексту, а не по книге."""
    root = tmp_path / "chapters"
    for num in (1, 2, 3):
        d = root / f"00000_{num}_x"
        d.mkdir(parents=True)
        (d / "chapter.txt").write_text(f"глава {num}\n", encoding="utf-8")
    text, info = C.compile_chapter_text(str(root), want="chapter",
                                        start=2, end=3)
    assert [cid for cid, _, _ in info["offsets"]] == [2, 3]
    assert text.startswith("глава 2")




# ══════════════════════════════════════════════════════════════════════
# ПОВТОРЫ (fragment_occurrences)
# ══════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("text,old,new,expect_ok", [
    # точная замена — посимвольно, форматирование не трогается
    ("карова здесь", "карова", "корова", True),
    # многострочная цитата и многострочная правка — переносы совпали
    # ТОЧНОЕ совпадение идёт первым и разрешает любую правку, в том числе
    # с другим числом переносов: здесь правит человек, а не модель гадает.
    # Точное совпадение — цитата ровно такая, как в файле.
    ("Первый абзац.\nВторой абзац.",
     "Первый абзац.\nВторой абзац.",
     "Первый абзац.\nВставка.\nВторой абзац.", True),
    # модель склеила цитату в одну строку, в файле перенос: мягкий поиск
    # находит кусок, но замена склеила бы абзацы — ОТКАЗ
    ("Первый абзац.\nВторой абзац.",
     "Первый абзац. Второй абзац.",
     "Первый абзац. Вставка. Второй абзац.", False),
    # обратное: в файле одна строка, в правке переносов БОЛЬШЕ — мягкой
    # замены не требуется (точное совпадение идёт первым), но это и есть
    # вставка абзаца, поэтому правка применяется
    ("Первый абзац. Второй абзац.",
     "Первый абзац. Второй абзац.",
     "Первый абзац.\nВставка.\nВторой абзац.", True),
    # типографика: кавычки/тире/многоточие — мягкий поиск, переносы целы
    ("Он сказал: «идём» — и ушёл.",
     "Он сказал: \"идём\" - и ушёл.",
     "Он сказал: «уходим» — и ушёл.", True),
    # не найден вовсе
    ("совсем другой текст", "нет такого куска", "замена", False),
])
def test_apply_flex_fix_keeps_line_breaks(text, old, new, expect_ok):
    """Правка не должна склеивать абзацы: мягкий поиск совпадает через
    «\n» (`\s+`), и замена однострочной цитаты многострочного куска
    съедала переносы — на живой главе 137 → 135."""
    out, ok = C.apply_flex_fix(text, old, new)
    assert ok == expect_ok
    if not ok:
        assert out is None
        return
    # ГЛАВНОЕ: мягкий путь не теряет ни одного переноса. Точный путь
    # правит форматирование по воле человека и проверкой не ограничен.
    assert out is not None
    if old not in text:
        assert out.count("\n") == text.count("\n"), (text, out)


def test_apply_flex_fix_exact_match_wins():
    """Точное совпадение обрабатывается ПЕРВЫМ: если цитата есть в файле
    посимвольно, мягкий путь не нужен и форматирование не сверяется —
    правка ложится дословно."""
    text = "Абзац один.\nАбзац два."
    out, ok = C.apply_flex_fix(text, "Абзац один.", "Абзац первый.")
    assert ok
    assert out == "Абзац первый.\nАбзац два."


def test_apply_fail_note_names_line_break_reason():
    """Причина отказа называется человеку: «переносы не совпали» отличается
    от «фрагмент не найден», и путать их нельзя."""
    from cli.translate_check_llm import _apply_fail_note
    text = "Первый абзац.\nВторой абзац."
    e = {"old": "Первый абзац. Второй абзац."}
    assert "переносы" in _apply_fail_note(text, e)
    e2 = {"old": "нет такого"}
    assert "не найден" in _apply_fail_note(text, e2)


def test_fragment_occurrences_counts_all_matches():
    """Повторы считаются по тексту: по этому счёту отбрасывается цитата,
    у которой неоднозначный адрес."""
    assert C.fragment_occurrences("текст текст", "текст") == 2
    assert C.fragment_occurrences("текст", "нет такого") == 0
    assert C.fragment_occurrences("", "х") == 0
