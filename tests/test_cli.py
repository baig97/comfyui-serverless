"""Tests for the `comfyui-remote` CLI commands (`sync`, `models`, `doctor`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from comfyui_remote.cli import main
from tests.conftest import seed_sample_volume


def test_cli_sync_and_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    vol = tmp_path / "volume"
    seed_sample_volume(vol)
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        f"""
volume:
  local_volume_root: "{vol}"
server:
  data_dir: "{tmp_path / 'data'}"
""",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_sync:
        main(["--config", str(cfg_file), "sync"])
    assert exc_sync.value.code == 0
    sync_out = json.loads(capsys.readouterr().out)
    assert sync_out["model_counts"]["checkpoints"] == 2
    assert sync_out["model_counts"]["loras"] == 1

    with pytest.raises(SystemExit) as exc_models:
        main(["--config", str(cfg_file), "models", "checkpoints"])
    assert exc_models.value.code == 0
    models_out = json.loads(capsys.readouterr().out)
    assert models_out["checkpoints"] == ["flux1-dev.safetensors", "sdxl/juggernaut_v9.safetensors"]


def test_cli_doctor_reports_unconfigured_runpod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
    monkeypatch.delenv("RUNPOD_ENDPOINT_ID", raising=False)

    vol = tmp_path / "volume"
    vol.mkdir()
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        f"""
volume:
  local_volume_root: "{vol}"
server:
  data_dir: "{tmp_path / 'data'}"
""",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_doc:
        main(["--config", str(cfg_file), "doctor"])
    # Returns non-zero because RunPod endpoint is not configured
    assert exc_doc.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["assets_enabled"] is False
    assert report["storage"]["ok"] is True
    assert report["runpod"]["ok"] is False
