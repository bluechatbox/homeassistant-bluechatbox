#!/bin/sh
# Runs the tests inside Home Assistant's own container.
# WHEELS=<folder> uses a local bluechatbox-mls wheel instead of the published one.
cd "$(dirname "$0")/.." || exit 1
exec docker run --rm -e PYTHONUNBUFFERED=1 -e PIP_ROOT_USER_ACTION=ignore --entrypoint sh \
  -v "$PWD":/repo ${WHEELS:+-v "$WHEELS":/wheels:ro} ghcr.io/home-assistant/home-assistant:stable -c '
  python3 /repo/tests/house_sim.py || exit 1
  if [ -d /wheels ]; then pip install -q --no-deps /wheels/*.whl; else pip install -q "bluechatbox-mls>=0.1.3,<0.2"; fi || exit 1
  python3 /repo/tests/e2e_sim.py
  exit $?'
