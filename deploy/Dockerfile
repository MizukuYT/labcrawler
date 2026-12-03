# Образ приложения (координатор, mock, CLI) и образ агента (с sshd для демо SSH-шлюза).
#   docker build -f deploy/Dockerfile --target app   -t labcrawler/app .
#   docker build -f deploy/Dockerfile --target agent -t labcrawler/agent .
FROM python:3.12-slim AS app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml alembic.ini ./
# Зависимости ставятся отдельным слоем и кэшируются: правка кода не заставляет заново скачивать их с PyPI
# (сборка быстрее и не зависит от сети при каждой правке)
RUN python -c "import tomllib, subprocess, sys; deps = tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']; subprocess.check_call([sys.executable, '-m', 'pip', 'install', *deps])"
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client sshpass ansible-core \
 && rm -rf /var/lib/apt/lists/*
COPY common ./common
COPY coordinator ./coordinator
COPY agent ./agent
COPY mock ./mock
COPY deploy/ansible ./deploy/ansible
# AGENT_REV нужен только для демонстрации автообновления агентов: даёт «новую сборку» кода агента без изменения исходников
ARG AGENT_REV=
RUN if [ -n "$AGENT_REV" ]; then echo "# build revision $AGENT_REV" >> agent/lc_agent/__init__.py; fi
RUN (pip --retries 1 --timeout 8 install --no-deps . || python -c "import pathlib, shutil, sysconfig; dst = pathlib.Path(sysconfig.get_path('purelib')); [((dst / p.name).exists() and shutil.rmtree(dst / p.name), shutil.copytree(p, dst / p.name)) for p in (pathlib.Path('common/lc_common'), pathlib.Path('coordinator/lc_coordinator'), pathlib.Path('agent/lc_agent'), pathlib.Path('mock/lc_mock'))]; bin_d = pathlib.Path(sysconfig.get_path('scripts')); (bin_d / 'lc-admin').write_text('#!/usr/local/bin/python\nimport sys\nfrom lc_coordinator.cli import main\nsys.exit(main())\n'); (bin_d / 'lc-agent').write_text('#!/usr/local/bin/python\nimport sys\nfrom lc_agent.main import main\nsys.exit(main())\n'); (bin_d / 'lc-admin').chmod(0o755); (bin_d / 'lc-agent').chmod(0o755); di = dst / 'labcrawler-1.0.0.dist-info'; di.mkdir(exist_ok=True); (di / 'METADATA').write_text('Metadata-Version: 2.1\nName: labcrawler\nVersion: 1.0.0\n')") && useradd --system --uid 10001 --create-home lc \
 && mkdir -p /home/lc/state && chown lc /home/lc/state
USER 10001
CMD ["python", "-m", "lc_coordinator.serve"]

FROM app AS agent
USER root
# ffmpeg нужен только для перепаковки дорожек HLS (видео+звук) в один MP4 без перекодирования (-c copy)
RUN apt-get update && apt-get install -y --no-install-recommends openssh-server procps ffmpeg \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10002 --create-home --shell /bin/bash downloader \
 && mkdir -p /data/videos /run/sshd /home/downloader/state \
 && chown -R downloader:downloader /data/videos /home/downloader \
 && printf '%s\n' 'PasswordAuthentication no' 'PermitRootLogin no' 'AllowUsers downloader' 'X11Forwarding no' \
        'AllowTcpForwarding no' 'MaxAuthTries 3' > /etc/ssh/sshd_config.d/lc.conf
COPY deploy/agent-entrypoint.sh /usr/local/bin/agent-entrypoint.sh
RUN chmod +x /usr/local/bin/agent-entrypoint.sh
EXPOSE 22
# sshd стартует от root (нужен только для демо SSH-шлюза), сам агент — от непривилегированного downloader
ENTRYPOINT ["/usr/local/bin/agent-entrypoint.sh"]

# «Чистый» сервер для проверки установки агента по SSH: sshd + Python/venv, агента на нём нет.
# Координатор ставит агента сам (POST /api/workers/{id}/deploy): загружает пакет, создаёт virtualenv, запускает.
FROM python:3.12-slim AS sshhost
RUN apt-get update && apt-get install -y --no-install-recommends openssh-server procps \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10003 --create-home --shell /bin/bash downloader \
 && mkdir -p /run/sshd /data/videos && chown downloader:downloader /data/videos \
 && printf '%s\n' 'PasswordAuthentication no' 'PermitRootLogin no' 'AllowUsers downloader' 'X11Forwarding no' \
        'AllowTcpForwarding no' 'MaxAuthTries 3' > /etc/ssh/sshd_config.d/lc.conf
COPY deploy/sshhost-entrypoint.sh /usr/local/bin/sshhost-entrypoint.sh
RUN chmod +x /usr/local/bin/sshhost-entrypoint.sh
EXPOSE 22
ENTRYPOINT ["/usr/local/bin/sshhost-entrypoint.sh"]
