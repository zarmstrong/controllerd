# The console drives the host's Docker daemon through the mounted socket and
# operates on the /opt checkouts in place, so it needs the docker CLI with the
# compose and buildx plugins, git and ssh.
FROM docker:29-cli AS dockercli

FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx

# Trusts and rewrites nothing (no safe.directory, no insteadOf): controllerd
# passes its own git settings to every git command (gitpolicy.py).
COPY docker/gitconfig /etc/gitconfig

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps .

ENV PYTHONUNBUFFERED=1 \
    CONTROLLERD_IN_CONTAINER=1 \
    CONTROLLERD_DATA_DIR=/opt/controllerd/data \
    CONTROLLERD_COMPOSE_DIR=/opt/docker \
    GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=yes"

EXPOSE 8080
# Readiness, not liveness: /readyz answers 503 until the console has verified
# its data directory (on a persistent mount, safe to use) and started, so a
# console stuck in that state shows as unhealthy. (A reverse proxy's health
# check uses /healthz, which always answers 200.) The start period covers the
# startup check (waited for at most readiness.FIRST_CHECK_WAIT, 17 s).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/readyz', timeout=4)"

ENTRYPOINT ["controllerd"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8080"]
