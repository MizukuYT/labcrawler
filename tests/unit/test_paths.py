import os
from pathlib import Path

import pytest

from lc_common.paths import PathEscape, id_prefix, item_dir, resolve_inside, safe_extension, sanitize_title


def test_item_dir_layout(tmp_path):
    d = item_dir(tmp_path, 200673499)
    assert d == (tmp_path / "200" / "200673499").resolve()


def test_id_prefix():
    assert id_prefix(5) == "5"
    assert id_prefix(200673499) == "200"


def test_traversal_rejected(tmp_path):
    with pytest.raises(PathEscape):
        resolve_inside(tmp_path, "../x")
    with pytest.raises(PathEscape):
        resolve_inside(tmp_path, "a", "..", "..", "x")
    other = "C:\\Windows" if os.name == "nt" else "/etc"
    with pytest.raises(PathEscape):
        resolve_inside(tmp_path, other)


def test_inside_ok(tmp_path):
    assert resolve_inside(tmp_path, "a", "b.txt") == (tmp_path / "a" / "b.txt").resolve()


def test_symlink_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("нет прав на создание симлинков")
    with pytest.raises(PathEscape):
        resolve_inside(root, "link", "file")


def test_sanitize_title():
    t = sanitize_title("a\x00b\u202e" + "x" * 5000)
    assert "\x00" not in t and "\u202e" not in t
    assert len(t) <= 200
    assert sanitize_title("  a \n\t b  ") == "a b"
    assert sanitize_title("Вебинар: данные") == "Вебинар: данные"


def test_title_never_escapes_dir(tmp_path):
    # название не участвует в пути вообще: каталог зависит только от id
    assert item_dir(tmp_path, 7) == (tmp_path / "7" / "7").resolve()


@pytest.mark.parametrize(
    "v,ext",
    [("video/mp4", "mp4"), ("video/webm; codecs=vp9", "webm"), ("../../evil.sh", "bin"),
     ("x.mp4", "mp4"), (None, "bin"), ("application/octet-stream", "bin"), ("a/b.mp4", "mp4")],
)
def test_safe_extension(v, ext):
    assert safe_extension(v) == ext


def test_is_inside_pure_posix_and_windows():
    from lc_common.paths import is_inside_pure as f

    assert f("/data/videos", "/data/videos/200/200673499/video.mp4")
    assert not f("/data/videos", "/data/videos/../etc/passwd")
    assert not f("/data/videos", "/data/videos2/x")        # соседний каталог с общим префиксом
    assert not f("/data/videos", "/etc/passwd")
    assert not f("/data/videos", "relative/x")
    assert not f("/data", "/data/a\x00b")
    assert f("D:\\data", "D:\\data\\200\\1\\v.mp4")
    assert f("D:\\data", "d:/data/1/v.mp4")
    assert not f("D:\\data", "D:\\data\\..\\x")
    assert not f("D:\\data", "E:\\data\\x")


def test_negative_id(tmp_path):
    with pytest.raises(PathEscape):
        item_dir(tmp_path, -1)
