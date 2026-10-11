# Образ приложения (координатор, mock, CLI) и образ агента (с sshd для демо SSH-шлюза).
#   docker build -f deploy/Dockerfile --target app   -t labcrawler/app .
#   docker build -f deploy/Dockerfile --target agent -t labcrawler/agent .
FROM python:3.12-slim AS app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml alembic.ini ./
COPY common ./common
COPY coordinator ./coordinator
COPY agent ./agent
COPY mock ./mock
RUN pip install . && useradd --system --uid 10001 --create-home lc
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
