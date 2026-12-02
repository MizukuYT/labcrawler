"""Библиотека скачанных файлов: список, потоковый просмотр с перемоткой (Range), удаление, безопасность путей; темы оформления."""
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import asyncssh
import pytest
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.config import JobConfig
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services import library as lib
from lc_coordinator.ssh.gateway import GatewayError
from tests.integration.conftest import ENV_YAML
from tests.integration.test_web import csrf_of, login_form

VIDEO = bytes(range(256)) * 40          # 10 240 байт: любой срез легко проверить
AUDIO = b"A" * 777
DIR = "/data/videos/200/200673499"


class FakeFile:
    def __init__(self, data):
        self.data = data

    async def read(self, n, offset):
        return self.data[offset:offset + n]

    async def close(self):
        pass


class FakeSftp:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def stat(self, path):
        if path not in self.conn.files:
            raise asyncssh.SFTPNoSuchFile("нет файла")
        return SimpleNamespace(size=len(self.conn.files[path]))

    async def open(self, path, mode):
        self.conn.opened.append(path)
        if path not in self.conn.files:
            raise asyncssh.SFTPNoSuchFile("нет файла")
        return FakeFile(self.conn.files[path])


class FakeConn:
    def __init__(self, files):
        self.files, self.cmds, self.opened, self.closed = files, [], [], 0

    def start_sftp_client(self):
        return FakeSftp(self)

    async def run(self, cmd, check=False):
        self.cmds.append(cmd)
        if cmd.startswith("rm -rf -- "):
            folder = cmd.split("rm -rf -- ", 1)[1].strip("'")
            for p in [p for p in self.files if p.startswith(folder + "/")]:
                del self.files[p]
            return SimpleNamespace(exit_status=0, stdout="", stderr="")
        return SimpleNamespace(exit_status=1, stdout="", stderr="?")

    def close(self):
        self.closed += 1


class FakeConnector:
    def __init__(self, files, down=False):
        self.conn, self.down = FakeConn(files), down

    async def connect(self, target):
        if self.down:
            raise GatewayError("не удалось подключиться: TimeoutError")
        return self.conn


def seed(engine, path=f"{DIR}/video.mp4", ext_id=200673499, title="Лекция 1 <b>", audio=True):
    """Задание с одним скачанным материалом на сервере w1; возвращает (file_id, файлы «сервера»)."""
    files = {path: VIDEO}
    if audio:
        files[f"{DIR}/audio.mp4"] = AUDIO
        files[f"{DIR}/metadata.json"] = b"{}"
    with Session(engine) as s:
        job, _ = jobsvc.create_job(s, JobConfig.load_yaml(ENV_YAML), user=None)
        w1 = s.query(m.Worker).filter_by(name="w1").one()
        it = m.Item(job_id=job.id, external_id=ext_id, status="completed", worker_id=w1.id)
        s.add(it)
        s.flush()
        s.add(m.MediaMetadata(item_id=it.id, title=title, size=len(VIDEO)))
        dl = m.Download(item_id=it.id, worker_id=w1.id, status="completed", bytes_total=len(VIDEO), bytes_done=len(VIDEO))
        s.add(dl)
        s.flush()
        f = m.FileRec(download_id=dl.id, storage_path=path, size=len(VIDEO), server_name="w1",
                      downloaded_at=datetime.now(timezone.utc))
        s.add(f)
        s.commit()
        return f.id, files


@pytest.fixture()
def conn_app(lc_app):
    def use(files, down=False):
        lc_app.state.ssh_connector = FakeConnector(files, down)
        return lc_app.state.ssh_connector
    return use


def test_library_lists_downloaded_files_with_role_based_actions(lc_app, engine, conn_app):
    fid, files = seed(engine)
    conn_app(files)
    cv, _ = login_form(lc_app, "viewer")
    ca, _ = login_form(lc_app, "administrator")
    page = cv.get("/library").text
    assert "Лекция 1 &lt;b&gt;" in page and "<b>" not in page.split("Лекция 1")[1][:20]        # название экранировано
    assert "200673499" in page and f'/library/watch/{fid}"' in page and "Скачать" in page and "w1" in page
    assert "/ui/library/" not in page and "Удалить" not in page                                  # наблюдатель удалять не может
    assert re.search(r'<a class="btn danger" href="/confirm\?p=[^"]+"[^>]*>🗑 Удалить</a>', ca.get("/library").text)   # удаление — через страницу подтверждения
    assert "Файлов: <strong>1</strong>" in page
    for q, found in (("200673499", True), ("лекция", True), ("Лекция", True), ("999", False), ("w9", False)):
        assert (f'/library/watch/{fid}"' in cv.get("/library", params={"q": q}).text) is found, q
    assert f'/library/watch/{fid}"' not in cv.get("/library", params={"worker": "w2"}).text


def test_info_reports_size_and_separate_audio(lc_app, engine, conn_app):
    fid, files = seed(engine)
    conn_app(files)
    cv, _ = login_form(lc_app, "viewer")
    d = cv.get(f"/library/file/{fid}/info").json()
    assert d["ok"] and d["size"] == len(VIDEO) and d["audio"] is True and d["playable"] and d["mime"] == "video/mp4"
    files.pop(f"{DIR}/audio.mp4")
    assert cv.get(f"/library/file/{fid}/info").json()["audio"] is False


def test_media_streams_with_range_support(lc_app, engine, conn_app):
    fid, files = seed(engine)
    cn = conn_app(files)
    cv, _ = login_form(lc_app, "viewer")
    url = f"/library/file/{fid}/media"
    r = cv.get(url)
    assert r.status_code == 200 and r.content == VIDEO and r.headers["accept-ranges"] == "bytes"
    assert r.headers["content-type"] == "video/mp4" and r.headers["content-length"] == str(len(VIDEO))
    r = cv.get(url, headers={"Range": "bytes=100-299"})
    assert r.status_code == 206 and r.content == VIDEO[100:300]
    assert r.headers["content-range"] == f"bytes 100-299/{len(VIDEO)}"
    r = cv.get(url, headers={"Range": f"bytes={len(VIDEO) - 10}-"})
    assert r.status_code == 206 and r.content == VIDEO[-10:]
    r = cv.get(url, headers={"Range": "bytes=-5"})
    assert r.status_code == 206 and r.content == VIDEO[-5:]
    assert cv.get(url, headers={"Range": f"bytes={len(VIDEO) + 5}-"}).status_code == 416
    assert cv.get(url, headers={"Range": "bytes=abc"}).status_code == 416
    assert cv.get(url, params={"track": "audio"}).content == AUDIO                                # отдельная звуковая дорожка
    assert cv.get(url, params={"track": "../etc"}).status_code == 422
    dl = cv.get(url, params={"dl": 1})
    assert "attachment" in dl.headers["content-disposition"] and "200673499" in dl.headers["content-disposition"]
    assert cn.conn.closed >= 8                                                                    # соединения с сервером закрываются
    assert not cv.get(url).headers.get("content-disposition")


def test_media_requires_login(lc_app, engine, conn_app):
    fid, files = seed(engine)
    conn_app(files)
    from fastapi.testclient import TestClient

    anon = TestClient(lc_app, base_url="https://testserver", follow_redirects=False)
    assert anon.get(f"/library/file/{fid}/media").status_code == 303
    assert anon.get(f"/library/file/{fid}/info").status_code == 303


def test_unreachable_server_and_missing_file_give_readable_errors(lc_app, engine, conn_app):
    fid, files = seed(engine)
    cv, _ = login_form(lc_app, "viewer")
    conn_app(files, down=True)
    r = cv.get(f"/library/file/{fid}/info")
    assert r.status_code == 502 and "w1" in r.json()["message"] and "недоступен" in r.json()["message"]
    assert cv.get(f"/library/file/{fid}/media").status_code == 502
    conn_app({})                                                                                   # сервер доступен, файла нет
    r = cv.get(f"/library/file/{fid}/info")
    assert r.status_code == 502 and "файла нет" in r.json()["message"]
    assert cv.get("/library/file/999999/info").status_code == 404


@pytest.mark.parametrize("bad", ["/etc/passwd", "/data/videos/200/200673499/../../../etc/passwd", "/data/videos/other/video.mp4",
                                 "/data/videos/200/200673499/sub/video.mp4", "/data/videos/200/999/video.mp4"])
def test_path_from_database_is_never_trusted(lc_app, engine, conn_app, bad):
    fid, files = seed(engine, path=bad)
    cn = conn_app({bad: b"SECRET", "/etc/passwd": b"root:x"})
    cv, _ = login_form(lc_app, "viewer")
    ca, _ = login_form(lc_app, "administrator")
    assert cv.get(f"/library/file/{fid}/media").status_code == 502
    assert cv.get(f"/library/file/{fid}/info").status_code == 502
    r = ca.post(f"/ui/library/{fid}/delete", headers={"X-CSRF-Token": csrf_of(ca)})
    assert r.status_code == 502 and "вне каталога" in r.json()["message"]
    assert cn.conn.opened == [] and cn.conn.cmds == []                                            # на сервер даже не заходили


def test_delete_removes_files_hides_entry_and_is_audited(lc_app, engine, conn_app):
    fid, files = seed(engine)
    cn = conn_app(files)
    cv, _ = login_form(lc_app, "viewer")
    co, _ = login_form(lc_app, "operator")
    ca, _ = login_form(lc_app, "administrator")
    for c in (cv, co):
        assert c.post(f"/ui/library/{fid}/delete", headers={"X-CSRF-Token": csrf_of(c)}).status_code == 403
    assert ca.post(f"/ui/library/{fid}/delete").status_code == 403                                # без CSRF-токена
    assert len(files) == 3
    r = ca.post(f"/ui/library/{fid}/delete", headers={"X-CSRF-Token": csrf_of(ca)})
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert cn.conn.cmds == [f"rm -rf -- {DIR}"] or cn.conn.cmds == [f"rm -rf -- '{DIR}'"]
    assert files == {}                                                                            # видео, звук и metadata.json стёрты
    assert f'/library/watch/{fid}"' not in ca.get("/library").text and "Файлов: <strong>0</strong>" in ca.get("/library").text
    assert ca.post(f"/ui/library/{fid}/delete", headers={"X-CSRF-Token": csrf_of(ca)}).status_code == 404   # повторно — понятная ошибка
    assert cv.get(f"/library/file/{fid}/media").status_code == 404
    with Session(engine) as s:
        assert s.query(m.AuditLog).filter_by(action="library.delete").count() == 1
        assert s.query(m.Item).filter_by(external_id=200673499).one().status == "completed"        # материал по-прежнему «загружен»
        assert s.query(m.FileRec).one().deleted_at is not None
    items = ca.get("/items", params={"job": 1}).text
    assert "/data/videos/200/200673499/video.mp4" not in items                                    # путь удалённого файла не показывается


def test_delete_keeps_entry_when_server_is_unreachable(lc_app, engine, conn_app):
    fid, files = seed(engine)
    conn_app(files, down=True)
    ca, _ = login_form(lc_app, "administrator")
    r = ca.post(f"/ui/library/{fid}/delete", headers={"X-CSRF-Token": csrf_of(ca)})
    assert r.status_code == 502 and "недоступен" in r.json()["message"]
    assert f'/library/watch/{fid}"' in ca.get("/library").text and len(files) == 3                  # ничего не потеряно


def test_non_browser_format_is_offered_for_download_only(lc_app, engine, conn_app):
    fid, files = seed(engine, path=f"{DIR}/video.ts", audio=False)
    conn_app(files)
    cv, _ = login_form(lc_app, "viewer")
    page = cv.get("/library").text
    assert f'/library/watch/{fid}"' not in page and ".ts" in page and "Скачать" in page
    assert cv.get(f"/library/file/{fid}/info").json()["playable"] is False


@pytest.mark.parametrize("header,size,expected", [
    (None, 100, None), ("bytes=0-9", 100, (0, 9)), ("bytes=90-", 100, (90, 99)), ("bytes=-10", 100, (90, 99)),
    ("bytes=50-1000", 100, (50, 99)), ("bytes=-1000", 100, (0, 99))])
def test_parse_range_valid(header, size, expected):
    assert lib.parse_range(header, size) == expected


@pytest.mark.parametrize("header", ["bytes=100-", "bytes=5-2", "bytes=-0", "bytes=-", "items=1-2", "bytes=1-2,5-6", "garbage"])
def test_parse_range_invalid(header):
    with pytest.raises(ValueError):
        lib.parse_range(header, 100)


# ------------------------------------------------------------------ темы оформления

def test_theme_is_chosen_on_the_server_and_remembered_in_a_cookie(lc_app):
    """Три темы без JavaScript: кнопки — формы, выбор хранит cookie, тема подставляется в <html> на сервере."""
    from fastapi.testclient import TestClient

    cv, _ = login_form(lc_app, "viewer")
    for path in ("/", "/library", "/workers"):
        html = cv.get(path).text
        for t in ("light", "dark", "sakura"):
            assert f'name="theme" value="{t}"' in html, (path, t)
        assert "<script" not in html and 'data-theme="' not in html.split("<body")[0]                # тема ещё не выбрана
    assert '<a href="/library"' in cv.get("/").text                                                # вкладка в меню
    css = cv.get("/static/app.css").text
    for sel in (':root[data-theme="dark"]', ':root[data-theme="sakura"]', "prefers-color-scheme: dark", "prefers-reduced-motion"):
        assert sel in css, sel
    r = cv.post("/theme", data={"theme": "sakura"}, headers={"Referer": "https://testserver/library?q=1&flash=x"})
    assert r.status_code == 303 and r.headers["location"] == "/library?q=1" and "lc-theme=sakura" in r.headers["set-cookie"]
    page = cv.get("/library").text
    assert '<html lang="ru" data-theme="sakura">' in page and 'aria-pressed="true" title="Тема «Сакура»"' in page.replace("\n", " ")
    cv.post("/theme", data={"theme": "dark"})
    assert 'data-theme="dark"' in cv.get("/").text
    cv.post("/theme", data={"theme": "evil\"><script>"})                                           # неизвестное значение не принимается
    assert 'data-theme="dark"' in cv.get("/").text and "evil" not in cv.get("/").text
    cv.post("/theme", data={"theme": "auto"})
    assert 'data-theme="' not in cv.get("/").text.split("<body")[0]
    anon = TestClient(lc_app, base_url="https://testserver", follow_redirects=False)
    assert 'name="theme" value="sakura"' in anon.get("/login").text                                 # переключатель есть и на странице входа
    assert anon.post("/theme", data={"theme": "sakura"}).status_code == 303                         # и работает до входа


def test_watch_page_plays_with_plain_video_tag_and_separate_audio(lc_app, engine, conn_app):
    fid, files = seed(engine)
    conn_app(files)
    cv, _ = login_form(lc_app, "viewer")
    r = cv.get(f"/library/watch/{fid}")
    assert r.status_code == 200 and f'<video class="player-video" controls' in r.text and f"/library/file/{fid}/media" in r.text
    assert f"/library/file/{fid}/media?track=audio" in r.text and "<script" not in r.text            # звук отдельным файлом — рядом <audio>
    files.pop(f"{DIR}/audio.mp4")
    assert "track=audio" not in cv.get(f"/library/watch/{fid}").text
    conn_app({})
    r = cv.get(f"/library/watch/{fid}")
    assert r.status_code == 502 and "файла нет" in r.text and "<video" not in r.text
    assert cv.get("/library/watch/999999").status_code == 404


def test_total_size_is_the_sum_of_files_not_multiplied(lc_app, engine, conn_app):
    """Регрессия: «Общий размер» считался как сумма × число файлов, пока в библиотеке был один файл, это не было заметно."""
    fid, files = seed(engine)
    conn_app(files)
    with Session(engine) as s:
        job_id = s.query(m.Job).one().id
        w1 = s.query(m.Worker).filter_by(name="w1").one()
        for ext_id in (200673500, 200673501):
            it = m.Item(job_id=job_id, external_id=ext_id, status="completed", worker_id=w1.id)
            s.add(it)
            s.flush()
            dl = m.Download(item_id=it.id, worker_id=w1.id, status="completed")
            s.add(dl)
            s.flush()
            s.add(m.FileRec(download_id=dl.id, storage_path=f"/data/videos/200/{ext_id}/video.mp4", size=1000, server_name="w1"))
        s.commit()
    rows, total, size = lib.list_library(Session(engine))
    assert total == 3 and size == len(VIDEO) + 2000
    cv, _ = login_form(lc_app, "viewer")
    assert "Файлов: <strong>3</strong>" in cv.get("/library").text


# ------------------------------------------------------------------ витрина как на YouTube: превью, полки-карусели, подсказки

JPEG = b"\xff\xd8\xff\xe0" + b"J" * 300 + b"\xff\xd9"


class FfmpegConn(FakeConn):
    """Сервер, где есть ffmpeg: команда построения кадра создаёт thumb.jpg рядом с видео."""

    async def run(self, cmd, check=False):
        if "ffmpeg" in cmd:
            self.cmds.append(cmd)
            self.files[f"{DIR}/thumb.jpg"] = JPEG
            return SimpleNamespace(exit_status=0, stdout="", stderr="")
        return await super().run(cmd, check)


def add_video(engine, ext_id, title, size=1000, duration=None, server="w1", downloaded=None):
    """Ещё один скачанный материал в библиотеке (файлов на «сервере» нет — нужны только записи БД)."""
    with Session(engine) as s:
        job_id = s.query(m.Job).one().id
        w = s.query(m.Worker).filter_by(name=server).one()
        it = m.Item(job_id=job_id, external_id=ext_id, status="completed", worker_id=w.id)
        s.add(it)
        s.flush()
        s.add(m.MediaMetadata(item_id=it.id, title=title, size=size, extra={"duration_s": duration} if duration else None))
        dl = m.Download(item_id=it.id, worker_id=w.id, status="completed")
        s.add(dl)
        s.flush()
        f = m.FileRec(download_id=dl.id, storage_path=f"/data/videos/{str(ext_id)[:3]}/{ext_id}/video.mp4", size=size,
                      server_name=server, downloaded_at=downloaded or datetime.now(timezone.utc))
        s.add(f)
        s.commit()
        return f.id


def test_thumbnail_is_made_once_by_ffmpeg_and_cached_on_the_server(lc_app, engine, conn_app):
    fid, files = seed(engine)
    cn = conn_app(files)
    cn.conn = FfmpegConn(files)
    cv, _ = login_form(lc_app, "viewer")
    r = cv.get(f"/library/file/{fid}/thumb")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content == JPEG
    assert "max-age" in r.headers["cache-control"] and r.headers["x-content-type-options"] == "nosniff"
    ff = [c for c in cn.conn.cmds if "ffmpeg" in c]
    assert len(ff) == 1 and f"{DIR}/video.mp4" in ff[0] and f"{DIR}/thumb.jpg.part" in ff[0] and "timeout 25" in ff[0]
    assert f"{DIR}/thumb.jpg" in files                                                          # кадр лежит на сервере рядом с видео
    assert cv.get(f"/library/file/{fid}/thumb").content == JPEG
    assert len([c for c in cn.conn.cmds if "ffmpeg" in c]) == 1                                  # второй раз ffmpeg не запускается


def test_thumbnail_falls_back_to_a_placeholder_and_does_not_hammer_the_server(lc_app, engine, conn_app):
    fid, files = seed(engine)
    cn = conn_app(files)                                                                         # ffmpeg нет: команда завершается кодом 1
    cv, _ = login_form(lc_app, "viewer")
    r = cv.get(f"/library/file/{fid}/thumb")
    assert r.status_code == 200 and r.headers["content-type"] == "image/svg+xml" and b"<svg" in r.content and b"200673499" in r.content
    assert r.headers["content-security-policy"] == "default-src 'none'"
    closed = cn.conn.closed
    assert cv.get(f"/library/file/{fid}/thumb").content == r.content and cn.conn.closed == closed   # повтор в течение 10 мин — без обращения к серверу
    conn_app(files, down=True)                                                                   # сервер выключен: тоже картинка, а не ошибка
    fid2 = add_video(engine, 200673500, "Лекция 2")
    assert cv.get(f"/library/file/{fid2}/thumb").headers["content-type"] == "image/svg+xml"


def test_thumbnail_checks_login_and_never_trusts_the_stored_path(lc_app, engine, conn_app):
    from fastapi.testclient import TestClient

    fid, files = seed(engine, path="/data/videos/200/200673499/../../../etc/passwd")
    cn = conn_app({"/etc/passwd": b"root:x"})
    cv, _ = login_form(lc_app, "viewer")
    r = cv.get(f"/library/file/{fid}/thumb")
    assert r.headers["content-type"] == "image/svg+xml" and cn.conn.opened == [] and cn.conn.cmds == []
    assert cv.get("/library/file/999999/thumb").status_code == 404
    anon = TestClient(lc_app, base_url="https://testserver", follow_redirects=False)
    assert anon.get(f"/library/file/{fid}/thumb").status_code == 303


def test_library_is_a_video_grid_with_previews_shelves_dropdowns_and_generated_suggestions(lc_app, engine, conn_app):
    fid, files = seed(engine)
    conn_app(files)
    f2 = add_video(engine, 200673500, "Физика: волны", size=5000, duration=247)
    f3 = add_video(engine, 200673501, "Алгебра", size=300, duration=3725, server="w2")
    cv, _ = login_form(lc_app, "viewer")
    page = cv.get("/library").text
    for f in (fid, f2, f3):
        assert f'src="/library/file/{f}/thumb"' in page and f'href="/library/watch/{f}"' in page      # превью и ссылка на просмотр
    assert 'class="vcard"' in page and 'class="vgrid"' in page and 'class="carousel"' in page
    assert "Недавно скачанные" in page and "Сервер w1" in page and "Сервер w2" in page                  # полки-карусели
    assert ">4:07<" in page and ">1:02:05<" in page                                                   # длительность на превью
    assert "<script" not in page and 'src="/library/file/%d/thumb"' % fid in page
    # подсказки поиска формируются из библиотеки: названия и ID
    assert 'list="lib-suggest"' in page and '<datalist id="lib-suggest">' in page
    assert '<option value="Физика: волны">' in page and '<option value="200673501">' in page and '<option value="Алгебра">' in page
    assert "&lt;b&gt;" in page and "<b>" not in page.split('<datalist id="lib-suggest">')[1].split("</datalist>")[0]   # название в подсказке экранировано
    # выпадающие списки: сервер, задание, порядок
    for sid, name in (("lw", "worker"), ("lj", "job"), ("ls", "sort")):
        assert f'<select id="{sid}" name="{name}"' in page, name
    # с поиском/фильтром полок нет — только результаты
    found = cv.get("/library", params={"q": "физика"}).text
    assert f'href="/library/watch/{f2}"' in found and "Недавно скачанные" not in found and 'class="carousel"' not in found
    assert f'href="/library/watch/{f3}"' not in cv.get("/library", params={"worker": "w1"}).text


def test_library_sorting_and_did_you_mean(lc_app, engine, conn_app):
    fid, files = seed(engine)
    conn_app(files)
    add_video(engine, 200673500, "Физика: волны", size=5000)
    add_video(engine, 200673501, "Алгебра", size=300)
    cv, _ = login_form(lc_app, "viewer")

    def order(sort):
        html = cv.get("/library", params={"sort": sort}).text.split('<h2 class="grid-title">')[1]
        return [int(x) for x in re.findall(r'<article class="vcard" id="all-\d+" data-file="(\d+)"', html)]

    by_size = order("size")
    assert by_size == sorted(by_size, key=lambda f: {fid: len(VIDEO), fid + 1: 5000, fid + 2: 300}[f], reverse=True)
    assert order("id") == [fid, fid + 1, fid + 2] and order("title")[0] == fid + 2                    # «Алгебра» первой
    assert cv.get("/library", params={"sort": "bogus"}).status_code == 200                              # неизвестный порядок игнорируется
    miss = cv.get("/library", params={"q": "Физка волны"}).text
    assert "Ничего не найдено" in miss and "Возможно, вы искали" in miss and "q=%D0%A4%D0%B8%D0%B7%D0%B8%D0%BA%D0%B0" in miss
    assert "Возможно, вы искали" not in cv.get("/library", params={"q": "ZZZZZZ"}).text
    assert lib.did_you_mean("Лекйия", ["Лекция 1", "Физика"]) == ["Лекция 1"] and lib.did_you_mean("", ["a"]) == []
    assert lib.placeholder_svg(5) == lib.placeholder_svg(5) != lib.placeholder_svg(6)


def test_suggestions_skip_deleted_files_and_are_limited(lc_app, engine, conn_app):
    fid, files = seed(engine)
    conn_app(files)
    for i in range(5):
        add_video(engine, 300000 + i, f"Видео {i}")
    with Session(engine) as s:
        got = lib.suggestions(s, limit=4)
        assert len(got) == 4 and len(set(got)) == 4
        all_ = lib.suggestions(s)
        assert "Лекция 1 <b>" in all_ and "200673499" in all_ and "Видео 4" in all_
        s.get(m.FileRec, fid).deleted_at = datetime.now(timezone.utc)
        s.commit()
        assert "Лекция 1 <b>" not in lib.suggestions(s)
