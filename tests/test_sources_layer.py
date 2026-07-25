"""База знаний о сайтах: две папки (твоя + встроенная), сборка ссылок, flows, оверрайды.

Ключевое для кита: ТВОЯ база живёт отдельно от пакета и перекрывает встроенные примеры —
иначе обновление через pip затирало бы накопленные знания.

Запуск: python tests/test_sources_layer.py   ИЛИ   python -m pytest tests/test_sources_layer.py -q
"""

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_TMP = tempfile.mkdtemp(prefix="webengine-test-")
os.environ["WEBENGINE_HOME"] = _TMP
os.environ["WEBENGINE_SOURCES"] = str(Path(_TMP) / "sources")

from webengine import sources as S  # noqa: E402


def _refresh():
    S._CACHE = None


def test_deep_merge():
    base = {"fetch": {"strategy": "a", "scroll": False}, "notes": "x"}
    ov = {"fetch": {"scroll": True}, "notes": "y"}
    m = S._deep_merge(base, ov)
    assert m["fetch"] == {"strategy": "a", "scroll": True}   # вложенный мёрж
    assert m["notes"] == "y"


def test_bundled_examples_load():
    """Кит везёт образцы: шаблон и один реальный сайт, который берётся без браузера."""
    _refresh()
    wiki = S.get_source("ru.wikipedia.org")
    assert wiki is not None
    assert wiki.strategy == "requests", "википедии браузер не нужен — это и показывает образец"
    assert wiki.flow("search"), "образец обязан показывать рецепт входа в поиск"

    tpl = S.get_source("template.invalid")
    assert tpl is not None and tpl.fetch.get("needs_browser") is True
    assert tpl.filter_steps("only_in_stock"), "шаблон показывает и клик-фильтры"
    assert tpl.filter_steps("нет_такого") == []


def test_search_url_and_filters():
    """Ссылка собирается из шаблона, а кодировка фильтров берётся из базы — ровно ради
    этого её и ведут (один раз выяснили → дальше не гадаем)."""
    _refresh()
    url = S.build_search_url("template.invalid", "кофемолка")
    assert url.startswith("https://template.invalid/search?q=")
    assert "%D0%BA%D0%BE%D1%84" in url, "запрос должен быть заэкранирован"

    filtered = S.build_url("template.invalid", "catalog", params={"category": "tools"},
                           filters={"price_min": 1000, "price_max": 5000})
    assert filtered.startswith("https://template.invalid/c/tools")
    assert "price_from=1000" in filtered and "price_to=5000" in filtered


def test_user_dir_overrides_bundled():
    """Свой файл сильнее встроенного: пользователь всегда может переопределить поставку."""
    user_dir = Path(os.environ["WEBENGINE_SOURCES"])
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "template.invalid.json").write_text(json.dumps({
        "domain": "template.invalid", "name": "Мой оверрайд",
        "fetch": {"strategy": "requests"}, "parsers": {}, "urls": {},
    }, ensure_ascii=False), encoding="utf-8")
    _refresh()
    src = S.get_source("template.invalid")
    assert src.name == "Мой оверрайд"
    assert src.strategy == "requests"


def test_upsert_writes_to_user_dir_not_package():
    """probe-fetcher дописывает находки — они обязаны лечь в пользовательскую папку,
    иначе pip-обновление их снесёт (а в read-only окружении запись просто упадёт)."""
    _refresh()
    src = S._source_from_dict({
        "domain": "new.test", "name": "Новый", "fetch": {"strategy": "farm"},
        "parsers": {}, "urls": {},
    })
    path = S.upsert(src)
    assert Path(path).parent == Path(os.environ["WEBENGINE_SOURCES"])
    assert not str(path).startswith(str(S._PKG_DIR)), "в каталог пакета писать нельзя"
    _refresh()
    assert S.get_source("new.test").name == "Новый"


def test_validate_reports_broken_json():
    bad = Path(os.environ["WEBENGINE_SOURCES"]) / "broken.test.json"
    bad.write_text("{ это не json ", encoding="utf-8")
    try:
        names = [n for n, _ in S.validate()]
        assert "broken.test.json" in names, "битый файл должен быть назван, а не проглочен"
    finally:
        bad.unlink()
        _refresh()


if __name__ == "__main__":
    test_deep_merge()
    test_bundled_examples_load()
    test_search_url_and_filters()
    test_user_dir_overrides_bundled()
    test_upsert_writes_to_user_dir_not_package()
    test_validate_reports_broken_json()
    print("OK: база сайтов — образцы, сборка ссылок с фильтрами, своя папка сильнее пакета.")
