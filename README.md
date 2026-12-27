# ComfyUI Remote (RunPod Serverless)

Run the official **ComfyUI Web Interface locally** on your machine while executing workflows on **RunPod Serverless GPUs** backed by a **persistent RunPod Network Volume**.

- **$0/hr idle GPU cost**: Edit graphs, browse models, upload inputs, manage saved workflows, and inspect generation history locally without waking a GPU worker.
- **No ComfyUI fork to maintain**: Serves the official `comfyui-frontend-package` locally and bridges ComfyUI's exact HTTP + WebSocket protocol to RunPod Serverless (`/run`, `/stream`, `/cancel`) and RunPod's S3-compatible Network Volume API.
- **Guided 5-Step Setup Wizard**: Start `comfyui-remote serve`, open `http://127.0.0.1:8188`, and follow the built-in wizard with sensible defaults (public worker image, `EU-RO-1`, multi-GPU failover pools, live RunPod Catalog API v2 options). Step 5 waits up to 10 minutes for first-ever cold pulls (decoupled from active execution timeout) with guided recovery actions. Once set up, no dialogs appear—just a green **RunPod Ready** corner pill where you can edit GPU pools, Idle GPU Timer, and Request Timeout live.
- **Deployment Drift Detection & Selective Reset**: Automatically detects deleted volumes/endpoints, volume-endpoint mismatches, and stale `_meta/` caches (`source_binding.json`). Offers an in-wizard **Clear Stale Config & Start Fresh** dialog that clears only mismatched IDs/cache while preserving your API key, S3 keys, pre-fill hints, saved workflows, and run history (and skips noisy startup S3 errors when a volume is missing).
- **GHCR Image Update Detection & Rolling Updates**: Pins newly created endpoints to immutable `ghcr.io/.../repo@sha256:...` digests and checks live GHCR `:latest` manifests during setup and from the status modal. When a newer worker image is published, triggers an in-place RunPod **rolling update** without changing your endpoint ID, volume mount, GPU pools, or timers.
- **Local Dev Extensions Sync (`./local_extensions/`)**: Drop in-development custom node packs locally; ComfyUI Remote fingerprints each pack with a deterministic `.zip` + SHA-256 hash, flags missing/updated packs after setup or on the status pill, uploads the zip via S3 (`runtime/_uploads/`), and runs the standard RunPod `manage_nodes` install (`requirements.txt`, `install.py`, hot-restart, and JS sync).
- **Direct-to-Volume Missing Models Downloads**: Clicking **Download** or **Download All** inside ComfyUI's native Missing Models panel pulls weights straight from Hugging Face / CivitAI onto `/runpod-volume/models/` at data centre speed (with HTTP `Range` resume and a live progress HUD) instead of saving gigabytes to your local `~/Downloads`.
- **Live progress & latent previews**: The serverless worker streams ComfyUI's WebSocket events (`executing`, `progress_state`, `executed`, and binary preview frames) back through RunPod `/stream` to your local browser.
- **Native Custom Node Management**: Implements ComfyUI-Manager v4 routes + live WebSocket install logs so ComfyUI's built-in **"Install Missing Custom Nodes"** dialog installs packs directly onto `/runpod-volume/runtime/`, hot-restarts remote ComfyUI, and syncs updated node schemas + custom JS extensions right into your browser.
- **Zero payload-limit headaches & stateless multi-worker safe**: Input images/masks and large outputs (like 50 MB `.glb` meshes or videos) transfer directly via RunPod's Network Volume S3 API. ComfyUI's SQLite assets system is disabled everywhere (`--disable-assets`) to prevent cross-worker DB lock errors while preserving local persistent prompt history (`/api/history`, `/api/jobs`), saved workflows, and settings.

---

## Quick Start (Guided Setup — Recommended)

**Prerequisites:** Python 3.11+ and a [RunPod](https://www.runpod.io/) account. No local GPU, Docker build, or manual cloud provisioning required.

### 1. Install & start the local server

```bash
git clone https://github.com/baig97/comfyui-serverless.git
cd comfyui-serverless
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[templates]"
comfyui-remote serve
```

### 2. Follow the in-browser Setup Wizard

Open **http://127.0.0.1:8188** in your browser. The built-in Setup Wizard will walk you through 5 quick steps and save everything safely to `.env` (`0600` permissions) with live hot-reload:

1. **RunPod API Key** — Create a key in **RunPod Console → Settings → API Keys** (with Read/Write access for Network Volumes & Serverless) and paste it in.
2. **Persistent Network Volume** — Select an existing volume or create a new one right from the dialog (defaults to `EU-RO-1` with live datacenter stock and pricing from RunPod).
3. **Volume S3 Credentials** — Generate an S3 key pair in **RunPod Console → Settings → S3 API Keys** and paste it in so browsing models and loading outputs runs at $0 GPU cost.
4. **Serverless GPU Endpoint** — Select an existing endpoint or create one with sensible defaults already pre-filled:
   - **Worker Docker Image:** `ghcr.io/baig97/comfyui-remote-worker:latest` (public prebuilt image)
   - **GPU Pools:** Multi-pool 24–32 GB failover set (`ADA_24`, `AMPERE_24`, `ADA_32_PRO` filtered to your volume's datacenter) so capacity dips automatically spill over
   - **Min Workers:** `0` ($0 idle cost), **Idle GPU Timer:** `120s`, **Request Timeout:** `1200s`
5. **Initial Node Sync** — Click **Run Initial Introspection (GPU)** once to snapshot the worker's node catalog onto `/runpod-volume/_meta/` (waits up to 10 minutes for a first-ever uncached image pull; later starts take ~10–30s with FlashBoot, and every future local startup syncs via S3 in ~1–2 seconds at $0 GPU).

Once complete, you'll see a green **RunPod Ready** pill in the bottom-right corner. Click it anytime to edit your active GPU pools, adjust the **Idle GPU Timer** and **Request Timeout** live, check/roll **Worker Image** updates from GHCR, or sync **Local Extensions**.

### 3. Import a workflow & run

Drag in any ComfyUI workflow JSON:
- **Missing models?** Click **Download** / **Download All** in ComfyUI's native Missing Models panel to pull them straight onto your RunPod Network Volume.
- **Missing custom nodes?** Click **Install** in ComfyUI's native Manager dialog to install them onto `/runpod-volume/runtime/`.
- Hit **Run** — a Serverless GPU wakes up, streams live progress and previews to your browser, writes finished outputs to your volume, and sleeps back to $0 when idle.

---

## Architecture

```text
Browser (ComfyUI Web UI on localhost:8188)
   │  HTTP (/api/*) + WebSocket (/ws) + window.__comfyDesktop2 bridge
   ▼
comfyui-remote (Local Proxy)
   ├── Serves official `comfyui-frontend-package` + templates + docs
   ├── Stores local settings, workflows (`userdata/`), and history (`state.db`)
   ├── Lists models & syncs inputs/outputs via RunPod Network Volume S3 API ($0 GPU)
   └── Dispatches prompts & downloads via RunPod Serverless `/run` + `/stream` + `/cancel`
           │                                                │
           ▼                                                ▼
   RunPod Serverless Worker                     RunPod Network Volume
   (CUDA + ComfyUI + uv +                       (`/runpod-volume`)
    supervised `worker/handler.py`) ◄────────►  • /models/*
                                                 • /input/* & /output/*
                                                 • /runtime/{custom_nodes,site-packages}
                                                 • /_meta/* (object_info, ext JS, revision)
```

---

## Manual Setup (Self-Hosted / Custom Docker Image)

Prefer to configure RunPod resources manually, use your own `.env`, or build a custom worker image with baked-in nodes? Follow the steps below instead of the guided wizard.

### 1. Create a Network Volume & S3 API Key in RunPod Console

1. Create a **Network Volume** in a datacenter supporting RunPod's S3 API (e.g., `EU-RO-1`, `US-IL-1`, `US-CA-2`) and note its **Volume ID** and **Region**.
2. Go to **Settings → S3 API Keys** and generate an S3 Access Key & Secret Key.
3. *(Optional)* Pre-populate models in standard ComfyUI folders on the volume (or let ComfyUI's Missing Models UI download them directly onto the volume later):
   ```text
   /models/checkpoints/
   /models/loras/
   /models/vae/
   /models/diffusion_models/   (or /models/unet/)
   /models/text_encoders/      (or /models/clip/)
   /models/controlnet/
   /models/background_removal/
   /models/geometry_estimation/
   /models/upscale_models/
   ```
   Example using `aws` CLI:
   ```bash
   aws --endpoint-url https://s3api-eu-ro-1.runpod.io s3 cp \
     flux1-dev.safetensors s3://<YOUR_VOLUME_ID>/models/checkpoints/flux1-dev.safetensors
   ```

### 2. Deploy a Serverless Endpoint (Prebuilt or Custom Docker Image)

You can use the public prebuilt image **`ghcr.io/baig97/comfyui-remote-worker:latest`**, or build and push your own:

1. *(Optional)* Copy [`worker/custom_nodes.txt.example`](worker/custom_nodes.txt.example) to `worker/custom_nodes.txt` and list any custom node git repositories you want baked into the container image.
2. Build and push to Docker Hub or GHCR:
   ```bash
   docker build -f worker/Dockerfile -t <your-user>/comfyui-remote-worker:latest .
   docker push <your-user>/comfyui-remote-worker:latest
   ```
3. In **RunPod Console → Serverless → New Endpoint**:
   - **Container Image:** `ghcr.io/baig97/comfyui-remote-worker:latest` (or your custom image)
   - **Network Volume:** Attach your Network Volume (mounted at `/runpod-volume`)
   - **GPU Pools:** Select multiple compatible 24–32 GB pools in your volume's datacenter (e.g., `ADA_24`, `AMPERE_24`, `ADA_32_PRO`) for automatic failover
   - **Active Workers:** `0` ($0 idle cost) · **Max Workers:** `1`+
   - **Idle Timeout:** `120`s recommended · **Execution Timeout:** `1200`s (for heavy 3D/video pipelines)

### 3. Configure `.env`, Introspect & Launch

```bash
cp .env.example .env
# Fill in RUNPOD_API_KEY, RUNPOD_ENDPOINT_ID, RUNPOD_S3_ACCESS_KEY,
# RUNPOD_S3_SECRET_KEY, RUNPOD_VOLUME_ID, and RUNPOD_VOLUME_REGION

comfyui-remote doctor       # Verify S3 volume access & RunPod endpoint health
comfyui-remote introspect   # One-time worker snapshot of /object_info -> /_meta/
comfyui-remote serve        # Launch local UI at http://127.0.0.1:8188
```

When all 5 checks pass, no setup dialog appears—only the green **RunPod Ready** status pill in the bottom-right corner.

---

## CLI Reference

| Command | Description | Wakes GPU? |
|---|---|---|
| `comfyui-remote serve [--host 127.0.0.1] [--port 8188]` | Start the local ComfyUI web interface & proxy | No |
| `comfyui-remote sync` | Pull `_meta/` bundle & refresh live model listings via S3 | No |
| `comfyui-remote models [folder]` | List models on your Network Volume (e.g. `checkpoints`, `loras`) | No |
| `comfyui-remote doctor` | Validate local config, S3 volume access, and RunPod endpoint health | No |
| `comfyui-remote introspect [--timeout 600]` | Run a worker introspection job to rebuild `_meta/` after custom node updates | Yes (once) |
| `comfyui-remote nodes list` | List installed custom node packs on the Network Volume | No |
| `comfyui-remote nodes install <pack-or-git-url>` | Install a Registry pack or git repo onto `/runpod-volume/runtime/` | Yes |
| `comfyui-remote nodes push [path]` | Zip & upload a local dev extension via S3 and install it on RunPod (omit path to push all pending in `./local_extensions`) | Yes |
| `comfyui-remote nodes uninstall/enable/disable <id>` | Remove or toggle a runtime custom node pack | Yes |
| `comfyui-remote nodes update [id \| --all]` | Update one or all runtime custom node packs | Yes |
| `comfyui-remote nodes export -o worker/custom_nodes.txt` | Export installed packs so you can periodically bake them into Docker | No |

---

## Custom Nodes & "Install Missing Nodes"

ComfyUI Remote ships with **ComfyUI-Manager v4** enabled by default:

1. **Native UI Flow (Default):** Load any workflow with missing custom nodes in your browser. ComfyUI automatically displays its native **"Install Missing Custom Nodes"** dialog. Clicking **Install**:
   - Sends a `manage_nodes` job to RunPod Serverless.
   - Installs the pack into `/runpod-volume/runtime/custom_nodes/` and its dependencies via `uv` into `/runpod-volume/runtime/site-packages/` (while protecting baked PyTorch/CUDA packages via `/worker/base-constraints.txt`).
   - Streams live install logs directly into ComfyUI's Manager drawer.
   - Bumps `/runpod-volume/_meta/nodes_revision.json` (so any other warm serverless workers automatically hot-restart ComfyUI before their next job), hot-restarts ComfyUI, refreshes `/object_info` + custom JS extensions, and syncs them back to your local UI.
2. **Local Dev Extensions (Uncommitted / Private Packs):** Place any in-development custom node folder (containing `__init__.py` or `pyproject.toml`) inside `./local_extensions/` (or set `COMFY_REMOTE_LOCAL_EXTENSIONS_DIR` in `.env`, colon-separated for multiple paths):
   ```text
   local_extensions/
   └── comfyui-gnm-avatar/
       ├── __init__.py       # or pyproject.toml
       ├── requirements.txt  # optional
       ├── install.py        # optional
       └── web/              # optional frontend JS
   ```
   Each pack is zipped deterministically and fingerprinted with SHA-256 against `_meta/installed_nodes.json` (ignoring `.git/`, `__pycache__/`, `.venv/`, `node_modules/`, `*.pyc`, `.DS_Store`, and sidecars). After setup completes—or from the **RunPod Ready** status modal or `comfyui-remote nodes push`—you can upload and install missing or modified packs directly onto `/runpod-volume/runtime/`.
3. **Opt-in Silent Auto-Install on Queue:** Set `COMFY_REMOTE_AUTO_INSTALL_MISSING_NODES=true` in `.env` (or `server.auto_install_missing_nodes: true` in YAML) if you want missing custom nodes to be resolved via Comfy Registry and installed automatically whenever you hit **Queue Prompt**.
4. **Baking Favorite Nodes Into Docker:** Volume-installed nodes are instant to iterate with; once your node stack stabilizes, run `comfyui-remote nodes export -o worker/custom_nodes.txt` and rebuild `worker/Dockerfile` for faster cold starts.

You can also trigger sync/introspection, check local extensions, or inspect health over HTTP while the server is running:
- `GET /api/remote/status`
- `POST /api/remote/sync`
- `POST /api/remote/introspect`
- `GET /api/remote/local-extensions`
- `POST /api/remote/local-extensions/install`
- `POST /api/remote/setup/reset-deployment`
- `POST /api/remote/setup/endpoint/update-image`

---

## Optional YAML Configuration (`--config`)

For custom node model dropdown overrides or multiple profiles, pass `--config my-profile.yaml`:

```yaml
runpod:
  endpoint_id: "your-endpoint-id"
  stream_poll_interval: 0.5
  job_timeout_seconds: 1200
volume:
  volume_id: "your-volume-id"
  region: "eu-ro-1"
server:
  host: "127.0.0.1"
  port: 8188
  model_cache_ttl: 60
  max_concurrent_jobs: 4
  # Map custom node dropdown inputs to Network Volume model categories:
  model_input_overrides:
    MyCustomLoraLoader.weight_file: loras
```

---

## Running the Test Suite

```bash
pip install -e ".[dev,templates]"
pytest -v
```

The test suite (53 tests) covers:
- Configuration loading, defaults & S3 endpoint derivation (`tests/test_config.py`)
- S3 pagination, error handling, & local volume storage (`tests/test_storage.py`)
- Live model patching (V1/V3 schemas, ComfyUI 0.50+ loaders), cache provenance (`source_binding.json`), selective cache clear, decoupled introspect timeout & tar-slip extension bundle protection (`tests/test_metadata_sync.py`)
- Local dev extension discovery, deterministic zip hashing, escaping-symlink rejection, worker `archive_volume_key` extraction & E2E install/update detection (`tests/test_local_extensions.py`)
- GHCR manifest digest checks, auto-pinning on create & in-place RunPod rolling updates (`tests/test_image_check.py`)
- Direct-to-volume model downloads, HTTP `Range` `.part` resume, SSE progress & `window.__comfyDesktop2` bridge (`tests/test_model_downloader.py`)
- User data, settings, workflows, path traversal & XSS defenses (`tests/test_user_data.py`)
- Image/mask uploads, deduplication, S3 cache-miss `/view`, preview transcoding & channels (`tests/test_media.py`)
- Persistent local history & `/api/jobs` filtering/sorting/pagination (`tests/test_state_and_jobs.py`)
- RunPod HTTP client retries, auth errors & cancellation (`tests/test_runpod_client.py`)
- Serverless `worker/handler.py` streaming, binary previews, timeout interrupts & introspection (`tests/test_worker_handler.py`)
- End-to-end integration with real `comfyui-frontend-package`, WebSockets, live previews, cold-start-aware execution timeout, output sync, restart persistence, cancellation, validation errors & CSRF protection (`tests/test_e2e_server.py`)
- Custom node Manager v4 UI routes, live WS install logs, multi-worker revision hot-restarts, requirements filtering & opt-in auto-install (`tests/test_node_manager.py`)
- 5-step Setup Checklist, deployment drift detection & selective reset, RunPod Management API v2 dynamic catalog/provisioning, multi-GPU defaults, live GPU pool & timer editing, `.env` `0600` persistence & `setup_wizard.js` extension (`tests/test_setup_wizard.py`)
- CLI commands (`tests/test_cli.py`)
