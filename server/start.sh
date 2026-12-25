#!/bin/sh
# Container entry point: make sure the TLS certificates exist, then serve the API and
# admin over HTTPS (8787 for TVs, 8789 for browsers), and over HTTP the install page (8788)
# and other apps' API (8790).
set -e
python -m app.tls
# Plain-HTTP install page on 8788: serves only the APK (see app/install.py).
uvicorn app.install:app --host 0.0.0.0 --port 8788 --workers 1 --no-access-log &
# One process on purpose: stream slots and proxy fan-out live in memory (app/serve.py).
exec python -m app.serve
