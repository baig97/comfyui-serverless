# Production RunPod Serverless Worker for ComfyUI Remote
#
# Build example:
#   docker build -f worker/Dockerfile -t youruser/comfyui-remote-worker:latest .
#
# Optional build args:
#   --build-arg COMFYUI_REF=master
#   --build-arg CUDA_VERSION=12.8.1
#   --build-arg CUDA_FLAVOR=base   # Smallest & fastest cold start (PyTorch cu128 wheels bundle CUDA/cuDNN); use `devel` if custom nodes compile C++/CUDA

ARG CUDA_VERSION=12.8.1
ARG CUDA_FLAVOR=base
FROM nvidia/cuda:${CUDA_VERSION}-${CUDA_FLAVOR}-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    COMFYUI_DIR=/comfyui \
    RUNPOD_VOLUME_PATH=/runpod-volume \
    UV_CACHE_DIR=/runpod-volume/runtime/uv-cache \
    COMFY_MANAGED_PROCESS=1

# System dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3.11 \
    python3.11-venv \
    python3.11-dev \
    python3-pip \
    git \
    curl \
    ffmpeg \
    libgl1 \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender-dev \
    && rm -rf /var/lib/apt/lists/* \
    && update-alternatives --install /usr/bin/python3 python3 /usr/bin/python3.11 1 \
    && python3 -m pip install --upgrade pip setuptools wheel

# Install PyTorch (CUDA 12.8 wheel index for PyTorch >= 2.7 required by latest ComfyUI / comfy_kitchen)
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cu128
RUN pip install --index-url "${TORCH_INDEX_URL}" \
    torch torchvision torchaudio

# Clone ComfyUI
ARG COMFYUI_REF=master
RUN git clone --depth 1 --branch "${COMFYUI_REF}" https://github.com/Comfy-Org/ComfyUI.git "${COMFYUI_DIR}" \
    && pip install -r "${COMFYUI_DIR}/requirements.txt"

# Install optional custom nodes listed in worker/custom_nodes.txt (if provided)
WORKDIR /worker
COPY worker/custom_nodes.txt* /worker/
RUN if [ -f /worker/custom_nodes.txt ]; then \
      while IFS= read -r line || [ -n "$line" ]; do \
        line="$(echo "$line" | sed 's/#.*//' | xargs)"; \
        [ -z "$line" ] && continue; \
        repo="$(echo "$line" | awk '{print $1}')"; \
        ref="$(echo "$line" | awk '{print $2}')"; \
        name="$(basename "$repo" .git)"; \
        echo "Installing custom node: $name ($repo $ref)"; \
        if [ -n "$ref" ]; then \
          git clone --depth 1 --branch "$ref" "$repo" "${COMFYUI_DIR}/custom_nodes/${name}"; \
        else \
          git clone --depth 1 "$repo" "${COMFYUI_DIR}/custom_nodes/${name}"; \
        fi; \
        if [ -f "${COMFYUI_DIR}/custom_nodes/${name}/requirements.txt" ]; then \
          pip install -r "${COMFYUI_DIR}/custom_nodes/${name}/requirements.txt"; \
        fi; \
      done < /worker/custom_nodes.txt; \
    fi

# Install RunPod worker runtime dependencies (including `uv` for fast runtime node deps)
COPY worker/requirements-worker.txt /worker/requirements-worker.txt
RUN pip install -r /worker/requirements-worker.txt

# Freeze baked core/CUDA packages as constraints so runtime custom node installs
# never overwrite or downgrade baked PyTorch/CUDA/numpy packages.
RUN pip freeze | grep -iE '^(torch|torchvision|torchaudio|xformers|triton|nvidia-|numpy|aiohttp|Pillow|safetensors|transformers)==' \
    > /worker/base-constraints.txt || true

# Append persistent Network Volume runtime site-packages AFTER baked system site-packages
RUN python3 -c "import site, pathlib; sp = pathlib.Path(site.getsitepackages()[0]); (sp / 'runpod_volume_overlay.pth').write_text('/runpod-volume/runtime/site-packages\n')"

# Build-time smoke test: catch PyTorch / comfy_kitchen / RunPod SDK incompatibilities before publishing
RUN python3 -c "import torch, comfy_kitchen, runpod; print('Worker runtime OK: torch', torch.__version__, 'cuda', torch.version.cuda, 'runpod', runpod.__version__)"

COPY worker/extra_model_paths.yaml /worker/extra_model_paths.yaml
COPY worker/handler.py /worker/handler.py
COPY worker/start.sh /worker/start.sh
RUN chmod +x /worker/start.sh

CMD ["/worker/start.sh"]
