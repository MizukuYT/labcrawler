#!/usr/bin/env bash
# Автоматическая установка и запуск координатора LabCrawler одной командой на Ubuntu Linux.
# Использование:
#   curl -fsSL https://raw.githubusercontent.com/MizukuYT/labcrawler/main/install.sh | bash
set -euo pipefail

LC_REPO_URL="${LC_REPO_URL:-https://github.com/MizukuYT/labcrawler.git}"
LC_BRANCH="${LC_BRANCH:-main}"

log()  { printf '\033[1;34m[LabCrawler]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[LabCrawler]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[LabCrawler]\033[0m %s\n' "$*" >&2; exit 1; }

if [ "$(uname -s)" != "Linux" ]; then
  die "Скрипт предназначен для Linux (Ubuntu 24.04+). На Windows запускайте: docker compose up -d --build"
fi

if [ "$(id -u)" -eq 0 ]; then
  SUDO=""
elif command -v sudo >/dev/null 2>&1; then
  SUDO="sudo"
  if ! sudo -n true 2>/dev/null; then
    if [ -r /dev/tty ]; then
      log "Для установки Docker и запуска контейнеров требуются права sudo."
      sudo -v </dev/tty || die "Не удалось получить права sudo."
    else
      die "Запустите установщик с sudo: curl -fsSL https://raw.githubusercontent.com/MizukuYT/labcrawler/main/install.sh | sudo bash"
    fi
  fi
else
  die "Запустите скрипт от root или установите sudo."
fi

APT_UPDATED=0
apt_install() {
  if ! command -v apt-get >/dev/null 2>&1; then
    die "Не найден apt-get. Установите git, curl, Docker и Docker Compose вручную."
  fi
  if [ "$APT_UPDATED" -eq 0 ]; then
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 update -qq
    APT_UPDATED=1
  fi
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y -qq "$@"
}

need_pkgs=()
command -v git  >/dev/null 2>&1 || need_pkgs+=(git)
command -v curl >/dev/null 2>&1 || need_pkgs+=(curl)
[ -e /etc/ssl/certs/ca-certificates.crt ] || need_pkgs+=(ca-certificates)
if [ "${#need_pkgs[@]}" -gt 0 ]; then
  log "Устанавливаю базовые пакеты: ${need_pkgs[*]}..."
  apt_install "${need_pkgs[@]}"
fi

install_docker() {
  log "Устанавливаю Docker Engine и плагин docker compose..."
  local id="" codename="" arch
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    id="${ID:-ubuntu}"
    codename="${VERSION_CODENAME:-${UBUNTU_CODENAME:-}}"
  fi
  arch="$(dpkg --print-architecture 2>/dev/null || echo amd64)"

  if { [ "$id" = "ubuntu" ] || [ "$id" = "debian" ]; } && [ -n "$codename" ]; then
    if apt_install ca-certificates curl gnupg \
      && $SUDO install -m 0755 -d /etc/apt/keyrings \
      && $SUDO curl -fsSL "https://download.docker.com/linux/${id}/gpg" -o /etc/apt/keyrings/docker.asc \
      && $SUDO chmod a+r /etc/apt/keyrings/docker.asc; then
      echo "deb [arch=${arch} signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/${id} ${codename} stable" \
        | $SUDO tee /etc/apt/sources.list.d/docker.list >/dev/null
      $SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 update -qq || true
      if $SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y -qq \
        docker-ce docker-ce-cli containerd.io docker-compose-plugin; then
        return 0
      fi
    fi
    warn "Официальный репозиторий Docker недоступен, пробую стандартные пакеты Ubuntu/Debian..."
  fi

  $SUDO rm -f /etc/apt/sources.list.d/docker.list
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 update -qq
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y -qq docker.io \
    && ( $SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y -qq docker-compose-v2 \
      || $SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y -qq docker-compose-plugin )
}

if ! command -v docker >/dev/null 2>&1 || ! (docker compose version >/dev/null 2>&1 || $SUDO docker compose version >/dev/null 2>&1); then
  install_docker
fi

if command -v systemctl >/dev/null 2>&1; then
  $SUDO systemctl enable --now docker >/dev/null 2>&1 || true
else
  $SUDO service docker start >/dev/null 2>&1 || true
fi

for _ in $(seq 1 15); do
  if $SUDO docker info >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
$SUDO docker info >/dev/null 2>&1 || die "Демон Docker не запустился."

TARGET_USER="${SUDO_USER:-$USER}"
if [ "$TARGET_USER" != "root" ] && getent group docker >/dev/null 2>&1; then
  $SUDO usermod -aG docker "$TARGET_USER" >/dev/null 2>&1 || true
fi

if docker info >/dev/null 2>&1; then
  DOCKER_CMD=(docker)
else
  DOCKER_CMD=($SUDO docker)
fi

if [ -f "./docker-compose.yml" ] && [ -f "./deploy/Dockerfile" ] && grep -q "labcrawler" "./docker-compose.yml" 2>/dev/null; then
  TARGET_DIR="$PWD"
  log "Обнаружен локальный репозиторий LabCrawler: $TARGET_DIR"
else
  USER_HOME="$HOME"
  if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
    USER_HOME="$(getent passwd "$SUDO_USER" | cut -d: -f6 || echo "$HOME")"
  fi
  TARGET_DIR="${LC_DIR:-$USER_HOME/labcrawler}"
  if [ -d "$TARGET_DIR/.git" ]; then
    log "Обновляю репозиторий в $TARGET_DIR..."
    git -C "$TARGET_DIR" fetch --depth 1 origin "$LC_BRANCH"
    git -C "$TARGET_DIR" checkout -B "$LC_BRANCH" "origin/$LC_BRANCH"
  elif [ -e "$TARGET_DIR" ] && [ -n "$(ls -A "$TARGET_DIR" 2>/dev/null || true)" ]; then
    die "Каталог $TARGET_DIR уже существует и не пуст. Укажите другой путь через LC_DIR=/путь."
  else
    log "Клонирую $LC_REPO_URL ($LC_BRANCH) в $TARGET_DIR..."
    git clone --branch "$LC_BRANCH" --depth 1 "$LC_REPO_URL" "$TARGET_DIR"
  fi
  if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
    chown -R "$SUDO_USER:" "$TARGET_DIR"
  fi
fi

cd "$TARGET_DIR"

if command -v ufw >/dev/null 2>&1 && $SUDO ufw status 2>/dev/null | grep -q "Status: active"; then
  log "Открываю порт 8443/tcp в ufw..."
  $SUDO ufw allow 8443/tcp >/dev/null || true
fi

SERVER_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}' || true)"
if [ -z "$SERVER_IP" ]; then
  SERVER_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
fi
[ -n "$SERVER_IP" ] || SERVER_IP="127.0.0.1"

if [ ! -f .env ] && [ "$SERVER_IP" != "127.0.0.1" ]; then
  printf 'LC_EXTRA_SITE_ADDRS=%s:443\n' "$SERVER_IP" > .env
  if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
    chown "$SUDO_USER:" .env
  fi
fi

log "Собираю образ и запускаю координатор LabCrawler одной командой (docker compose up -d --build)..."
"${DOCKER_CMD[@]}" compose up -d --build

log "Ожидаю готовности координатора на порту 8443..."
READY=0
for _ in $(seq 1 30); do
  if curl -skf https://127.0.0.1:8443/api/health >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 2
done

if [ "$READY" -ne 1 ]; then
  warn "Координатор не ответил вовремя. Последние логи:"
  "${DOCKER_CMD[@]}" compose logs --tail 30 coordinator-1 coordinator-2 || true
  die "Проверьте состояние командой: cd \"$TARGET_DIR\" && ${DOCKER_CMD[*]} compose ps"
fi

echo ""
log "============================================================"
log "LabCrawler успешно установлен и запущен!"
log "Каталог проекта: $TARGET_DIR"
log "Веб-интерфейс:   https://${SERVER_IP}:8443"
log "Локально:        https://localhost:8443"
log "Вход по умолч.:  administrator / LabCrawler2026"
log ""
log "Локальные агенты и mock НЕ запущены."
log "Подключение 3 ВМ: Серверы -> + Добавить агента (SSH + Ansible -> Docker lc-agent)."
log "Проверка статуса: cd \"$TARGET_DIR\" && docker compose ps"
log "Остановка:        cd \"$TARGET_DIR\" && docker compose down"
log "============================================================"
