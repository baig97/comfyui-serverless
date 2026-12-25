# ComfyUI Remote (RunPod Serverless)

Run the official **ComfyUI Web Interface locally** on your machine while executing workflows on **RunPod Serverless GPUs** backed by a **persistent RunPod Network Volume**.

- **\$0/hr idle GPU cost**: Edit graphs, browse models, upload inputs, manage saved workflows, and inspect generation history locally without waking a GPU worker.
- **No ComfyUI fork to maintain**: Serves the official `comfyui-frontend-package` locally and bridges ComfyUI's exact HTTP + WebSocket protocol to RunPod Serverless (`/run`, `/stream`, `/cancel`) and RunPod's S3-compatible Network Volume API.
- **Live progress & latent previews**: The serverless worker streams ComfyUI's WebSocket events (`executing`, `progress_state`, `executed`, and binary preview frames) back through RunPod `/stream` to your local browser.
- **Zero payload-limit headaches**: Input images/masks and generated outputs transfer directly via RunPod's Network Volume S3 API (bypassing RunPod's 10 MB `/run` payload limit).
- **Guided UI Setup Wizard + Corner Status Pill**: Launch `comfyui-remote serve` right away — a built-in ComfyUI web extension checks your setup across 5 levels (RunPod API key → Network Volume → S3 credentials → Serverless GPU endpoint → Node schema sync), lets you select or create volumes & endpoints using live options fetched from RunPod's Catalog API v2 (zero hardcoded regions or GPUs), saves settings to `.env` (`0600`), and hot-reconfigures in place. Once configured, no dialogs appear—just a subtle green **RunPod Ready** corner badge.
- **Native Custom Node Management & Auto-Install**: Implements ComfyUI-Manager v4 routes + live WebSocket install logs so ComfyUI's built-in **"Install Missing Custom Nodes"** dialog installs packs directly onto `/runpod-volume/runtime/`, hot-restarts remote ComfyUI, and syncs updated node schemas + custom JS extensions right into your browser (with optional hands-free auto-install on queue).
- **Stateless multi-worker safe**: ComfyUI's SQLite assets system is disabled everywhere (`--disable-assets` / `"assets": false`), preventing cross-worker DB lock errors while preserving local persistent prompt history (`/api/history`, `/api/jobs`), saved workflows, settings, and PNG metadata.

---

## Architecture

```text
Browser (ComfyUI Web UI)
   │  HTTP (/api/*) + WebSocket (/ws)
   ▼
comfyui-remote (Local Proxy on 127.0.0.1:8188)
   ├── Serves official `comfyui-frontend-package` + templates + docs
   ├── Stores local settings, workflows (`userdata/`), and history (`state.db`)
   ├── Lists models & syncs inputs/outputs via RunPod Network Volume S3 API (0 GPU)
   └── Dispatches prompts via RunPod Serverless `/run` + `/stream` + `/cancel`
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

## Quick Start

### 1. Create a RunPod Persistent Network Volume & S3 API Key

1. In the **RunPod Console**, create a **Network Volume** in a datacenter that supports RunPod's S3-compatible API (e.g., `EU-RO-1`, `US-IL-1`, `US-CA-2`). Note the **Volume ID** and **Region**.
2. Go to **Settings → S3 API Keys** and generate an S3 Access Key & Secret Key.
3. Upload your models into standard ComfyUI subfolders on the volume (using `runpodctl`, `aws s3`, or a temporary pod):
   ```text
   /models/checkpoints/
   /models/loras/
   /models/vae/
   /models/diffusion_models/   (or /models/unet/)
   /models/text_encoders/      (or /models/clip/)
   /models/controlnet/
   /models/embeddings/
   /models/upscale_models/
   ```
   Example using `aws` CLI:
   ```bash
   aws --endpoint-url https://s3api-eu-ro-1.runpod.io s3 cp \
     flux1-dev.safetensors s3://<YOUR_VOLUME_ID>/models/checkpoints/flux1-dev.safetensors
   ```

### 2. Build & Deploy the RunPod Serverless Worker

1. *(Optional)* Copy [`worker/custom_nodes.txt.example`](worker/custom_nodes.txt.example) to `worker/custom_nodes.txt` and list any custom node git repositories you want baked into the container image.
2. Build and push the Docker image to Docker Hub or GHCR:
   ```bash
   docker build -f worker/Dockerfile -t <your-dockerhub-user>/comfyui-remote-worker:latest .
   docker push <your-dockerhub-user>/comfyui-remote-worker:latest
   ```
3. In the **RunPod Console → Serverless → New Endpoint**:
   - **Container Image**: `<your-dockerhub-user>/comfyui-remote-worker:latest`
   - **Network Volume**: Attach the Network Volume you created in Step 1 (RunPod mounts it at `/runpod-volume`)
   - **GPU**: Choose your target GPU (e.g., RTX 4090, L40S, A100)
   - **Active Workers**: `0` (for \$0 idle cost)
   - **Max Workers**: `1` or more (scales automatically for parallel batches)
   - **Idle Timeout**: `60`–`180` seconds recommended (keeps models warm in VRAM while you iterate)
   - **Execution Timeout**: `600` seconds (or higher for long video workflows)
   - Note the **Endpoint ID** and your **RunPod API Key**.

### 3. Install & Launch (Automatic UI Setup or Manual `.env`)

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[templates]"
comfyui-remote serve
```

Open **http://127.0.0.1:8188**:

* **Automatic Guided Setup (Recommended):** If any configuration is missing (API key, Network Volume, S3 keys, Serverless endpoint, or initial node sync), ComfyUI Remote automatically opens a step-by-step **Setup Wizard** directly inside ComfyUI. You can select existing resources or create new Network Volumes and Serverless endpoints using live datacenters, storage tiers, and GPU pools pulled from RunPod REST API v2. Settings are saved atomically to `.env` (`0600`) and hot-reloaded with no server restart.
* **Manual Setup:** Copy `.env.example` to `.env`, fill in your RunPod credentials (`RUNPOD_API_KEY`, `RUNPOD_ENDPOINT_ID`, `RUNPOD_S3_ACCESS_KEY`, `RUNPOD_S3_SECRET_KEY`, `RUNPOD_VOLUME_ID`, `RUNPOD_VOLUME_REGION`), and launch `comfyui-remote serve`. When all 5 checks pass, no setup dialog appears—only a green **RunPod Ready** status pill in the bottom-right corner.

### 4. Verify & Run Initial Introspection

Check connectivity to both your Network Volume S3 API and RunPod Serverless endpoint:
```bash
comfyui-remote doctor
```

Run a one-time **introspection** job to extract your worker's full `/object_info` (including baked custom nodes) and custom node frontend JS extensions onto `/runpod-volume/_meta/`:
```bash
comfyui-remote introspect
```
*(You only need to re-run `comfyui-remote introspect` when you rebuild the worker image with new/updated custom nodes. Adding new models to the Network Volume is picked up automatically via S3 without waking a GPU!)*

### 5. Launch the Local Web UI

```bash
comfyui-remote serve
```

Open **http://127.0.0.1:8188** in your browser.

---

## CLI Reference

| Command | Description | Wakes GPU? |
|---|---|---|
| `comfyui-remote serve [--host 127.0.0.1] [--port 8188]` | Start the local ComfyUI web interface & proxy | No |
| `comfyui-remote sync` | Pull `_meta/` bundle & refresh live model listings via S3 | No |
| `comfyui-remote models [folder]` | List models on your Network Volume (e.g. `checkpoints`, `loras`) | No |
| `comfyui-remote doctor` | Validate local config, S3 volume access, and RunPod endpoint health | No |
| `comfyui-remote introspect [--timeout 180]` | Run a worker introspection job to rebuild `_meta/` after custom node updates | Yes (once) |
| `comfyui-remote nodes list` | List installed custom node packs on the Network Volume | No |
| `comfyui-remote nodes install <pack-or-git-url>` | Install a Registry pack or git repo onto `/runpod-volume/runtime/` | Yes |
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
2. **Opt-in Silent Auto-Install on Queue:** Set `COMFY_REMOTE_AUTO_INSTALL_MISSING_NODES=true` in `.env` (or `server.auto_install_missing_nodes: true` in YAML) if you want missing custom nodes to be resolved via Comfy Registry and installed automatically whenever you hit **Queue Prompt**.
3. **Baking Favorite Nodes Into Docker:** Volume-installed nodes are instant to iterate with; once your node stack stabilizes, run `comfyui-remote nodes export -o worker/custom_nodes.txt` and rebuild `worker/Dockerfile` for faster cold starts.

You can also trigger sync/introspection or inspect health over HTTP while the server is running:
- `GET /api/remote/status`
- `POST /api/remote/sync`
- `POST /api/remote/introspect`

---

## Optional YAML Configuration (`--config`)

For custom node model dropdown overrides or multiple profiles, pass `--config my-profile.yaml`:

```yaml
runpod:
  endpoint_id: "your-endpoint-id"
  stream_poll_interval: 0.5
  job_timeout_seconds: 600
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

The test suite covers:
- Configuration loading & S3 endpoint derivation (`tests/test_config.py`)
- S3 pagination, error handling, & local volume storage (`tests/test_storage.py`)
- Live model patching (V1/V3 schemas) & tar-slip extension bundle protection (`tests/test_metadata_sync.py`)
- User data, settings, workflows, path traversal & XSS defenses (`tests/test_user_data.py`)
- Image/mask uploads, deduplication, S3 cache-miss `/view`, preview transcoding & channels (`tests/test_media.py`)
- Persistent local history & `/api/jobs` filtering/sorting/pagination (`tests/test_state_and_jobs.py`)
- RunPod HTTP client retries, auth errors & cancellation (`tests/test_runpod_client.py`)
- Serverless `worker/handler.py` streaming, binary previews, timeout interrupts & introspection (`tests/test_worker_handler.py`)
- End-to-end integration with real `comfyui-frontend-package`, WebSockets, live previews, output sync, restart persistence, cancellation, validation errors & CSRF protection (`tests/test_e2e_server.py`)
- Custom node Manager v4 UI routes, live WS install logs, multi-worker revision hot-restarts, requirements filtering & opt-in auto-install (`tests/test_node_manager.py`)
- 5-step Setup Checklist, RunPod Management API v2 dynamic catalog/provisioning, `.env` `0600` persistence, live hot-reconfigure & `setup_wizard.js` extension (`tests/test_setup_wizard.py`)
- CLI commands (`tests/test_cli.py`)
