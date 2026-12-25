"""Tests for configuration loading, env vars, YAML, and S3 endpoint derivation."""

from __future__ import annotations

from pathlib import Path

import pytest

from comfyui_remote.config import load_config


def test_default_config_derives_s3_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for key in (
        "RUNPOD_API_KEY",
        "RUNPOD_ENDPOINT_ID",
        "RUNPOD_S3_ACCESS_KEY",
        "RUNPOD_S3_SECRET_KEY",
        "RUNPOD_VOLUME_ID",
        "RUNPOD_VOLUME_REGION",
        "RUNPOD_S3_ENDPOINT_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    cfg = load_config(env_file=tmp_path / ".env.missing")
    assert cfg.runpod.is_configured is False
    assert cfg.runpod.default_worker_image == "ghcr.io/baig97/comfyui-remote-worker:latest"
    assert cfg.volume.is_configured is False
    assert cfg.volume.region == "eu-ro-1"
    assert cfg.volume.endpoint_url == "https://s3api-eu-ro-1.runpod.io"
    assert cfg.server.host == "127.0.0.1"
    assert cfg.server.port == 8188


def test_env_and_yaml_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    yaml_file = tmp_path / "config.yaml"
    yaml_file.write_text(
        """
runpod:
  api_key: yaml_key
  endpoint_id: ep_yaml
  stream_poll_interval: 0.25
volume:
  access_key: yaml_access
  secret_key: yaml_secret
  volume_id: vol_yaml
  region: us-il-1
server:
  port: 9000
  model_input_overrides:
    MyCustomLoader.weight_file: loras
""",
        encoding="utf-8",
    )

    monkeypatch.setenv("RUNPOD_API_KEY", "env_key_wins")
    monkeypatch.delenv("RUNPOD_ENDPOINT_ID", raising=False)
    monkeypatch.delenv("RUNPOD_S3_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("RUNPOD_VOLUME_REGION", raising=False)

    cfg = load_config(
        config_file=yaml_file,
        env_file=tmp_path / ".env.missing",
        overrides={"server": {"port": 9123, "data_dir": str(tmp_path / "data")}},
    )
    assert cfg.runpod.api_key == "env_key_wins"
    assert cfg.runpod.endpoint_id == "ep_yaml"
    assert cfg.runpod.is_configured is True
    assert cfg.runpod.endpoint_url == "https://api.runpod.ai/v2/ep_yaml"
    assert cfg.runpod.stream_poll_interval == 0.25

    assert cfg.volume.is_s3_configured is True
    assert cfg.volume.endpoint_url == "https://s3api-us-il-1.runpod.io"

    assert cfg.server.port == 9123
    assert cfg.server.data_dir == (tmp_path / "data").resolve()
    assert cfg.server.model_input_overrides == {"MyCustomLoader.weight_file": "loras"}


def test_missing_config_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(config_file=tmp_path / "does_not_exist.yaml")
