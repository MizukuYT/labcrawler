#!/bin/sh
# Точка входа контейнера агента: sshd (root, только для демо шлюза) + агент без прав root.
set -eu

install -d -m 700 -o downloader -g downloader /home/downloader/.ssh
if [ -f /run/secrets/authorized_keys ]; then
  install -m 600 -o downloader -g downloader /run/secrets/authorized_keys /home/downloader/.ssh/authorized_keys
fi
rm -f /etc/ssh/ssh_host_*
if [ -f /run/secrets/ssh_host_ed25519_key ]; then
  # ключ хоста выдаётся стендом (его отпечаток записан в known_hosts координатора)
  install -m 600 /run/secrets/ssh_host_ed25519_key /etc/ssh/ssh_host_ed25519_key
  ssh-keygen -y -f /etc/ssh/ssh_host_ed25519_key > /etc/ssh/ssh_host_ed25519_key.pub
else
  ssh-keygen -q -t ed25519 -N '' -f /etc/ssh/ssh_host_ed25519_key
fi
/usr/sbin/sshd -e -o HostKey=/etc/ssh/ssh_host_ed25519_key

# ждём токен регистрации (если агент ещё не зарегистрирован) и корневой сертификат TLS-прокси
i=0
while [ ! -s /home/downloader/state/state.json ] && [ ! -s "${LC_ENROLL_TOKEN_FILE:-/nonexistent}" ] && [ $i -lt 120 ]; do
  sleep 1; i=$((i+1))
done
if [ -n "${LC_CA_FILE:-}" ]; then
  i=0
  while [ ! -s "$LC_CA_FILE" ] && [ $i -lt 120 ]; do sleep 1; i=$((i+1)); done
fi

chown -R downloader:downloader /data/videos /home/downloader/state

# токен регистрации копируется в каталог агента с правами 0600 (читает только downloader)
TOKEN_ARG=""
if [ -n "${LC_ENROLL_TOKEN_FILE:-}" ] && [ -s "$LC_ENROLL_TOKEN_FILE" ]; then
  install -m 600 -o downloader -g downloader "$LC_ENROLL_TOKEN_FILE" /home/downloader/enroll.token
  TOKEN_ARG="--enroll-token-file /home/downloader/enroll.token"
fi
CA_ARG=""
if [ -n "${LC_CA_FILE:-}" ] && [ -s "$LC_CA_FILE" ]; then
  # сертификат лежит в томе Caddy с правами root: копия для непривилегированного агента
  install -m 644 -o downloader -g downloader "$LC_CA_FILE" /home/downloader/ca.crt
  CA_ARG="--ca-file /home/downloader/ca.crt"
fi

# shellcheck disable=SC2086
exec setpriv --reuid=downloader --regid=downloader --init-groups --no-new-privs \
  python -m lc_agent --coordinator "$LC_COORDINATOR_URL" --name "$LC_AGENT_NAME" \
  --state-dir /home/downloader/state --storage /data/videos $TOKEN_ARG $CA_ARG
