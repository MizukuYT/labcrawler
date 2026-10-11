#!/bin/sh
# Чистый SSH-сервер: ключ координатора и ключ хоста выдаёт стенд; агента на сервере нет.
set -eu
install -d -m 700 -o downloader -g downloader /home/downloader/.ssh
if [ -f /run/secrets/authorized_keys ]; then install -m 600 -o downloader -g downloader /run/secrets/authorized_keys /home/downloader/.ssh/authorized_keys; fi
rm -f /etc/ssh/ssh_host_*
if [ -f /run/secrets/ssh_host_ed25519_key ]; then install -m 600 /run/secrets/ssh_host_ed25519_key /etc/ssh/ssh_host_ed25519_key; ssh-keygen -y -f /etc/ssh/ssh_host_ed25519_key > /etc/ssh/ssh_host_ed25519_key.pub; else ssh-keygen -q -t ed25519 -N "" -f /etc/ssh/ssh_host_ed25519_key; fi
exec /usr/sbin/sshd -D -e -o HostKey=/etc/ssh/ssh_host_ed25519_key
