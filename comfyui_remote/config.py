"""Typed configuration loader for ComfyUI Remote.

Supports loading from:
1. Environment variables (and optional `.env` file)
2. Optional YAML config file (`comfyui-remote.yaml`)
3. Programmatic / CLI overrides
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator


# Standard ComfyUI model folder names and supported extensions, aligned with
# ComfyUI's `folder_paths.py`.
SUPPORTED_PT_EXTENSIONS: frozenset[str] = frozenset(
    {".ckpt", ".pt", ".pt2", ".bin", ".pth", ".safetensors", ".pkl", ".sft", ".gguf", ".onnx"}
)

DEFAULT_MODEL_FOLDERS: dict[str, tuple[list[str], frozenset[str]]] = {
    "checkpoints": (["checkpoints"], SUPPORTED_PT_EXTENSIONS),
    "configs": (["configs"], frozenset({".yaml"})),
    "loras": (["loras"], SUPPORTED_PT_EXTENSIONS),
    "vae": (["vae"], SUPPORTED_PT_EXTENSIONS),
    "text_encoders": (["text_encoders", "clip"], SUPPORTED_PT_EXTENSIONS),
    "diffusion_models": (["unet", "diffusion_models"], SUPPORTED_PT_EXTENSIONS),
    "clip_vision": (["clip_vision"], SUPPORTED_PT_EXTENSIONS),
    "style_models": (["style_models"], SUPPORTED_PT_EXTENSIONS),
    "embeddings": (["embeddings"], SUPPORTED_PT_EXTENSIONS),
    "diffusers": (["diffusers"], frozenset()),
    "vae_approx": (["vae_approx"], SUPPORTED_PT_EXTENSIONS),
    "controlnet": (["controlnet", "t2i_adapter"], SUPPORTED_PT_EXTENSIONS),
    "gligen": (["gligen"], SUPPORTED_PT_EXTENSIONS),
    "upscale_models": (["upscale_models"], SUPPORTED_PT_EXTENSIONS),
    "latent_upscale_models": (["latent_upscale_models"], SUPPORTED_PT_EXTENSIONS),
    "hypernetworks": (["hypernetworks"], SUPPORTED_PT_EXTENSIONS),
    "photomaker": (["photomaker"], SUPPORTED_PT_EXTENSIONS),
    "classifiers": (["classifiers"], frozenset()),
    "model_patches": (["model_patches"], SUPPORTED_PT_EXTENSIONS),
    "audio_encoders": (["audio_encoders"], SUPPORTED_PT_EXTENSIONS),
    "background_removal": (["background_removal"], SUPPORTED_PT_EXTENSIONS),
    "frame_interpolation": (["frame_interpolation"], SUPPORTED_PT_EXTENSIONS),
    "geometry_estimation": (["geometry_estimation"], SUPPORTED_PT_EXTENSIONS),
    "optical_flow": (["optical_flow"], SUPPORTED_PT_EXTENSIONS),
    "detection": (["detection"], SUPPORTED_PT_EXTENSIONS),
}

LEGACY_FOLDER_MAP: dict[str, str] = {
    "unet": "diffusion_models",
    "clip": "text_encoders",
}


def map_legacy_folder(folder_name: str) -> str:
    return LEGACY_FOLDER_MAP.get(folder_name, folder_name)


DEFAULT_WORKER_IMAGE: str = "ghcr.io/baig97/comfyui-remote-worker:latest"
DEFAULT_VOLUME_REGION: str = "eu-ro-1"
DEFAULT_GPU_POOLS: tuple[str, ...] = ("ADA_24", "AMPERE_24", "ADA_32_PRO")


class RunPodConfig(BaseModel):
    api_key: str = Field(default="", description="RunPod Serverless API key")
    endpoint_id: str = Field(default="", description="RunPod Serverless Endpoint ID")
    api_base_url: str = Field(
        default="https://api.runpod.ai/v2",
        description="RunPod Serverless inference API v2 base URL",
    )
    control_api_base_url: str = Field(
        default="https://api.runpod.io/v2",
        description="RunPod Management REST API v2 base URL (catalog, volumes, endpoints)",
    )
    default_worker_image: str = Field(
        default=DEFAULT_WORKER_IMAGE,
        description="Default Docker image suggested when creating a Serverless endpoint in the setup wizard",
    )
    request_timeout_seconds: float = Field(default=30.0, gt=0)
    stream_poll_interval: float = Field(default=0.5, gt=0.05)
    job_timeout_seconds: float = Field(default=1200.0, gt=0)
    queue_timeout_seconds: float = Field(default=600.0, gt=0)
    max_retries: int = Field(default=3, ge=0)
    retry_backoff_seconds: float = Field(default=1.0, gt=0)

    @field_validator("api_base_url", "control_api_base_url")
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.endpoint_id)

    @property
    def endpoint_url(self) -> str:
        return f"{self.api_base_url}/{self.endpoint_id}"


class VolumeS3Config(BaseModel):
    access_key: str = Field(default="", description="RunPod Network Volume S3 Access Key")
    secret_key: str = Field(default="", description="RunPod Network Volume S3 Secret Key")
    volume_id: str = Field(default="", description="RunPod Network Volume ID (used as S3 bucket)")
    volume_name: str = Field(
        default="",
        description="Optional human-readable RunPod Network Volume name (matched if volume_id is absent)",
    )
    region: str = Field(default="eu-ro-1", description="RunPod datacenter region (e.g., eu-ro-1, us-il-1)")
    endpoint_url: str = Field(
        default="",
        description="Explicit S3 endpoint URL override; defaults to https://s3api-<region>.runpod.io",
    )
    models_prefix: str = Field(default="models")
    input_prefix: str = Field(default="input")
    output_prefix: str = Field(default="output")
    meta_prefix: str = Field(default="_meta")
    local_volume_root: str = Field(
        default="",
        description="Optional local directory path to use as storage backend instead of S3 (useful for local testing).",
    )

    @model_validator(mode="after")
    def derive_endpoint_url(self) -> "VolumeS3Config":
        if not self.endpoint_url and self.region:
            self.endpoint_url = f"https://s3api-{self.region.lower()}.runpod.io"
        self.endpoint_url = self.endpoint_url.rstrip("/")
        for attr in ("models_prefix", "input_prefix", "output_prefix", "meta_prefix"):
            setattr(self, attr, getattr(self, attr).strip("/"))
        return self

    @property
    def is_s3_configured(self) -> bool:
        return bool(self.access_key and self.secret_key and self.volume_id and self.endpoint_url)

    @property
    def is_configured(self) -> bool:
        return bool(self.local_volume_root) or self.is_s3_configured


class ServerConfig(BaseModel):
    host: str = Field(default="127.0.0.1")
    port: int = Field(default=8188, ge=1, le=65535)
    data_dir: Path = Field(default=Path("./.comfyui_remote_data"))
    env_file_path: Path = Field(default=Path("./.env"))
    cors_origin: str | None = Field(default=None)
    max_upload_mb: int = Field(default=100, ge=1)
    model_cache_ttl: float = Field(default=60.0, ge=0.0)
    max_concurrent_jobs: int = Field(default=4, ge=1)
    frontend_root: str | None = Field(default=None)
    log_level: str = Field(default="INFO")
    auto_sync_on_startup: bool = Field(default=True)
    # Custom node Manager v4 & auto-install settings
    enable_manager: bool = Field(default=True)
    auto_install_missing_nodes: bool = Field(
        default=False,
        description="Opt-in: automatically resolve & install missing custom nodes on RunPod when queueing a prompt.",
    )
    allow_git_url_installs: bool = Field(
        default=True,
        description="Allow installing custom nodes from raw git URLs via Manager UI / CLI.",
    )
    node_install_timeout_seconds: float = Field(default=600.0, gt=0)
    model_download_timeout_seconds: float = Field(default=1800.0, gt=0)
    hf_token: str = Field(
        default="",
        description="Optional Hugging Face token for gated model downloads (forwarded only to huggingface.co).",
    )
    civitai_api_key: str = Field(
        default="",
        description="Optional CivitAI API key for gated/authenticated model downloads (forwarded only to civitai.com).",
    )
    comfy_registry_url: str = Field(default="https://api.comfy.org")
    # Optional explicit mapping: {"MyCustomNodeClass": "my-registry-pack-id"}
    node_class_overrides: dict[str, str] = Field(default_factory=dict)
    # Optional extra mapping: {"CustomNodeClass.param_name": "loras"}
    model_input_overrides: dict[str, str] = Field(default_factory=dict)
    # Local development custom-node folders offered for upload & install on RunPod
    local_extensions_dirs: list[Path] = Field(
        default_factory=lambda: [Path("./local_extensions")]
    )

    @field_validator("data_dir", "env_file_path", mode="before")
    @classmethod
    def coerce_path(cls, v: Any) -> Path:
        return Path(v).expanduser().resolve()

    @field_validator("local_extensions_dirs", mode="before")
    @classmethod
    def coerce_path_list(cls, v: Any) -> list[Path]:
        if v is None or v == "":
            return [Path("./local_extensions").expanduser().resolve()]
        if isinstance(v, (str, Path)):
            parts = [p.strip() for p in str(v).split(os.pathsep) if p.strip()]
            return [Path(p).expanduser().resolve() for p in parts] if parts else [Path("./local_extensions").expanduser().resolve()]
        return [Path(p).expanduser().resolve() for p in v if str(p).strip()]

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def user_dir(self) -> Path:
        return self.data_dir / "user"

    @property
    def input_dir(self) -> Path:
        return self.data_dir / "input"

    @property
    def output_dir(self) -> Path:
        return self.data_dir / "output"

    @property
    def temp_dir(self) -> Path:
        return self.data_dir / "temp"

    @property
    def meta_dir(self) -> Path:
        return self.data_dir / "meta"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    def ensure_directories(self) -> None:
        for d in (
            self.data_dir,
            self.user_dir,
            self.input_dir,
            self.output_dir,
            self.temp_dir,
            self.meta_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


class RemoteConfig(BaseModel):
    runpod: RunPodConfig = Field(default_factory=RunPodConfig)
    volume: VolumeS3Config = Field(default_factory=VolumeS3Config)
    server: ServerConfig = Field(default_factory=ServerConfig)


def _env_str(key: str, default: str = "") -> str:
    val = os.environ.get(key)
    return val.strip() if val is not None else default


def _env_float(key: str, default: float) -> float:
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _env_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def load_config(
    config_file: str | Path | None = None,
    env_file: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> RemoteConfig:
    """Load configuration from `.env`, optional YAML file, env vars, and overrides."""
    if env_file:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        cwd_env = Path.cwd() / ".env"
        if cwd_env.is_file():
            load_dotenv(dotenv_path=cwd_env, override=False)

    yaml_data: dict[str, Any] = {}
    if config_file:
        cfg_path = Path(config_file)
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Config file not found: {cfg_path}")
        with cfg_path.open("r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
            if not isinstance(loaded, dict):
                raise ValueError(f"Config file must contain a YAML mapping: {cfg_path}")
            yaml_data = loaded

    rp_yaml = yaml_data.get("runpod", {}) or {}
    vol_yaml = yaml_data.get("volume", {}) or {}
    srv_yaml = yaml_data.get("server", {}) or {}

    runpod_cfg = {
        "api_key": _env_str("RUNPOD_API_KEY", rp_yaml.get("api_key", "")),
        "endpoint_id": _env_str("RUNPOD_ENDPOINT_ID", rp_yaml.get("endpoint_id", "")),
        "api_base_url": _env_str(
            "RUNPOD_API_BASE_URL", rp_yaml.get("api_base_url", "https://api.runpod.ai/v2")
        ),
        "control_api_base_url": _env_str(
            "RUNPOD_CONTROL_API_BASE_URL",
            rp_yaml.get("control_api_base_url", "https://api.runpod.io/v2"),
        ),
        "default_worker_image": _env_str(
            "RUNPOD_WORKER_IMAGE", rp_yaml.get("default_worker_image", DEFAULT_WORKER_IMAGE)
        )
        or DEFAULT_WORKER_IMAGE,
        "request_timeout_seconds": _env_float(
            "COMFY_REMOTE_REQUEST_TIMEOUT", rp_yaml.get("request_timeout_seconds", 30.0)
        ),
        "stream_poll_interval": _env_float(
            "COMFY_REMOTE_STREAM_POLL_INTERVAL", rp_yaml.get("stream_poll_interval", 0.5)
        ),
        "job_timeout_seconds": _env_float(
            "COMFY_REMOTE_JOB_TIMEOUT_SECONDS", rp_yaml.get("job_timeout_seconds", 1200.0)
        ),
        "queue_timeout_seconds": _env_float(
            "COMFY_REMOTE_QUEUE_TIMEOUT_SECONDS", rp_yaml.get("queue_timeout_seconds", 600.0)
        ),
        "max_retries": _env_int("COMFY_REMOTE_MAX_RETRIES", rp_yaml.get("max_retries", 3)),
        "retry_backoff_seconds": _env_float(
            "COMFY_REMOTE_RETRY_BACKOFF", rp_yaml.get("retry_backoff_seconds", 1.0)
        ),
    }

    volume_cfg = {
        "access_key": _env_str("RUNPOD_S3_ACCESS_KEY", vol_yaml.get("access_key", "")),
        "secret_key": _env_str("RUNPOD_S3_SECRET_KEY", vol_yaml.get("secret_key", "")),
        "volume_id": _env_str("RUNPOD_VOLUME_ID", vol_yaml.get("volume_id", "")),
        "volume_name": _env_str("RUNPOD_VOLUME_NAME", vol_yaml.get("volume_name", "")),
        "region": _env_str("RUNPOD_VOLUME_REGION", vol_yaml.get("region", "eu-ro-1")),
        "endpoint_url": _env_str("RUNPOD_S3_ENDPOINT_URL", vol_yaml.get("endpoint_url", "")),
        "models_prefix": _env_str("VOLUME_MODELS_PREFIX", vol_yaml.get("models_prefix", "models")),
        "input_prefix": _env_str("VOLUME_INPUT_PREFIX", vol_yaml.get("input_prefix", "input")),
        "output_prefix": _env_str("VOLUME_OUTPUT_PREFIX", vol_yaml.get("output_prefix", "output")),
        "meta_prefix": _env_str("VOLUME_META_PREFIX", vol_yaml.get("meta_prefix", "_meta")),
        "local_volume_root": _env_str(
            "COMFY_REMOTE_LOCAL_VOLUME_ROOT", vol_yaml.get("local_volume_root", "")
        ),
    }

    cors_raw = os.environ.get("COMFY_REMOTE_CORS_ORIGIN")
    cors_val = cors_raw.strip() if cors_raw is not None and cors_raw.strip() else srv_yaml.get("cors_origin")
    frontend_raw = os.environ.get("COMFY_REMOTE_FRONTEND_ROOT")
    frontend_val = (
        frontend_raw.strip()
        if frontend_raw is not None and frontend_raw.strip()
        else srv_yaml.get("frontend_root")
    )

    resolved_env_file = (
        str(Path(env_file))
        if env_file
        else _env_str("COMFY_REMOTE_ENV_FILE", str(srv_yaml.get("env_file_path", "./.env")))
    )
    server_cfg = {
        "host": _env_str("COMFY_REMOTE_HOST", srv_yaml.get("host", "127.0.0.1")),
        "port": _env_int("COMFY_REMOTE_PORT", srv_yaml.get("port", 8188)),
        "data_dir": _env_str(
            "COMFY_REMOTE_DATA_DIR", str(srv_yaml.get("data_dir", "./.comfyui_remote_data"))
        ),
        "env_file_path": resolved_env_file,
        "cors_origin": cors_val,
        "max_upload_mb": _env_int("COMFY_REMOTE_MAX_UPLOAD_MB", srv_yaml.get("max_upload_mb", 100)),
        "model_cache_ttl": _env_float(
            "COMFY_REMOTE_MODEL_CACHE_TTL", srv_yaml.get("model_cache_ttl", 60.0)
        ),
        "max_concurrent_jobs": _env_int(
            "COMFY_REMOTE_MAX_CONCURRENT_JOBS", srv_yaml.get("max_concurrent_jobs", 4)
        ),
        "frontend_root": frontend_val,
        "log_level": _env_str("COMFY_REMOTE_LOG_LEVEL", srv_yaml.get("log_level", "INFO")).upper(),
        "auto_sync_on_startup": _env_bool(
            "COMFY_REMOTE_AUTO_SYNC", srv_yaml.get("auto_sync_on_startup", True)
        ),
        "enable_manager": _env_bool(
            "COMFY_REMOTE_ENABLE_MANAGER", srv_yaml.get("enable_manager", True)
        ),
        "auto_install_missing_nodes": _env_bool(
            "COMFY_REMOTE_AUTO_INSTALL_MISSING_NODES",
            srv_yaml.get("auto_install_missing_nodes", False),
        ),
        "allow_git_url_installs": _env_bool(
            "COMFY_REMOTE_ALLOW_GIT_URL_INSTALLS",
            srv_yaml.get("allow_git_url_installs", True),
        ),
        "node_install_timeout_seconds": _env_float(
            "COMFY_REMOTE_NODE_INSTALL_TIMEOUT",
            srv_yaml.get("node_install_timeout_seconds", 600.0),
        ),
        "model_download_timeout_seconds": _env_float(
            "COMFY_REMOTE_MODEL_DOWNLOAD_TIMEOUT",
            srv_yaml.get("model_download_timeout_seconds", 1800.0),
        ),
        "hf_token": _env_str("HF_TOKEN", str(srv_yaml.get("hf_token", ""))),
        "civitai_api_key": _env_str(
            "CIVITAI_API_KEY", str(srv_yaml.get("civitai_api_key", ""))
        ),
        "comfy_registry_url": _env_str(
            "COMFY_REMOTE_REGISTRY_URL",
            srv_yaml.get("comfy_registry_url", "https://api.comfy.org"),
        ).rstrip("/"),
        "node_class_overrides": dict(srv_yaml.get("node_class_overrides", {}) or {}),
        "model_input_overrides": dict(srv_yaml.get("model_input_overrides", {}) or {}),
        "local_extensions_dirs": (
            _env_str("COMFY_REMOTE_LOCAL_EXTENSIONS_DIR", "")
            or srv_yaml.get("local_extensions_dirs", ["./local_extensions"])
        ),
    }

    merged = {"runpod": runpod_cfg, "volume": volume_cfg, "server": server_cfg}
    if overrides:
        for section, values in overrides.items():
            if isinstance(values, dict) and section in merged:
                for k, v in values.items():
                    if v is not None:
                        merged[section][k] = v
            elif values is not None:
                merged[section] = values

    return RemoteConfig.model_validate(merged)
