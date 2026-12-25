"""Tests for persistent HistoryStore and /api/jobs normalization, filtering, and sorting."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from comfyui_remote.jobs import JobStatus, get_all_jobs, get_job_by_id, validate_job_id
from comfyui_remote.state_store import HistoryStore


def _sample_history_entry(
    prompt_id: str,
    create_time: int,
    start_ts: int,
    end_ts: int,
    status_str: str = "success",
    terminal_event: str = "execution_success",
    workflow_id: str = "wf-1",
    filename: str = "out.png",
) -> dict:
    return {
        "prompt": [
            0,
            prompt_id,
            {"9": {"class_type": "SaveImage", "inputs": {}}},
            {"create_time": create_time, "extra_pnginfo": {"workflow": {"id": workflow_id}}},
            ["9"],
        ],
        "outputs": {
            "9": {"images": [{"filename": filename, "subfolder": "", "type": "output"}]}
        }
        if status_str == "success"
        else {},
        "status": {
            "status_str": status_str,
            "completed": status_str == "success",
            "messages": [
                ["execution_start", {"prompt_id": prompt_id, "timestamp": start_ts}],
                [terminal_event, {"prompt_id": prompt_id, "timestamp": end_ts}],
            ],
        },
        "meta": {},
    }


def test_history_store_persists_across_restart_and_prunes(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    store = HistoryStore(db_path, max_items=3)

    ids = [str(uuid.uuid4()) for _ in range(4)]
    for idx, pid in enumerate(ids):
        store.save(pid, _sample_history_entry(pid, 1000 + idx, 1010, 1050))
    store.close()

    # Reopen from disk to verify persistence and pruning (max_items=3 -> oldest dropped)
    reopened = HistoryStore(db_path, max_items=3)
    all_hist = reopened.get()
    assert list(all_hist.keys()) == ids[1:]

    # Single lookup, slicing, delete, clear
    assert ids[2] in reopened.get(prompt_id=ids[2])
    assert len(reopened.get(max_items=2)) == 2
    assert reopened.delete(ids[2]) is True
    assert reopened.get(prompt_id=ids[2]) == {}

    reopened.clear()
    assert reopened.get() == {}
    reopened.close()


def test_jobs_normalization_filtering_sorting_and_pagination() -> None:
    id_completed = str(uuid.uuid4())
    id_failed = str(uuid.uuid4())
    id_cancelled = str(uuid.uuid4())
    id_running = str(uuid.uuid4())
    id_pending = str(uuid.uuid4())

    history = {
        id_completed: _sample_history_entry(id_completed, 1000, 1100, 1600, "success", "execution_success", "wf-a", "a.png"),
        id_failed: _sample_history_entry(id_failed, 2000, 2100, 2200, "error", "execution_error", "wf-b"),
        id_cancelled: _sample_history_entry(id_cancelled, 3000, 3100, 3150, "error", "execution_interrupted", "wf-a"),
    }
    running = [
        (0, id_running, {}, {"create_time": 4000, "extra_pnginfo": {"workflow": {"id": "wf-a"}}}, ["9"])
    ]
    queued = [
        (1, id_pending, {}, {"create_time": 5000, "extra_pnginfo": {"workflow": {"id": "wf-b"}}}, ["9"])
    ]

    jobs, total = get_all_jobs(running, queued, history, sort_by="created_at", sort_order="desc")
    assert total == 5
    assert [j["id"] for j in jobs] == [id_pending, id_running, id_cancelled, id_failed, id_completed]
    assert {j["id"]: j["status"] for j in jobs} == {
        id_pending: JobStatus.PENDING,
        id_running: JobStatus.IN_PROGRESS,
        id_cancelled: JobStatus.CANCELLED,
        id_failed: JobStatus.FAILED,
        id_completed: JobStatus.COMPLETED,
    }

    # Filter by status and workflow_id
    wf_a_jobs, wf_a_total = get_all_jobs(running, queued, history, workflow_id="wf-a")
    assert wf_a_total == 3
    assert all(j["workflow_id"] == "wf-a" for j in wf_a_jobs)

    failed_only, _ = get_all_jobs(running, queued, history, status_filter=["failed", "cancelled"])
    assert {j["id"] for j in failed_only} == {id_failed, id_cancelled}

    # Sort by execution_duration desc: id_completed (500ms) > id_failed (100ms) > id_cancelled (50ms)
    by_dur, _ = get_all_jobs([], [], history, sort_by="execution_duration", sort_order="desc")
    assert [j["id"] for j in by_dur] == [id_completed, id_failed, id_cancelled]

    # Single job detail includes outputs & workflow
    detail = get_job_by_id(id_completed, running, queued, history)
    assert detail is not None
    assert detail["preview_output"]["filename"] == "a.png"
    assert "outputs" in detail
    assert "workflow" in detail


def test_validate_job_id() -> None:
    valid = str(uuid.uuid4())
    assert validate_job_id(valid) == valid
    with pytest.raises(ValueError):
        validate_job_id(valid.upper())
    with pytest.raises(ValueError):
        validate_job_id("not-a-uuid")
