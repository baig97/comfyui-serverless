#!/usr/bin/env bash
set -euo pipefail

VOLUME_ROOT="${RUNPOD_VOLUME_PATH:-/runpod-volume}"
COMFY_DIR="${COMFYUI_DIR:-/comfyui}"

echo "[comfyui-remote-worker] Starting up..."
echo "[comfyui-remote-worker] Volume root: ${VOLUME_ROOT}"
echo "[comfyui-remote-worker] ComfyUI dir: ${COMFY_DIR}"

# Ensure persistent volume subdirectories exist when the network volume is attached
if [ -d "${VOLUME_ROOT}" ]; then
  mkdir -p \
    "${VOLUME_ROOT}/models/checkpoints" \
    "${VOLUME_ROOT}/models/loras" \
    "${VOLUME_ROOT}/models/vae" \
    "${VOLUME_ROOT}/models/text_encoders" \
    "${VOLUME_ROOT}/models/diffusion_models" \
    "${VOLUME_ROOT}/models/controlnet" \
    "${VOLUME_ROOT}/models/embeddings" \
    "${VOLUME_ROOT}/models/upscale_models" \
    "${VOLUME_ROOT}/models/clip_vision" \
    "${VOLUME_ROOT}/input" \
    "${VOLUME_ROOT}/output" \
    "${VOLUME_ROOT}/_meta" \
    "${VOLUME_ROOT}/runtime/custom_nodes" \
    "${VOLUME_ROOT}/runtime/site-packages" \
    "${VOLUME_ROOT}/runtime/uv-cache"
else
  echo "[comfyui-remote-worker] WARNING: ${VOLUME_ROOT} not found; falling back to local ephemeral dirs"
  mkdir -p "${COMFY_DIR}/input" "${COMFY_DIR}/output"
fi

# `handler.py` supervises the inner ComfyUI process so it can hot-restart ComfyUI
# whenever custom nodes are installed, updated, or toggled on the persistent volume.
export COMFY_MANAGED_PROCESS="${COMFY_MANAGED_PROCESS:-1}"
exec python3 -u /worker/handler.py
