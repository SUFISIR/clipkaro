FROM node:22-slim AS potbuild
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates python3 make g++ && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /pot \
 && cd /pot/server && npm ci && npx tsc && npm prune --omit=dev

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl unzip ca-certificates && rm -rf /var/lib/apt/lists/*
# Node (PO-token server ke liye) + Deno (yt-dlp JS challenge solver)
COPY --from=node:22-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
COPY --from=potbuild /pot/server /opt/bgutil
WORKDIR /app
COPY api/requirements.txt api/requirements.txt
RUN pip install --no-cache-dir -r api/requirements.txt
COPY api api
COPY start.sh start.sh
RUN chmod +x start.sh
CMD ["./start.sh"]
