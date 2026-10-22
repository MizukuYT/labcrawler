from pathlib import Path

import pytest

from lc_agent.parsers.kinescope import ParseError, parse_page
from lc_mock.server import page_html

FIX = Path(__file__).parent.parent / "fixtures"


def test_fixture_page_without_download_block():
    m = parse_page((FIX / "kinescope_page.html").read_text(encoding="utf-8"))
    assert m.title == "Пример материала № 200673499"
    assert m.video_uuid and m.qualities == [360, 480, 720]
    assert m.duration_s == pytest.approx(6374.342)
    assert m.hls_url.endswith("master.m3u8")
    assert m.download_allowed is False and m.direct_url is None     # HLS не даёт права скачивания
    assert m.page_url.startswith("http://kinescope.test/")


def test_explicit_permission_only_with_direct_url():
    m = parse_page(page_html(10, "http://m", "t", True, "video/mp4", 123))
    assert m.download_allowed and m.direct_url == "http://m/files/10.mp4" and m.size == 123
    m2 = parse_page(page_html(10, "http://m", "t", False, "video/mp4", 123))
    assert not m2.download_allowed and m2.direct_url is None


def test_title_with_html_and_unicode():
    m = parse_page(page_html(1, "http://m", '<b>"Тест" & co</b>', False, "video/mp4", 1))
    assert m.title == '<b>"Тест" & co</b>'      # данные, а не разметка: экранирует уже слой отображения


def test_braces_and_quotes_inside_strings_do_not_break_extraction():
    m = parse_page(page_html(2, "http://m", 'a } { "quoted" \\ back', False, "video/mp4", 1))
    assert m.title == 'a } { "quoted" \\ back'


def test_json_ld_fallback():
    html = ('<html><head><title>T</title><script type="application/ld+json">'
            '{"name":"LD name","duration":"PT1H2M3S"}</script></head></html>')
    m = parse_page(html)
    assert m.title == "LD name" and m.duration_s == 3723


@pytest.mark.parametrize("bad", ["", "<html><body>login required</body></html>", "var playerOptions = {broken",
                                 '<script>var playerOptions = {"playlist": []};</script>'])
def test_changed_layout_raises_parse_error(bad):
    with pytest.raises(ParseError):
        parse_page(bad)


def test_missing_title_raises():
    with pytest.raises(ParseError):
        parse_page('<script>var playerOptions = {"playlist":[{"id":"x","title":"  "}]};</script>')


def _page_with_item(item_json: str) -> str:
    """Страница в формате kinescope: `var playerOptions = {...}` с одним элементом плейлиста."""
    return ('<html><head><title>Тест</title></head><body><script>var playerOptions = {"playlist": [' + item_json + ']};</script></body></html>')


@pytest.mark.parametrize("poster", ['"https://cdn.example/p.jpg"', '{"src": "https://cdn.example/p.jpg"}', "null", "[]", "5", '{"src": 5}'])
def test_poster_may_be_a_string_object_or_junk(poster):
    """Регрессия с настоящего kinescope.io: poster бывает строкой, разбор падал AttributeError, а блок возвращался по кругу."""
    m = parse_page(_page_with_item('{"id": "u1", "title": "Видео", "poster": ' + poster + ', "meta": {"duration": 12}}'))
    assert m.title == "Видео" and m.duration_s == 12
    assert m.poster_url in (None, "https://cdn.example/p.jpg")


@pytest.mark.parametrize("field", ['"meta": "x"', '"qualityLabels": []', '"sources": "hls"', '"sources": {"hls": "u", "shakahls": 3}'])
def test_unexpected_shapes_of_nested_fields_do_not_raise(field):
    m = parse_page(_page_with_item('{"title": "Видео", ' + field + '}'))
    assert m.title == "Видео" and m.hls_url is None
