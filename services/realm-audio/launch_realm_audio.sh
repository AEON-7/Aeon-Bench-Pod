#!/usr/bin/env bash
# Launch persistent realm-audio (ACE Music V1 Flash) container with memory/disk guards.
set -euo pipefail

CONTAINER_NAME="${CONTAINER_NAME:-realm-audio-ace}"
IMAGE="${IMAGE:-vllm/vllm-openai:v0.35.0}"
PORT="${PORT:-18610}"
DATA_DIR="${DATA_DIR:-$HOME/realm-audio-ab}"
SERVER_SCRIPT="${SERVER_SCRIPT:-$(cd "$(dirname "$0")" && pwd)/realm_audio_server.py}"
OUT_SUBDIR="${OUT_SUBDIR:-realm_audio_service}"
MIN_MEM_GIB="${MIN_MEM_GIB:-9}"
MAX_DISK_PCT="${MAX_DISK_PCT:-93}"

# Memory guard: require MemAvailable >= MIN_MEM_GIB GiB
MEM_AVAIL_KB=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
MEM_AVAIL_GIB=$(( MEM_AVAIL_KB / 1024 / 1024 ))
if (( MEM_AVAIL_GIB < MIN_MEM_GIB )); then
  echo "ERROR: MemAvailable=${MEM_AVAIL_GIB} GiB < required ${MIN_MEM_GIB} GiB" >&2
  exit 1
fi

# Disk guard: require root filesystem usage < MAX_DISK_PCT %
DISK_PCT=$(df --output=pcent / | tail -n 1 | tr -dc '0-9')
if (( DISK_PCT >= MAX_DISK_PCT )); then
  echo "ERROR: Root disk usage=${DISK_PCT}% >= limit ${MAX_DISK_PCT}%" >&2
  exit 1
fi

echo "Guards OK: MemAvailable=${MEM_AVAIL_GIB} GiB, Disk=${DISK_PCT}%"
mkdir -p "${DATA_DIR}/out/${OUT_SUBDIR}"

docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true

docker run -d \
  --name "${CONTAINER_NAME}" \
  --gpus all \
  --ipc=host \
  -p "127.0.0.1:${PORT}:${PORT}" \
  -v "${DATA_DIR}:/w" \
  -v "${SERVER_SCRIPT}:/app/realm_audio_server.py:ro" \
  -e PYTHONPATH=/w/pyace:/w/ace-src \
  -e HF_HUB_OFFLINE=1 \
  -e ACE_MODELS_DIR=/w/models/ace \
  -e ACE_OUT_DIR="/w/out/${OUT_SUBDIR}" \
  -e ACE_HOST=0.0.0.0 \
  -e ACE_PORT="${PORT}" \
  --entrypoint python3 \
  "${IMAGE}" \
  /app/realm_audio_server.py

echo "Waiting for ${CONTAINER_NAME} on 127.0.0.1:${PORT}/health ..."
for i in $(seq 1 120); do
  if ! docker ps --format '{{.Names}}' | grep -qx "${CONTAINER_NAME}"; then
    echo "ERROR: Container ${CONTAINER_NAME} exited prematurely:" >&2
    docker logs "${CONTAINER_NAME}" >&2 || true
    exit 1
  fi
  if curl -fsS "http://127.0.0.1:${PORT}/health" 2>/dev/null | grep -q '"ready":true'; then
    echo "Service ready:"
    curl -fsS "http://127.0.0.1:${PORT}/health"
    echo
    exit 0
  fi
  sleep 2
done

echo "ERROR: Timed out waiting for ${CONTAINER_NAME} to become ready" >&2
docker logs "${CONTAINER_NAME}" | tail -n 60 >&2 || true
exit 1
