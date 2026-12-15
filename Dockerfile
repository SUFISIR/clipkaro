FROM node:22-slim AS bgutil
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider /bgutil \
 && cd /bgutil/server && npm ci --ignore-scripts && npx tsc && npm prune --omit=dev
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl unzip ca-certificates && rm -rf /var/lib/apt/lists/*
# Deno: yt-dlp JS challenge solver (YouTube ke liye zaroori)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
# PO-token provider (bgutil script mode): YouTube bot-wall bypass for datacenter IPs
COPY --from=node:22-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=bgutil /bgutil/server /opt/bgutil/server
# Cloudflare WARP egress: Render datacenter IP ko YouTube bot-wall deta hai,
# WARP tunnel se traffic Cloudflare IP se nikalta hai (wireproxy userspace, ~4MB RAM)
RUN curl -fsSL -o /usr/local/bin/wgcf https://github.com/ViRb3/wgcf/releases/download/v2.2.31/wgcf_2.2.31_linux_amd64 \
 && chmod +x /usr/local/bin/wgcf \
 && curl -fsSL -o /tmp/wireproxy.tar.gz https://github.com/windtf/wireproxy/releases/download/v1.1.2/wireproxy_linux_amd64.tar.gz \
 && tar -xzf /tmp/wireproxy.tar.gz -C /usr/local/bin wireproxy && chmod +x /usr/local/bin/wireproxy && rm /tmp/wireproxy.tar.gz
RUN set +e; cd /tmp; wgcf register --accept-tos && wgcf generate \
 && cp /tmp/wgcf-profile.conf /app-wireproxy.conf \
 && printf '\n[Socks5]\nBindAddress = 127.0.0.1:1080\n\n[http]\nBindAddress = 127.0.0.1:8080\n' >> /app-wireproxy.conf \
 && echo "WARP profile ready" || echo "WARNING: WARP registration failed, direct chalega"
WORKDIR /app
COPY api/requirements.txt api/requirements.txt
RUN pip install --no-cache-dir -r api/requirements.txt
COPY api api
COPY start.sh start.sh
RUN chmod +x start.sh
CMD ["./start.sh"]
