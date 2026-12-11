# Experimental runtime, not a released or deployed service.
FROM node:24-bookworm-slim AS node
FROM ubuntu:24.04 AS runtime
COPY --from=node /usr/local/bin/ /usr/local/bin/
COPY --from=node /usr/local/lib/node_modules/ /usr/local/lib/node_modules/
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates ffmpeg fontconfig fonts-dejavu-core python3 python3-venv libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir faster-whisper==1.2.1 av==18.1.0 \
    && npm install --ignore-scripts -g @makemyclip/editor@0.7.0 \
    && npm cache clean --force \
    && useradd --uid 10001 --create-home media \
    && mkdir -p /work /opt/models \
    && chown media:media /work /opt/models
ENV PATH="/opt/venv/bin:${PATH}" MAKEMYCLIP_FFMPEG_PATH=/usr/bin/ffmpeg HF_HOME=/opt/models
COPY media_job.py /opt/media/media_job.py
ENV PYTHONPATH=/opt/media
USER media
WORKDIR /work
# Default only exposes the existing CLI; no HTTP endpoint or credentials.
CMD ["clip", "--help"]

FROM runtime AS bench
USER root
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends espeak-ng \
    && rm -rf /var/lib/apt/lists/*
COPY bench.py speech_bench.py montage_bench.py job_bench.py /tests/
USER media
# Model fetched only in build stage; no user data, no inference API.
RUN cd /tests && python -c "from speech_bench import MODEL,REVISION,snapshot_download; snapshot_download(MODEL, revision=REVISION, allow_patterns=['config.json','model.bin','tokenizer.json','vocabulary.*','preprocessor_config.json'])"
ENV HF_HUB_OFFLINE=1 HOME=/tmp XDG_CACHE_HOME=/tmp/cache PYTHONDONTWRITEBYTECODE=1
CMD ["python", "/tests/montage_bench.py"]
