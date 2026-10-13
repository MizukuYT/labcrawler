"""Недокачанные файлы без владельца (раздел 13: после гибели агента блок ушёл другому серверу) не копятся на диске."""
import time
from pathlib import Path

from lc_agent import reconcile
from lc_agent.downloader import remove_item_dir
from lc_agent.journal import Journal
from lc_common.paths import item_dir


def make(tmp_path: Path, journal: Journal, item_id: int, *, age_s: float, final: bool = False) -> Path:
    d = item_dir(tmp_path, item_id)
    d.mkdir(parents=True, exist_ok=True)
    part, fin = d / "video.mp4.part", d / "video.mp4"
    part.write_bytes(b"x" * 100)
    if final:
        fin.write_bytes(b"y" * 100)
    journal.put(item_id, {"item_id": item_id}, {}, str(part), str(fin))
    with journal._lock:
        journal._db.execute("UPDATE downloads SET updated=? WHERE item_id=?", (time.time() - age_s, item_id))
        journal._db.commit()
    return d


def test_orphaned_part_is_removed_but_busy_fresh_and_completed_items_are_kept(tmp_path):
    j = Journal(tmp_path / "state" / "journal.db")
    old = make(tmp_path / "data", j, 10, age_s=3600)               # старый, владельца нет — удалить
    busy = make(tmp_path / "data", j, 20, age_s=3600)              # старый, но блок ещё у агента — оставить (может продолжиться)
    fresh = make(tmp_path / "data", j, 30, age_s=5)                # свежий — оставить
    done = make(tmp_path / "data", j, 40, age_s=3600, final=True)  # материал завершён, осталась запись журнала
    dropped = reconcile.drop_stale_downloads(j, tmp_path / "data", 900, lambda i: i == 20, remove_item_dir)
    assert dropped == [10]
    assert not old.exists()
    assert (busy / "video.mp4.part").exists() and (fresh / "video.mp4.part").exists()
    assert (done / "video.mp4").exists()                           # готовый файл не затронут
    assert j.get(10) is None and j.get(40) is None                 # записи журнала убраны
    assert j.get(20) is not None and j.get(30) is not None
    assert reconcile.drop_stale_downloads(j, tmp_path / "data", 900, lambda i: i == 20, remove_item_dir) == []   # повтор безопасен
    j.close()


def test_nothing_to_clean_with_an_empty_journal(tmp_path):
    j = Journal(tmp_path / "state" / "journal.db")
    assert reconcile.drop_stale_downloads(j, tmp_path / "data", 900, lambda i: False, remove_item_dir) == []
    j.close()
