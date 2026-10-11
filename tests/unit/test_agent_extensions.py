"""Агент: дедупликация, репликатор, очередь загрузок, журнал (раздел 24, п. 3, 4, 5)."""
import asyncio
import hashlib
import json
import os

import pytest

from lc_agent import dedup, replicator
from lc_agent.journal import Journal
from lc_agent.queues import WorkQueue
from lc_common.paths import item_dir


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_item(storage, item_id, data: bytes, name="video.mp4"):
    d = item_dir(storage, item_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(data)
    (d / "metadata.json").write_text(json.dumps({"id": item_id}), encoding="utf-8")
    return d / name


@pytest.fixture()
def jr(tmp_path):
    j = Journal(tmp_path / "state" / "journal.db")
    yield j
    j.close()


# ----------------------------------------------------------------- журнал

def test_journal_blobs_and_replication_queue_survive_reopen(tmp_path):
    p = tmp_path / "j.db"
    j = Journal(p)
    j.blob_put("aa", 10, "/x/1")
    j.repl_put(5, 1, "/s")
    j.repl_put(6, 1, "/s")
    j.repl_set(6, "done")
    j.close()
    j2 = Journal(p)
    assert j2.blob_get("aa", 10) == "/x/1" and j2.blob_get("aa", 11) is None
    assert [r[0] for r in j2.repl_pending()] == [5] and j2.repl_counts() == {"pending": 1, "done": 1}
    j2.repl_set(5, "pending", "ошибка", bump=True)
    assert j2.repl_pending()[0][3] == 1
    j2.blob_remove("aa", 10)
    assert j2.blob_get("aa", 10) is None
    j2.close()


# ----------------------------------------------------------------- дедупликация

async def test_first_file_is_registered_second_becomes_hardlink(tmp_path, jr):
    data = b"A" * 5000
    p1, p2 = make_item(tmp_path, 100, data), make_item(tmp_path, 200, data)
    assert await dedup.apply_local(jr, tmp_path, p1, sha(data), len(data)) is None            # оригинал
    info = await dedup.apply_local(jr, tmp_path, p2, sha(data), len(data))
    assert info["method"] == "hardlink" and info["of"] == str(p1) and info["saved"] == 5000
    assert os.path.samefile(p1, p2) and p2.read_bytes() == data
    meta = json.loads((p2.parent / "metadata.json").read_text(encoding="utf-8"))
    assert meta["dedup"]["of"] == str(p1) and "dedup" not in json.loads((p1.parent / "metadata.json").read_text("utf-8"))
    assert not list(tmp_path.rglob("*.dedup.tmp"))


async def test_same_size_different_content_is_not_linked(tmp_path, jr):
    a, b = b"A" * 100, b"B" * 100
    p1, p2 = make_item(tmp_path, 1, a), make_item(tmp_path, 2, b)
    await dedup.apply_local(jr, tmp_path, p1, sha(a), 100)
    assert await dedup.apply_local(jr, tmp_path, p2, sha(b), 100) is None
    assert not os.path.samefile(p1, p2)


async def test_corrupted_original_is_never_linked_and_index_is_repaired(tmp_path, jr):
    data = b"X" * 300
    p1, p2 = make_item(tmp_path, 1, data), make_item(tmp_path, 2, data)
    await dedup.apply_local(jr, tmp_path, p1, sha(data), len(data))
    p1.write_bytes(b"Y" * 300)                                                                 # оригинал испорчен (тот же размер)
    assert await dedup.apply_local(jr, tmp_path, p2, sha(data), len(data)) is None
    assert not os.path.samefile(p1, p2) and p2.read_bytes() == data
    assert jr.blob_get(sha(data), len(data)) == str(p2)                                         # индекс теперь указывает на целую копию


async def test_deleted_original_drops_stale_index_entry(tmp_path, jr):
    data = b"Z" * 64
    p1, p2 = make_item(tmp_path, 1, data), make_item(tmp_path, 2, data)
    await dedup.apply_local(jr, tmp_path, p1, sha(data), 64)
    p1.unlink()
    assert await dedup.apply_local(jr, tmp_path, p2, sha(data), 64) is None
    assert jr.blob_get(sha(data), 64) == str(p2)


async def test_reprocessing_same_file_and_modes(tmp_path, jr):
    data = b"Q" * 64
    p1, p2 = make_item(tmp_path, 1, data), make_item(tmp_path, 2, data)
    await dedup.apply_local(jr, tmp_path, p1, sha(data), 64)
    assert await dedup.apply_local(jr, tmp_path, p1, sha(data), 64) is None                     # тот же файл — не дубликат самого себя
    assert await dedup.apply_local(jr, tmp_path, p2, sha(data), 64, mode="off") is None
    assert not os.path.samefile(p1, p2)
    assert await dedup.apply_local(None, tmp_path, p2, sha(data), 64) is None                   # без журнала — отключено
    assert (await dedup.apply_local(jr, tmp_path, p2, sha(data), 64, mode="reference"))["method"] == "hardlink"
    again = await dedup.apply_local(jr, tmp_path, p2, sha(data), 64)                            # повтор для уже связанного
    assert again["method"] == "hardlink" and os.path.samefile(p1, p2)


async def test_original_outside_storage_is_not_trusted(tmp_path, jr):
    storage = tmp_path / "storage"
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    data = b"S" * 40
    (outside / "f").write_bytes(data)
    jr.blob_put(sha(data), 40, str(outside / "f"))                                              # подложенная запись индекса
    p = make_item(storage, 3, data)
    assert await dedup.apply_local(jr, storage, p, sha(data), 40) is None
    assert not os.path.samefile(outside / "f", p)


def test_reference_replaces_data_with_pointer_and_keeps_metadata(tmp_path):
    p = make_item(tmp_path, 7, b"D" * 123)
    (p.parent / "audio.mp4").write_bytes(b"audio")
    freed = dedup.apply_reference(tmp_path, p.parent, {"server": "agent-1", "path": "/data/1/video.mp4", "external_id": 1})
    assert freed == 123 + 5 and not p.exists() and not (p.parent / "audio.mp4").exists()
    ref = json.loads((p.parent / "reference.json").read_text(encoding="utf-8"))
    assert ref["duplicate_of"]["server"] == "agent-1"
    meta = json.loads((p.parent / "metadata.json").read_text(encoding="utf-8"))
    assert meta["dedup"]["method"] == "reference" and meta["id"] == 7


# ----------------------------------------------------------------- репликатор

def test_read_ref_variants(tmp_path, monkeypatch):
    f = tmp_path / "k"
    f.write_text("secret\n", encoding="utf-8")
    monkeypatch.setenv("LC_TEST_KEY", "from-env")
    assert replicator.read_ref(str(f)) == "secret" and replicator.read_ref(f"file:{f}") == "secret"
    assert replicator.read_ref("env:LC_TEST_KEY") == "from-env" and replicator.read_ref(None) is None
    with pytest.raises(replicator.ReplicationError):
        replicator.read_ref("env:NO_SUCH_VAR_123")
    with pytest.raises(replicator.ReplicationError):
        replicator.read_ref(str(tmp_path / "нет"))


def test_item_files_skips_temporary_and_track_parts(tmp_path):
    d = make_item(tmp_path, 9, b"v").parent
    for name in ("video.mp4.part", "video.mp4.track-audio", "x.tmp", "audio.mp4"):
        (d / name).write_bytes(b"1")
    assert [p.name for p in replicator.item_files(d)] == ["audio.mp4", "metadata.json", "video.mp4"]
    assert replicator.item_files(tmp_path / "нет") == []


def test_dir_store_copies_verifies_and_blocks_traversal(tmp_path):
    store = replicator.build_store({"kind": "dir", "path": str(tmp_path / "bucket"), "prefix": "arch"})
    src = tmp_path / "storage"
    make_item(src, 4242, b"hello world")
    out = replicator.replicate_item_sync(store, src, 4242)
    assert {os.path.basename(o["path"]) for o in out} == {"video.mp4", "metadata.json"} and not [o for o in out if o.get("error")]
    video = next(o for o in out if o["path"].endswith("video.mp4"))
    assert video["sha256"] == sha(b"hello world") and video["size"] == 11
    assert (tmp_path / "bucket" / "arch" / "424" / "4242" / "video.mp4").read_bytes() == b"hello world"
    assert not list((tmp_path / "bucket").rglob("*.part"))
    with pytest.raises(replicator.ReplicationError):
        store.put_file(src / "424" / "4242" / "video.mp4", "../../escape", sha(b"hello world"))
    assert replicator.replicate_item_sync(store, src, 99999) == []                                # нечего реплицировать


def test_build_store_validation():
    with pytest.raises(replicator.ReplicationError):
        replicator.build_store({"kind": "s3"})
    with pytest.raises(replicator.ReplicationError):
        replicator.build_store({"kind": "dir"})
    with pytest.raises(replicator.ReplicationError):
        replicator.build_store({"kind": "ftp"})


def test_s3_store_reports_missing_secret_clearly(tmp_path):
    with pytest.raises(replicator.ReplicationError, match="секрет"):
        replicator.build_store({"kind": "s3", "endpoint_url": "http://127.0.0.1:1", "bucket": "b",
                                "access_key_ref": str(tmp_path / "нет"), "secret_key_ref": str(tmp_path / "нет")})


class FlakyStore:
    def __init__(self):
        self.calls = 0

    def key_for(self, rel):
        return rel

    def put_file(self, path, key, sha256):
        self.calls += 1
        if path.name == "video.mp4":
            raise OSError("диск хранилища недоступен")
        return {"uri": f"x://{key}", "etag": "e", "size": path.stat().st_size}


def test_failures_are_reported_per_file_not_raised(tmp_path):
    make_item(tmp_path, 5, b"data")
    out = replicator.replicate_item_sync(FlakyStore(), tmp_path, 5)
    bad = next(o for o in out if o["path"].endswith("video.mp4"))
    good = next(o for o in out if o["path"].endswith("metadata.json"))
    assert "OSError" in bad["error"] and "uri" not in bad and good["uri"].startswith("x://") and "error" not in good


# ----------------------------------------------------------------- очередь

async def test_work_queue_fifo_age_front_and_drop():
    q = WorkQueue()
    for i in range(3):
        await q.put(i)
    await q.put_front(None)                                                                      # метка остановки идёт первой
    assert q.qsize() == 3                                                                         # метки не считаются
    assert (await q.get())[1] is None and (await q.get())[1] == 0
    await asyncio.sleep(0.05)
    assert q.oldest_age() >= 0.04
    assert q.drop(lambda x: x == 1) == 1 and (await q.get())[1] == 2
    assert q.qsize() == 0 and q.oldest_age() == 0.0


async def test_work_queue_get_waits_for_put():
    q = WorkQueue()
    t = asyncio.create_task(q.get())
    await asyncio.sleep(0.05)
    assert not t.done()
    await q.put("x")
    assert (await asyncio.wait_for(t, 1))[1] == "x"
