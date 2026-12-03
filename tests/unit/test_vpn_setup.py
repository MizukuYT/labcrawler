"""Скрипт подключения серверов к Tailscale: команды строятся безопасно (ключ и имена экранируются), адреса проверяются."""
import importlib.util
import shlex
from pathlib import Path

spec = importlib.util.spec_from_file_location("vpn_setup", Path(__file__).parent.parent.parent / "scripts" / "vpn_setup.py")
vpn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vpn)


def test_join_command_installs_joins_and_points_coordinator_name_to_the_laptop():
    cmd = vpn.remote_join_command("worker-1", "tskey-auth-abc", "100.64.0.9")
    assert "pkgs.tailscale.com/stable/$ID/$VERSION_CODENAME" in cmd and "install.sh" not in cmd and "tailscale up --authkey=tskey-auth-abc --hostname=worker-1 --accept-dns=false" in cmd
    assert "100.64.0.9 coordinator-tls" in cmd and "mock" not in cmd and "sed -i '/coordinator-tls/d' /etc/hosts" in cmd
    assert cmd.rstrip().endswith("tailscale ip -4 | head -1")
    assert "dpkg --configure -a" in cmd and cmd.index("dpkg --configure -a") < cmd.index("install -y tailscale")    # прерванный apt не мешает
    assert "sudo -v || exit 1" in cmd and cmd.index("sudo -v") < cmd.index("curl")       # пароль спрашивается один раз до загрузок


def test_hostile_values_are_quoted_not_executed():
    name, key = "w; rm -rf /", "k'; reboot; '"
    cmd = vpn.remote_join_command(name, key, "100.64.0.9")
    assert f"--authkey={shlex.quote(key)} --hostname={shlex.quote(name)} " in cmd      # значения целиком внутри кавычек оболочки


def test_only_tailscale_addresses_are_accepted():
    assert vpn.TS_IP.match("100.101.102.103") and not vpn.TS_IP.match("192.168.0.1") and not vpn.TS_IP.match("100.1.2.3; id")
