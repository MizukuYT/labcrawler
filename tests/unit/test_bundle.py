"""Пакет агента: детерминированная сборка и безопасная распаковка (раздел 24, п. 7)."""
import io
import tarfile

import pytest

from lc_common import bundle as bd


def make_src(tmp_path, body="x = 1\n"):
    for pkg in bd.PACKAGES:
        d = tmp_path / pkg
        d.mkdir(parents=True, exist_ok=True)
        (d / "__init__.py").write_text("", encoding="utf-8")
        (d / "mod.py").write_text(body, encoding="utf-8")
        (d / "__pycache__").mkdir(exist_ok=True)
        (d / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"junk")
    return {pkg: tmp_path / pkg for pkg in bd.PACKAGES}


def test_build_is_deterministic_and_ignores_pycache(tmp_path):
    src = make_src(tmp_path)
    a, ida = bd.build_bundle(src)
    b, idb = bd.build_bundle(src)
    assert a == b and ida == idb and len(ida) == 16
    with tarfile.open(fileobj=io.BytesIO(a), mode="r:gz") as tf:
        assert all("__pycache__" not in n for n in tf.getnames())


def test_build_id_changes_with_content(tmp_path):
    src = make_src(tmp_path / "a")
    id1 = bd.local_build_id(src)
    (tmp_path / "a" / "lc_agent" / "mod.py").write_text("x = 2\n", encoding="utf-8")
    assert bd.local_build_id(src) != id1


def test_extract_roundtrip_gives_same_build_id(tmp_path):
    data, bid = bd.build_bundle(make_src(tmp_path / "src"))
    out = tmp_path / "out"
    assert bd.extract_bundle(data, out) == bid
    assert (out / "lc_agent" / "mod.py").read_text(encoding="utf-8") == "x = 1\n"
    assert bd.local_build_id({"lc_agent": out / "lc_agent", "lc_common": out / "lc_common"}) == bid


def _tar(entries):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tf:
        for name, data, kind in entries:
            ti = tarfile.TarInfo(name)
            if kind == "file":
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            else:
                ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tf.addfile(ti)
    return raw.getvalue()


@pytest.mark.parametrize("entries", [
    [("../evil.py", b"x", "file")],                     # выход за каталог
    [("/abs/evil.py", b"x", "file")],                   # абсолютный путь
    [("lc_agent/../../evil.py", b"x", "file")],
    [("other/mod.py", b"x", "file")],                   # чужой пакет
    [("lc_agent/run.sh", b"x", "file")],                # не .py
    [("lc_agent/link.py", b"", "link")],                # символическая ссылка
])
def test_unsafe_archives_are_rejected(tmp_path, entries):
    with pytest.raises(bd.BundleError):
        bd.extract_bundle(_tar(entries), tmp_path / "o")
    assert not list((tmp_path / "o").rglob("*.py"))


def test_garbage_and_oversize_rejected(tmp_path):
    with pytest.raises(bd.BundleError):
        bd.extract_bundle(b"not a tar", tmp_path / "o")
    with pytest.raises(bd.BundleError):
        bd.extract_bundle(b"0" * (bd.MAX_BUNDLE_BYTES + 1), tmp_path / "o")


def test_real_sources_have_stable_build_id():
    assert bd.local_build_id() == bd.local_build_id()
    data, bid = bd.build_bundle()
    assert bid == bd.local_build_id() and len(data) < bd.MAX_BUNDLE_BYTES
