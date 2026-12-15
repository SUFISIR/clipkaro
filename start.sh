#!/bin/sh
# WARP setup runs in the BACKGROUND so uvicorn binds the port immediately.
# Blocking on wgcf registration (rate limits / network timeouts) delayed
# port detection and made Render deploys fail health checks.
(
  if [ ! -f /app-wireproxy.conf ]; then
    cd /tmp && for i in 1 2 3; do
      wgcf register --accept-tos && wgcf generate && break
      sleep 5
    done
    if [ -f /tmp/wgcf-profile.conf ]; then
      cp /tmp/wgcf-profile.conf /app-wireproxy.conf
      printf '\n[Socks5]\nBindAddress = 127.0.0.1:1080\n\n[http]\nBindAddress = 127.0.0.1:8080\n' >> /app-wireproxy.conf
    fi
  fi
  if [ -f /app-wireproxy.conf ]; then
    wireproxy -c /app-wireproxy.conf
  fi
) &
exec uvicorn api.main:app --host 0.0.0.0 --port ${PORT:-10000}
