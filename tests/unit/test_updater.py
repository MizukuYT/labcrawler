"""Самообновление агента: подпись предложения, проверка пакета, указатель сборки, откат (раздел 24, п. 7)."""
import hashlib
import json
import os

import pytest

from lc_agent import staging, updater
from lc_common import bundle as bd
from lc_common import signing as sg

KEY = sg.derive_key(b"m", "w", "t")


def make_pkg(tmp_path, body="x = 1\n"):
    src = {}
    for pkg in bd.PACKAGES:
        d = tmp_path / "src" / pkg
        d.mkdir(parents=True)
        (d / "__init__.py").write_text(body, encoding="utf-8")
        src[pkg] = d
    data, build = bd.build_bundle(src)
    sha = hashlib.sha256(data).hexdigest()
    offer = {"build": build, "sha256": sha, "size": len(data), "url": "/api/agent/package",
             "signature": sg.sign_blob(KEY, build, sha, len(data))}
    return data, offer


def test_offer_must_be_signed_with_the_workers_key():
    offer = {"build": "b", "sha256": "s", "size": 10, "url": "/api/agent/package",
             "signature": sg.sign_blob(KEY, "b", "s", 10)}
    updater.verify_offer(offer, KEY)
    with pytest.raises(updater.UpdateError) as e:
        updater.verify_offer(offer, sg.derive_key(b"other", "w", "t"))
    assert e.value.code == "bad_signature"
    with pytest.raises(updater.UpdateError):
        updater.verify_offer(offer, None)
    for k, v in (("size", 11), ("build", "evil"), ("sha256", "x")):
        with pytest.raises(updater.UpdateError) as e:
            updater.verify_offer({**offer, k: v}, KEY)
        assert e.value.code == "bad_signature"


def test_offer_url_and_size_are_validated():
    base = {"build": "b", "sha256": "s", "size": 10, "url": "/api/agent/package"}
    bad_url = {**base, "url": "https://evil.example/pkg"}
    bad_url["signature"] = sg.sign_blob(KEY, "b", "s", 10)
    with pytest.raises(updater.UpdateError) as e:
        updater.verify_offer(bad_url, KEY)
    assert e.value.code == "bad_url"
    huge = {**base, "size": bd.MAX_BUNDLE_BYTES + 1}
    huge["signature"] = sg.sign_blob(KEY, "b", "s", huge["size"])
    with pytest.raises(updater.UpdateError) as e:
        updater.verify_offer(huge, KEY)
    assert e.value.code == "bad_size"
    with pytest.raises(updater.UpdateError) as e:
        updater.verify_offer({"build": "b"}, KEY)
    assert e.value.code == "bad_offer"


def test_stage_package_success_sets_pointer(tmp_path):
    data, offer = make_pkg(tmp_path)
    state = tmp_path / "state"
    d = updater.stage_package(data, offer, state, current_build="old")
    assert (d / "lc_agent" / "__init__.py").exists()
    ptr = staging.read_pointer(state)
    assert ptr["build"] == offer["build"] and ptr["prev"] == "old" and ptr["confirmed"] is False and ptr["attempts"] == 0


@pytest.mark.parametrize("mutate,code", [
    (lambda data, offer: (data + b"x", offer), "checksum"),
    (lambda data, offer: (data, {**offer, "sha256": "0" * 64}), "checksum"),
    (lambda data, offer: (data, {**offer, "build": "0" * 16}), "build_mismatch"),
])
def test_stage_package_rejects_bad_content(tmp_path, mutate, code):
    data, offer = make_pkg(tmp_path)
    data, offer = mutate(data, offer)
    if code == "checksum" and len(data) != offer["size"]:
        offer = {**offer, "size": len(data)}
    with pytest.raises(updater.UpdateError) as e:
        updater.stage_package(data, offer, tmp_path / "state", None)
    assert e.value.code == code
    assert staging.read_pointer(tmp_path / "state") is None                     # указатель не назначен


# ----------------------------------------------------------------- staging

def stage(tmp_path, build="b1"):
    state = tmp_path / "state"
    staging.stage_dir(state, build).mkdir(parents=True)
    staging.activate(state, build, "old")
    return state


def test_reexec_sets_pythonpath_and_counts_attempts(tmp_path, monkeypatch):
    monkeypatch.delenv(staging.ENV_STAGED, raising=False)
    state = stage(tmp_path)
    calls = []
    assert staging.maybe_reexec(["--name", "w"], state, execve=lambda *a: calls.append(a)) is True
    exe, argv, env = calls[0]
    assert argv[-2:] == ["--name", "w"] and argv[1:3] == ["-m", "lc_agent"]
    assert env[staging.ENV_STAGED] == "b1" and env["PYTHONPATH"].split(os.pathsep)[0] == str(staging.stage_dir(state, "b1"))
    assert staging.read_pointer(state)["attempts"] == 1


def test_no_reexec_without_pointer_or_when_already_staged(tmp_path, monkeypatch):
    monkeypatch.delenv(staging.ENV_STAGED, raising=False)
    assert staging.maybe_reexec([], tmp_path / "state", execve=lambda *a: pytest.fail("не должен")) is False
    state = stage(tmp_path)
    monkeypatch.setenv(staging.ENV_STAGED, "b1")
    assert staging.maybe_reexec([], state, execve=lambda *a: pytest.fail("уже в сборке")) is False


def test_rollback_after_unconfirmed_attempts(tmp_path, monkeypatch):
    monkeypatch.delenv(staging.ENV_STAGED, raising=False)
    state = stage(tmp_path)
    for _ in range(staging.MAX_ATTEMPTS):
        assert staging.maybe_reexec([], state, execve=lambda *a: None) is True
    assert staging.maybe_reexec([], state, execve=lambda *a: pytest.fail("откат")) is False
    ptr = staging.read_pointer(state)
    assert ptr["disabled"] is True and "b1" in ptr["failed"]
    assert staging.failed_builds(state) == {"b1"}


def test_confirmed_build_resets_attempts(tmp_path, monkeypatch):
    monkeypatch.delenv(staging.ENV_STAGED, raising=False)
    state = stage(tmp_path)
    staging.maybe_reexec([], state, execve=lambda *a: None)
    monkeypatch.setenv(staging.ENV_STAGED, "b1")
    assert staging.mark_boot_ok(state) is True and staging.mark_boot_ok(state) is False
    ptr = staging.read_pointer(state)
    assert ptr["confirmed"] and ptr["attempts"] == 0
    monkeypatch.delenv(staging.ENV_STAGED)
    for _ in range(10):                                                         # подтверждённая сборка не откатывается
        assert staging.maybe_reexec([], state, execve=lambda *a: None) is True


def test_missing_stage_dir_disables_pointer(tmp_path, monkeypatch):
    monkeypatch.delenv(staging.ENV_STAGED, raising=False)
    state = stage(tmp_path)
    staging.stage_dir(state, "b1").rmdir()
    assert staging.maybe_reexec([], state, execve=lambda *a: pytest.fail("нет каталога")) is False
    assert json.loads((state / "updates" / "pointer.json").read_text())["disabled"] is True


def test_prune_keeps_recent_and_named(tmp_path):
    state = tmp_path / "state"
    for i, b in enumerate(("a", "b", "c", "d")):
        d = staging.stage_dir(state, b)
        d.mkdir(parents=True)
        os.utime(d, (1000 + i, 1000 + i))
    staging.prune(state, keep={"a"})
    left = {p.name for p in (state / "updates").iterdir()}
    assert left == {"a", "c", "d"}
