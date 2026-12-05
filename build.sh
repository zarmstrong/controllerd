#!/usr/bin/env bash
# build.sh
#
# Rebuilds the controllerd console image from this checkout and recreates the
# container. Other services are left as they are.
#
# Where it runs: on the host, by hand (or by the console's self-update helper).
# Needs: Docker with the compose plugin, and access to /opt/docker and its .env.
set -euo pipefail

cd /opt/docker
docker compose up -d --build controllerd
