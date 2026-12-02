"""Консоль SSH в браузере: подписанное состояние сеанса, обёртка команды с сохранением каталога, разбор вывода."""
import shlex

import pytest

from lc_coordinator.web import sshconsole as c

SECRET = "unit-secret"


def test_state_roundtrip_and_tampering_is_rejected():
    st = c.new_state(uid=7, worker="w", sid="abc", ident="u@h", cwd="/data", system="Linux")
    token = c.pack(SECRET, st)
    assert c.unpack(SECRET, token) == st
    assert c.unpack("другой-секрет", token) is None
    body, _, sig = token.rpartition(".")
    assert c.unpack(SECRET, body[:-2] + "AA." + sig) is None
    for junk in (None, "", "no-dot", "a.b", "." + sig, token + "x", "x" * 300_000 + ".y"):
        assert c.unpack(SECRET, junk) is None


def test_check_state_binds_user_server_and_time():
    st = c.new_state(uid=7, worker="w", sid="s", ident="u@h", cwd="/", system="", now=1000.0)
    ok, why = c.check_state(dict(st), uid=7, worker="w", max_session_s=900, idle_s=300, now=1100.0)
    assert ok and why is None
    assert c.check_state(dict(st), uid=8, worker="w", max_session_s=900, idle_s=300, now=1100.0) == (None, "bad")
    assert c.check_state(dict(st), uid=7, worker="x", max_session_s=900, idle_s=300, now=1100.0) == (None, "bad")
    assert c.check_state(dict(st), uid=7, worker="w", max_session_s=900, idle_s=300, now=1400.0) == (None, "idle_timeout")
    assert c.check_state({**st, "t": 1850.0}, uid=7, worker="w", max_session_s=900, idle_s=300, now=2000.0) == (None, "max_session")
    assert c.check_state(None, uid=7, worker="w", max_session_s=900, idle_s=300) == (None, "bad")
    assert c.check_state({**st, "h": "oops"}, uid=7, worker="w", max_session_s=900, idle_s=300, now=1100.0) == (None, "bad")


def test_wrap_command_keeps_user_line_intact_and_quotes_the_directory():
    cmd = c.wrap_command("/data/my dir/it's", "ls -la | head")
    first, line, *_ = cmd.split("\n")
    assert shlex.split(first.split(" 2>/dev/null")[0]) == ["cd", "--", "/data/my dir/it's"]
    assert line == "ls -la | head" and c.MARK in cmd and cmd.endswith("\n")


def test_parse_output_extracts_cwd_and_exit_code():
    out = f"hello\nworld\n\n{c.MARK}/var/log\n3\n"
    assert c.parse_output(out) == ("hello\nworld\n", "/var/log", 3)
    assert c.parse_output("exit без метки") == ("exit без метки", None, None)
    assert c.parse_output(f"x\n{c.MARK}не-путь\nabc\n") == ("x", None, None)           # каталог только абсолютный
    assert c.parse_output(f"x\n{c.MARK}/ok\n")[1:] == ("/ok", None)


@pytest.mark.parametrize("value,expected", [("/data/videos", "/data/videos"), ("relative", "/"), ("", "/"), ("/a\nb", "/"),
                                            ("/" + "x" * 600, "/"), (None, "/")])
def test_clean_cwd(value, expected):
    assert c.clean_cwd(value) == expected


def test_probe_info_falls_back_to_defaults():
    assert c.probe_info("downloader@worker-1\n/home/downloader\nLinux 6.1\n", "u", "h") == ("downloader@worker-1", "/home/downloader", "Linux 6.1")
    assert c.probe_info("", "downloader", "10.0.0.5") == ("downloader@10.0.0.5", "/", "")
    assert c.probe_info("Last login: Mon Jan 1\n/x\n", "u", "h")[0] == "u@h"          # баннер вместо user@host


def test_history_is_trimmed_by_count_and_size():
    many = [{"cmd": f"c{i}", "out": "x"} for i in range(100)]
    assert [h["cmd"] for h in c.trim_history(many)] == [f"c{i}" for i in range(60, 100)]
    big = [{"cmd": "a", "out": "y" * 20000}, {"cmd": "b", "out": "y" * 20000}, {"cmd": "c", "out": "z"}]
    assert [h["cmd"] for h in c.trim_history(big)] == ["b", "c"]
    assert [h["cmd"] for h in c.trim_history([{"cmd": "only", "out": "y" * 99999}])] == ["only"]


def test_shell_error_prefix_from_the_wrapper_is_hidden():
    assert c.tidy_output("bash: line 2: foo: command not found") == "bash: foo: command not found"
    assert c.tidy_output("sh: 2: foo: not found\nok") == "sh: foo: not found\nok"
    assert c.tidy_output("my bash: line 2: text") == "my bash: line 2: text"                 # только начало строки


def test_connection_pool_reuses_closes_and_expires():
    closed = []

    class Conn:
        def __init__(self, name, dead=False):
            self.name, self.dead = name, dead

        def is_closed(self):
            return self.dead

        def close(self):
            closed.append(self.name)

    pool = c.ConnPool()
    a = Conn("a")
    pool.put("s1", a, now=100)
    assert pool.take("s1") is a and pool.take("s1") is None                      # взятое соединение возвращают через put
    pool.put("s1", a, now=100)
    pool.put("s1", Conn("b"), now=101)
    assert closed == ["a"]                                                        # замена закрывает старое
    pool.put("s2", Conn("dead", dead=True), now=100)
    assert pool.take("s2") is None                                                # оборванное не выдаётся
    pool.put("s3", Conn("idle"), now=0)
    pool.sweep(idle_s=300, now=350)
    assert "idle" in closed and len(pool) == 1                                    # простаивающее закрыто
    pool.drop("s1")
    assert "b" in closed and len(pool) == 0
