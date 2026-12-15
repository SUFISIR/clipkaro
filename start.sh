#!/bin/sh
# PO-token provider server (YouTube bot-check ke liye), background mein
node --max-old-space-size=128 /opt/bgutil/build/main.js --port 4416 &
exec uvicorn api.main:app --host 0.0.0.0 --port ${PORT:-10000}
