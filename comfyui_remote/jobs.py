"""ComfyUI `/api/jobs` normalization, filtering, sorting, and pagination helpers.

Aligned with ComfyUI's `comfy_execution/jobs.py` contract.
"""

from __future__ import annotations

import uuid
from typing import Any

PREVIEWABLE_MEDIA_TYPES = frozenset({"images", "video", "audio", "3d", "text"})
THREE_D_EXTENSIONS = frozenset({".obj", ".fbx", ".gltf", ".glb", ".usdz"})
TEXT_EXTENSIONS = frozenset({".txt", ".md", ".json"})
TEXT_PREVIEW_MAX_LENGTH = 1024


class JobStatus:
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    ALL = [PENDING, IN_PROGRESS, COMPLETED, FAILED, CANCELLED]


def validate_job_id(value: Any) -> str:
    """Validate canonical lowercase hyphenated UUID string."""
    if not isinstance(value, str):
        raise ValueError(f"job id must be a string, got {type(value).__name__}")
    if str(uuid.UUID(value)) != value:
        raise ValueError("job id must be a UUID in canonical lowercase hyphenated form")
    return value


def _prune_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _extract_job_metadata(extra_data: dict[str, Any]) -> tuple[int | None, str | None]:
    create_time = extra_data.get("create_time")
    extra_pnginfo = extra_data.get("extra_pnginfo")
    workflow_id = None
    if isinstance(extra_pnginfo, dict):
        workflow = extra_pnginfo.get("workflow")
        if isinstance(workflow, dict):
            workflow_id = workflow.get("id")
    return create_time, workflow_id


def _is_previewable(media_type: str, item: dict[str, Any]) -> bool:
    if media_type in PREVIEWABLE_MEDIA_TYPES:
        return True
    fmt = str(item.get("format", ""))
    if fmt.startswith("video/") or fmt.startswith("audio/"):
        return True
    filename = str(item.get("filename", "")).lower()
    return any(filename.endswith(ext) for ext in THREE_D_EXTENSIONS | TEXT_EXTENSIONS)


def _is_text_preview(media_type: str, item: dict[str, Any]) -> bool:
    if media_type == "text":
        return True
    filename = str(item.get("filename", "")).lower()
    return any(filename.endswith(ext) for ext in TEXT_EXTENSIONS)


def get_outputs_summary(outputs: dict[str, Any]) -> tuple[int, int, dict[str, Any] | None]:
    """Return (outputs_count, previewable_outputs_count, preview_output)."""
    count = 0
    previewable_count = 0
    preview_output: dict[str, Any] | None = None
    fallback_preview: dict[str, Any] | None = None
    text_file_fallback: dict[str, Any] | None = None
    text_fallback: dict[str, Any] | None = None

    for node_id, node_outputs in outputs.items():
        if not isinstance(node_outputs, dict):
            continue
        for media_type, items in node_outputs.items():
            if media_type == "animated" or not isinstance(items, list):
                continue
            for item in items:
                if item is None:
                    continue
                if isinstance(item, str):
                    if any(item.lower().endswith(ext) for ext in THREE_D_EXTENSIONS):
                        item = {"filename": item, "type": "output", "subfolder": "", "mediaType": "3d"}
                    elif media_type == "text":
                        previewable_count += 1
                        if text_fallback is None:
                            text_fallback = {
                                "mediaType": "text",
                                "nodeId": node_id,
                                "content": item[:TEXT_PREVIEW_MAX_LENGTH],
                            }
                        continue
                    else:
                        continue
                if not isinstance(item, dict):
                    continue
                count += 1
                if _is_previewable(media_type, item):
                    previewable_count += 1
                    candidate = {**item, "mediaType": item.get("mediaType", media_type), "nodeId": node_id}
                    if _is_text_preview(media_type, item):
                        if text_file_fallback is None:
                            text_file_fallback = candidate
                    elif item.get("type") == "output":
                        if preview_output is None:
                            preview_output = candidate
                    elif fallback_preview is None:
                        fallback_preview = candidate

    chosen = preview_output or fallback_preview or text_file_fallback or text_fallback
    return count, previewable_count, chosen


def normalize_queue_item(item: tuple[Any, ...], status: str) -> dict[str, Any]:
    priority, prompt_id, _, extra_data, _ = item[:5]
    create_time, workflow_id = _extract_job_metadata(extra_data or {})
    return _prune_dict(
        {
            "id": prompt_id,
            "status": status,
            "priority": priority,
            "create_time": create_time,
            "outputs_count": 0,
            "previewable_outputs_count": 0,
            "workflow_id": workflow_id,
        }
    )


def normalize_history_item(
    prompt_id: str, history_item: dict[str, Any], include_outputs: bool = False
) -> dict[str, Any]:
    prompt_tuple = history_item["prompt"]
    priority, _, prompt, extra_data, _ = prompt_tuple[:5]
    create_time, workflow_id = _extract_job_metadata(extra_data or {})

    status_info = history_item.get("status") or {}
    status_str = status_info.get("status_str")
    outputs = history_item.get("outputs") or {}
    outputs_count, previewable_count, preview_output = get_outputs_summary(outputs)

    execution_error = None
    execution_start_time = None
    execution_end_time = None
    was_interrupted = False

    for entry in status_info.get("messages") or []:
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            ev_name, ev_data = entry[0], entry[1]
            if isinstance(ev_data, dict):
                if ev_name == "execution_start":
                    execution_start_time = ev_data.get("timestamp")
                elif ev_name in ("execution_success", "execution_error", "execution_interrupted"):
                    execution_end_time = ev_data.get("timestamp")
                    if ev_name == "execution_error":
                        execution_error = ev_data
                    elif ev_name == "execution_interrupted":
                        was_interrupted = True

    if status_str == "success":
        status = JobStatus.COMPLETED
    elif status_str == "error":
        status = JobStatus.CANCELLED if was_interrupted else JobStatus.FAILED
    else:
        status = JobStatus.COMPLETED

    job = _prune_dict(
        {
            "id": prompt_id,
            "status": status,
            "priority": priority,
            "create_time": create_time,
            "execution_start_time": execution_start_time,
            "execution_end_time": execution_end_time,
            "execution_error": execution_error,
            "outputs_count": outputs_count,
            "previewable_outputs_count": previewable_count,
            "preview_output": preview_output,
            "workflow_id": workflow_id,
        }
    )

    if include_outputs:
        job["outputs"] = outputs
        job["execution_status"] = status_info
        job["execution_meta"] = history_item.get("meta") or {}
        job["workflow"] = {"prompt": prompt, "extra_data": extra_data}

    return job


def get_all_jobs(
    running: list[tuple[Any, ...]],
    queued: list[tuple[Any, ...]],
    history: dict[str, dict[str, Any]],
    status_filter: list[str] | None = None,
    workflow_id: str | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    limit: int | None = None,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    jobs: list[dict[str, Any]] = []
    seen: set[str] = set()

    for item in running:
        j = normalize_queue_item(item, JobStatus.IN_PROGRESS)
        jobs.append(j)
        seen.add(j["id"])

    for item in queued:
        pid = item[1]
        if pid not in seen:
            j = normalize_queue_item(item, JobStatus.PENDING)
            jobs.append(j)
            seen.add(pid)

    for pid, hist in history.items():
        if pid not in seen:
            jobs.append(normalize_history_item(pid, hist, include_outputs=False))
            seen.add(pid)

    if status_filter:
        allowed = set(status_filter)
        jobs = [j for j in jobs if j.get("status") in allowed]

    if workflow_id:
        jobs = [j for j in jobs if j.get("workflow_id") == workflow_id]

    def _sort_key(job: dict[str, Any]) -> float:
        if sort_by == "execution_duration":
            start = job.get("execution_start_time")
            end = job.get("execution_end_time")
            if start is not None and end is not None:
                return float(end - start)
            return -1.0
        return float(job.get("create_time") or 0)

    jobs.sort(key=_sort_key, reverse=(sort_order == "desc"))
    total = len(jobs)
    sliced = jobs[offset:]
    if limit is not None:
        sliced = sliced[:limit]
    return sliced, total


def get_job_by_id(
    job_id: str,
    running: list[tuple[Any, ...]],
    queued: list[tuple[Any, ...]],
    history: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    for item in running:
        if item[1] == job_id:
            return normalize_queue_item(item, JobStatus.IN_PROGRESS)
    for item in queued:
        if item[1] == job_id:
            return normalize_queue_item(item, JobStatus.PENDING)
    if job_id in history:
        return normalize_history_item(job_id, history[job_id], include_outputs=True)
    return None
