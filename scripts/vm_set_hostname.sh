#!/bin/sh
# Задать имя хоста виртуальной машины (запускать на ВМ от root):
#   scp -i secrets\worker-key scripts\vm_set_hostname.sh downloader@<IP>:/tmp/
#   ssh -t -i secrets\worker-key downloader@<IP> "sudo sh /tmp/vm_set_hostname.sh worker-1"
# Имя в приглашении ВМ, в VirtualBox и в интерфейсе координатора совпадает. Перезагрузка не нужна (приглашение обновится после
# нового входа).
set -eu
NEW="${1:?укажите новое имя хоста, например worker-1}"
[ "$(id -u)" = 0 ] || { echo "запускайте через sudo"; exit 1; }
OLD="$(hostname)"
hostnamectl set-hostname "$NEW"
sed -i "s/\\b$OLD\\b/$NEW/g" /etc/hosts
echo "имя хоста: $OLD -> $NEW"
