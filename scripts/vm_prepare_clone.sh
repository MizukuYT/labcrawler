#!/bin/sh
# Подготовка КЛОНА виртуальной машины рабочего сервера (запускать на клоне от root, один раз после первого включения):
#   scp scripts/vm_prepare_clone.sh downloader@<IP клона>:/tmp/
#   ssh -t downloader@<IP клона> "sudo sh /tmp/vm_prepare_clone.sh labcrawler-w2"
# Делает клон «чистым» сервером: новое имя, новый machine-id (иначе DHCP выдаст тот же адрес), новые ключи хоста SSH,
# удаляет агента оригинала и скачанные им файлы. Агента потом ставит координатор (кнопка «Установить» / scripts/vm_demo.py).
set -eu
NEW="${1:?укажите новое имя хоста, например labcrawler-w2}"
[ "$(id -u)" = 0 ] || { echo "запускайте через sudo"; exit 1; }
OLD="$(hostname)"
U=downloader
UID_="$(id -u "$U")"

# 1. агент оригинала: остановить и удалить вместе с токеном и журналом (у клона должна быть своя регистрация)
su - "$U" -c "XDG_RUNTIME_DIR=/run/user/$UID_ systemctl --user disable --now lc-agent" >/dev/null 2>&1 || true
pkill -u "$U" -f '[l]c_agent' >/dev/null 2>&1 || true
rm -rf "/home/$U/lc-agent" "/home/$U/.config/systemd/user/lc-agent.service" "/home/$U/.config/systemd/user/default.target.wants/lc-agent.service"
[ -d /data/videos ] && find /data/videos -mindepth 1 -delete

# 2. имя хоста
hostnamectl set-hostname "$NEW"
sed -i "s/\\b$OLD\\b/$NEW/g" /etc/hosts

# 3. machine-id (от него зависит идентификатор клиента DHCP: без этого клон получит адрес оригинала)
rm -f /etc/machine-id /var/lib/dbus/machine-id
systemd-machine-id-setup
ln -sf /etc/machine-id /var/lib/dbus/machine-id

# 4. новые ключи хоста SSH
rm -f /etc/ssh/ssh_host_*
dpkg-reconfigure -f noninteractive openssh-server

echo "готово: имя $NEW, новый machine-id и ключи SSH, агент удалён. Перезагрузка (адрес сменится)…"
sleep 2
reboot
