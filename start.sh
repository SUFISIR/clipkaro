#!/bin/sh
if [ -f /app-wireproxy.conf ]; then
  wireproxy -c /app-wireproxy.conf &
  sleep 3
fi
exec uvicorn api.main:app --host 0.0.0.0 --port ${PORT:-10000}
