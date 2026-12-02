"""Дополнительный known_hosts: серверы, добавленные на сайте по паролю, доверяются вместе с основным (секретом только для чтения)."""
import asyncssh

from lc_coordinator.ssh.gateway import AsyncsshConnector


def host_line(host: str) -> str:
    pub = asyncssh.generate_private_key("ssh-ed25519").convert_to_public().export_public_key().decode().split()
    return f"{host} {pub[0]} {pub[1]}"


def test_extra_known_hosts_are_merged_with_the_read_only_file_and_added_once(tmp_path):
    base, extra = tmp_path / "known_hosts", tmp_path / "state" / "known_hosts"
    a, b = host_line("10.0.0.1"), host_line("10.0.0.2")
    base.write_text(a + "\n", encoding="utf-8")
    c = AsyncsshConnector(None, str(base), known_hosts_extra=str(extra))
    assert c.add_known_host(b) and c.add_known_host(b)                                    # повтор не дублирует запись
    assert extra.read_text(encoding="utf-8") == b + "\n" and base.read_text(encoding="utf-8") == a + "\n"   # основной файл не тронут
    assert a in c.known_text() and b in c.known_text()
    assert c._known_arg() is not None                                                     # для asyncssh собираются оба файла


def test_bad_lines_and_missing_extra_file_are_refused(tmp_path):
    base = tmp_path / "known_hosts"
    base.write_text(host_line("10.0.0.1") + "\n", encoding="utf-8")
    c = AsyncsshConnector(None, str(base), known_hosts_extra=str(tmp_path / "x" / "kh"))
    assert not c.add_known_host("a\nb") and not c.add_known_host("   ")
    plain = AsyncsshConnector(None, str(base))
    assert plain.add_known_host(host_line("10.0.0.3")) is False                          # без LC_SSH_KNOWN_HOSTS_EXTRA писать некуда
    assert plain._known_arg() == str(base)                                               # прежнее поведение: путь к файлу


def test_extra_file_alone_is_enough_and_missing_files_are_tolerated(tmp_path):
    extra = tmp_path / "kh"
    c = AsyncsshConnector(None, None, known_hosts_extra=str(extra))
    assert c.known_text() == "" and c.add_known_host(host_line("h1")) and "h1" in c.known_text()
