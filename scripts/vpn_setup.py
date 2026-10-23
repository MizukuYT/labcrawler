"""Подключение серверов к ноутбуку через частную сеть Tailscale: агенты и координатор видят друг друга из любых сетей.

Зачем: серверы (виртуальные машины) стоят дома за роутером, ноутбук на защите будет в другой сети (университет, хотспот телефона).
Прямого пути между ними нет. Tailscale даёт каждому узлу постоянный адрес 100.x.y.z, доступный отовсюду; координатор ходит к серверам
по SSH на этот адрес, а агенты ходят к координатору по имени coordinator-tls, которое на серверах указывает на адрес ноутбука в этой сети.

Выполняется ОДИН РАЗ, пока ноутбук и серверы в одной домашней сети (серверы включены):

    1. Установить Tailscale на ноутбук и войти в свою учётную запись (winget install Tailscale.Tailscale).
    2. В кабинете Tailscale (login.tailscale.com/admin/settings/keys) создать ключ: Generate auth key, Reusable.
    3. .venv\\Scripts\\python scripts\\vpn_setup.py --server worker-1=192.168.0.91 --server worker-2=192.168.0.32 --server worker-3=192.168.0.55
       Скрипт спросит ключ (ввод скрыт) и пароль sudo серверов (спрашивает сам ssh, пароль скрипту не передаётся).

Что делает: ставит Tailscale на каждый сервер и подключает его к вашей сети; прописывает на сервере `<адрес ноутбука в Tailscale> coordinator-tls mock`;
добавляет отпечатки SSH серверов в secrets/known_hosts; перезапускает координатор; заново регистрирует серверы по их адресам Tailscale и
переустанавливает агентов. После этого всё работает из любой сети, где у ноутбука и у серверов есть интернет.
"""
from __future__ import annotations

import argparse
import getpass
import json
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEY = ROOT / "secrets" / "worker-key"
KNOWN = ROOT / "secrets" / "known_hosts"
TS_IP = re.compile(r"^100\.\d{1,3}\.\d{1,3}\.\d{1,3}$")


def tailscale_cli() -> str | None:
    exe = shutil.which("tailscale")
    for p in (r"C:\Program Files\Tailscale\tailscale.exe", r"C:\Program Files (x86)\Tailscale\tailscale.exe"):
        exe = exe or (p if Path(p).exists() else None)
    return exe


def laptop_ip() -> str:
    exe = tailscale_cli()
    if not exe:
        sys.exit("Tailscale не установлен на ноутбуке: winget install Tailscale.Tailscale (потом войдите в приложении).")
    r = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True)
    ip = (r.stdout or "").strip().splitlines()[0] if r.returncode == 0 and (r.stdout or "").strip() else ""
    if not TS_IP.match(ip):
        sys.exit("Tailscale на ноутбуке не подключён: откройте приложение Tailscale и войдите в учётную запись, затем повторите.")
    return ip


def remote_join_command(name: str, authkey: str, laptop_ts_ip: str) -> str:
    """Одна команда для сервера (выполняется через ssh -t, sudo спросит пароль): установка, вход в сеть, имя coordinator-tls."""
    q = shlex.quote
    return (
        "echo 'Введите пароль sudo сервера (английская раскладка), один раз:'; sudo -v || exit 1; set -e; "   # пароль спрашивается один раз, отдельно
        # ставим из apt-репозитория pkgs.tailscale.com (сайт tailscale.com со скриптом install.sh у некоторых провайдеров не открывается)
        "if ! command -v tailscale >/dev/null; then "
        ". /etc/os-release; base=https://pkgs.tailscale.com/stable/$ID/$VERSION_CODENAME; "
        "curl -fsSL --max-time 60 $base.noarmor.gpg | sudo tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null; "
        "curl -fsSL --max-time 60 $base.tailscale-keyring.list | sudo tee /etc/apt/sources.list.d/tailscale.list >/dev/null; "
        "sudo DEBIAN_FRONTEND=noninteractive dpkg --configure -a; sudo DEBIAN_FRONTEND=noninteractive apt-get -f install -y -qq; "   # довести прерванную раньше установку
        "sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y tailscale; fi; "
        f"sudo tailscale up --authkey={q(authkey)} --hostname={q(name)} --accept-dns=false; "
        "sudo sed -i '/coordinator-tls/d' /etc/hosts; "
        f"echo {q(laptop_ts_ip + ' coordinator-tls mock')} | sudo tee -a /etc/hosts >/dev/null; "
        "tailscale ip -4 | head -1"
    )


def ssh(host: str, command: str, tty: bool = False, timeout: float = 600) -> subprocess.CompletedProcess:
    args = ["ssh", "-i", str(KEY), "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15"]
    args += (["-t"] if tty else ["-o", "BatchMode=yes"]) + [f"downloader@{host}", command]
    return subprocess.run(args, capture_output=not tty, text=True, timeout=timeout)


def server_ts_ip(lan_ip: str) -> str:
    r = ssh(lan_ip, "tailscale ip -4 | head -1")
    ip = (r.stdout or "").strip()
    return ip if TS_IP.match(ip) else ""


def add_known_host(ip: str) -> None:
    out = ""
    for _ in range(8):           # сразу после входа в сеть путь к серверу может появиться не сразу: повторяем до ~2 минут
        raw = subprocess.run(["ssh-keyscan", "-T", "10", "-t", "ed25519", ip], capture_output=True, text=True, timeout=40).stdout
        out = "\n".join(ln for ln in raw.splitlines() if ln.strip() and not ln.startswith("#")).strip()      # без строк-комментариев
        if out:
            break
        time.sleep(10)
    if not out:
        print(f"  не удалось получить отпечаток SSH {ip}")
        return
    have = KNOWN.read_text(encoding="utf-8") if KNOWN.exists() else ""
    if out.split()[0] + " " not in have:
        with KNOWN.open("a", encoding="utf-8", newline="\n") as f:      # дописываем в тот же файл: контейнер увидит изменение
            f.write(("" if have.endswith("\n") or not have else "\n") + out + "\n")


def register(name: str, ts_ip: str, threads: int, password: str) -> str:
    import httpx

    c = httpx.Client(base_url="https://localhost:8443", verify=False, timeout=300)    # локальный стенд с собственным сертификатом
    r = c.post("/api/auth/login", json={"username": "administrator", "password": password})
    r.raise_for_status()
    h = {"X-CSRF-Token": r.json()["csrf_token"]}
    d = c.post("/ui/servers/add", headers=h, json={"name": name, "host": ts_ip, "threads": threads}).json()
    return str(d.get("message"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", action="append", required=True, metavar="ИМЯ=АДРЕС_В_ДОМАШНЕЙ_СЕТИ", help="например worker-1=192.168.0.91")
    ap.add_argument("--threads", default="worker-1=4,worker-2=8,worker-3=16", help="потоки по серверам")
    ap.add_argument("--password", help="пароль администратора сайта (по умолчанию спросит)")
    ap.add_argument("--dry-run", action="store_true", help="показать команды, ничего не выполняя")
    a = ap.parse_args()
    servers = [tuple(s.split("=", 1)) for s in a.server]
    threads = {k: int(v) for k, v in (x.split("=") for x in a.threads.split(","))}
    lap = laptop_ip() if not a.dry_run else "100.64.0.1"
    print(f"Адрес ноутбука в Tailscale: {lap}")
    authkey = "tskey-DRY-RUN" if a.dry_run else getpass.getpass("Ключ Tailscale (tskey-auth-..., ввод скрыт): ").strip()
    if not a.dry_run and not authkey.startswith("tskey-"):
        sys.exit("Это не ключ Tailscale (должен начинаться с tskey-).")
    ts_ips: dict[str, str] = {}
    for name, lan in servers:
        cmd = remote_join_command(name, authkey, lap)
        if a.dry_run:
            print(f"[{name}] ssh downloader@{lan} {cmd.replace(authkey, '***')}")
            continue
        print(f"\n== {name} ({lan}): установка Tailscale; если спросит пароль, это пароль sudo сервера ==")
        r = ssh(lan, cmd, tty=True)
        ip = server_ts_ip(lan)
        if r.returncode != 0 or not ip:
            print(f"  {name}: не получилось (код {r.returncode}); проверьте, что сервер включён и ключ не просрочен")
            continue
        ts_ips[name] = ip
        print(f"  {name}: адрес в Tailscale {ip}")
    if a.dry_run or not ts_ips:
        return 0 if a.dry_run else 1
    print("\nОтпечатки SSH серверов...")
    for ip in ts_ips.values():
        add_known_host(ip)
    print("Перезапускаю координатор, чтобы он прочитал отпечатки...")
    subprocess.run(["docker", "compose", "-p", "labcrawler", "restart", "coordinator-1", "coordinator-2"], cwd=ROOT, timeout=300)
    time.sleep(25)
    pw = a.password or getpass.getpass("Пароль администратора сайта: ")
    for name, ip in ts_ips.items():
        print(f"\nРегистрация {name} по адресу {ip} и установка агента...")
        try:
            print("  " + register(name, ip, threads.get(name, 8), pw))
        except Exception as e:  # noqa: BLE001
            print(f"  ошибка: {type(e).__name__}: {e}")
    print("\nГотово. Проверка на сайте: «Серверы» — все «на связи». Теперь ноутбук можно переключать между сетями.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
