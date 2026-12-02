"""Вход по паролю на настоящем SSH-сервере (asyncssh): отпечаток, неверный пароль, подмена ключа, stdin, затем вход по ключу."""
import asyncio

import asyncssh
import pytest

from lc_coordinator.ssh import onboard as ob
from lc_coordinator.ssh.gateway import AsyncsshConnector, SshTarget

PASSWORD = "пароль-студента"


class Secrets:
    def __init__(self, pem: str):
        self.pem = pem

    def get(self, ref):
        return type("S", (), {"reveal": lambda s: self.pem})()


def make_server(host_key, authorized_pub):
    class Srv(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            return username == "student" and password == PASSWORD

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return key.export_public_key() == authorized_pub

        def connection_requested(self, dest_host, dest_port, orig_host, orig_port):
            return True

    async def handle(process):
        if process.command == "cat":
            data = await process.stdin.read()
            process.stdout.write(data)
        else:
            process.stdout.write("ok\n")
        process.exit(0)

    return Srv, handle


def test_password_login_fingerprint_trust_and_then_key_login(tmp_path):
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    Srv, handle = make_server(host_key, client_key.convert_to_public().export_public_key())

    async def main():
        srv = await asyncssh.listen("127.0.0.1", 0, server_factory=Srv, server_host_keys=[host_key], process_factory=handle)
        port = srv.sockets[0].getsockname()[1]
        try:
            # 1. вход по паролю; отпечаток ключа сервера доступен до того, как ему доверили
            conn = await ob._connect_password("127.0.0.1", port, "student", PASSWORD, None)
            key = conn.get_server_host_key()
            assert key.get_fingerprint().startswith("SHA256:")
            line = ob.known_line("127.0.0.1", port, key)
            assert line.startswith(f"[127.0.0.1]:{port} ssh-ed25519 ")
            r = await conn.run("cat", input="пароль sudo идёт сюда\n", check=False)               # stdin: так передаётся пароль sudo
            assert r.exit_status == 0 and r.stdout == "пароль sudo идёт сюда\n"
            conn.close()

            # 2. неверный пароль
            with pytest.raises(asyncssh.PermissionDenied):
                await ob._connect_password("127.0.0.1", port, "student", "не-тот", None)

            # 3. отпечаток уже известен и совпал — вход проходит; не совпал — отказ (возможна подмена)
            c2 = await ob._connect_password("127.0.0.1", port, "student", PASSWORD, line + "\n")
            c2.close()
            other = asyncssh.generate_private_key("ssh-ed25519").convert_to_public().export_public_key().decode().split()
            with pytest.raises(asyncssh.HostKeyNotVerifiable):
                await ob._connect_password("127.0.0.1", port, "student", PASSWORD, f"[127.0.0.1]:{port} {other[0]} {other[1]}\n")

            # 3б. первый вход по приватному ключу вместо пароля (и отказ чужому ключу)
            c4 = await ob._connect_password("127.0.0.1", port, "student", None, None, client_key)
            assert c4.get_server_host_key().get_fingerprint() == key.get_fingerprint()
            c4.close()
            with pytest.raises(asyncssh.PermissionDenied):
                await ob._connect_password("127.0.0.1", port, "student", None, None, asyncssh.generate_private_key("ssh-ed25519"))

            # 4. отпечаток записан в дополнительный known_hosts → координатор заходит по ключу
            connector = AsyncsshConnector(Secrets(client_key.export_private_key().decode()), None, known_hosts_extra=str(tmp_path / "kh"))
            target = SshTarget(host="127.0.0.1", port=port, user="student", key_ref="k")
            from lc_coordinator.ssh.gateway import GatewayError
            with pytest.raises(GatewayError):                                                        # пока отпечаток не доверен — отказ
                await connector.connect(target)
            assert connector.add_known_host(line)
            c3 = await connector.connect(target)
            assert (await c3.run("echo ok", check=False)).stdout == "ok\n"
            c3.close()

            # 5. вход через прокси-сервер (SSH-туннель asyncssh: случай «ноутбук в другой сети → домашний сервер → новая ВМ»)
            jump_key = asyncssh.generate_private_key("ssh-ed25519")
            JumpSrv, jump_handle = make_server(jump_key, client_key.convert_to_public().export_public_key())
            jump_srv = await asyncssh.listen("127.0.0.1", 0, server_factory=JumpSrv, server_host_keys=[jump_key], process_factory=jump_handle)
            jump_port = jump_srv.sockets[0].getsockname()[1]
            try:
                assert connector.add_known_host(ob.known_line("127.0.0.1", jump_port, jump_key.convert_to_public()))
                jconn = await connector.connect(SshTarget(host="127.0.0.1", port=jump_port, user="student", key_ref="k", name="jump"))
                try:
                    tun = await ob._connect_password("127.0.0.1", port, "student", PASSWORD, line + "\n", tunnel=jconn)
                    assert (await tun.run("echo ok", check=False)).stdout == "ok\n"
                    tun.close()
                finally:
                    jconn.close()
            finally:
                jump_srv.close()
                await jump_srv.wait_closed()
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(main())
