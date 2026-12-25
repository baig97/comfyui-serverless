"""Async RunPod Management REST API v2 client (`https://api.runpod.io/v2`).

Provides dynamic live discovery & provisioning for:
- Hardware catalog: datacenters (`GET /v2/catalog/datacenters`) & GPUs (`GET /v2/catalog/gpus`)
- Network Volumes: list (`GET /v2/network-volumes`), get, create (`POST /v2/network-volumes`)
- Serverless Endpoints: list (`GET /v2/serverless`), get, create (`POST /v2/serverless`)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any

import aiohttp

from comfyui_remote.config import RunPodConfig
from comfyui_remote.runpod_client import (
    RETRYABLE_STATUS_CODES,
    RunPodAPIError,
    RunPodAuthError,
    RunPodError,
    RunPodNotConfiguredError,
)

logger = logging.getLogger(__name__)


_AVAIL_RANK: dict[str, int] = {"HIGH": 3, "MEDIUM": 2, "LOW": 1, "NONE": 0, "UNKNOWN": 0}


def _best_availability(levels: list[str]) -> str:
    if not levels:
        return "NONE"
    return max(levels, key=lambda s: _AVAIL_RANK.get(s.upper(), 0)).upper()


def build_serverless_gpu_pools(
    gpus: list[dict[str, Any]], volume_data_center: str = ""
) -> list[dict[str, Any]]:
    """Group Serverless-eligible catalog GPUs into deduplicated Serverless GPU Pools
    annotated with exact availability inside the user's Network Volume datacenter.
    """
    vol_dc = volume_data_center.strip().upper()
    by_pool: dict[str, list[dict[str, Any]]] = {}
    for g in gpus:
        if not g.get("serverless_eligible"):
            continue
        pool = str(g.get("pool") or "").strip()
        if not pool:
            continue
        by_pool.setdefault(pool, []).append(g)

    pools: list[dict[str, Any]] = []
    for pool_id, members in by_pool.items():
        members_sorted = sorted(members, key=lambda m: m.get("name", ""))
        memory_gb = max(int(m.get("memory_gb") or 0) for m in members_sorted)
        prices = [float(m["price_per_hr"]) for m in members_sorted if m.get("price_per_hr") is not None]
        price_per_hr = min(prices) if prices else None
        price_per_sec = round(price_per_hr / 3600.0, 6) if price_per_hr is not None else None

        global_avail = _best_availability([str(m.get("availability") or "NONE") for m in members_sorted])
        compatible_gpus: list[dict[str, Any]] = []
        if vol_dc:
            for m in members_sorted:
                dc_map: dict[str, str] = m.get("dc_availability") or {}
                avail = dc_map.get(vol_dc, "NONE").upper()
                if avail and avail != "NONE":
                    compatible_gpus.append(
                        {"id": m["id"], "name": m["name"], "availability": avail}
                    )
            dc_avail = (
                _best_availability([c["availability"] for c in compatible_gpus])
                if compatible_gpus
                else "NONE"
            )
            avail_in_dc = bool(compatible_gpus)
        else:
            for m in members_sorted:
                avail = str(m.get("availability") or "NONE").upper()
                if avail != "NONE":
                    compatible_gpus.append(
                        {"id": m["id"], "name": m["name"], "availability": avail}
                    )
            dc_avail = global_avail
            avail_in_dc = global_avail != "NONE"

        compatible_gpus.sort(
            key=lambda c: (-_AVAIL_RANK.get(c["availability"], 0), c["name"])
        )

        pools.append(
            {
                "pool": pool_id,
                "memory_gb": memory_gb,
                "price_per_hr": price_per_hr,
                "price_per_sec": price_per_sec,
                "global_availability": global_avail,
                "volume_dc_availability": dc_avail,
                "available_in_volume_dc": avail_in_dc,
                "compatible_gpus": compatible_gpus,
                "all_gpus": [m["name"] for m in members_sorted],
            }
        )

    # Compatible pools first (sorted by VRAM asc, then best DC availability), then unavailable pools
    pools.sort(
        key=lambda p: (
            not p["available_in_volume_dc"],
            p["memory_gb"],
            -_AVAIL_RANK.get(p["volume_dc_availability"], 0),
            p["pool"],
        )
    )
    return pools


def _extract_list(data: Any, *candidate_keys: str) -> list[dict[str, Any]]:
    """Extract a list of dicts from either a bare JSON array or a paginated envelope."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in (*candidate_keys, "data", "items", "results"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


class RunPodControlClient:
    """Client for RunPod REST API v2 resource management & live hardware catalog."""

    def __init__(
        self,
        config: RunPodConfig,
        session: aiohttp.ClientSession | None = None,
        catalog_cache_ttl: float = 300.0,
    ) -> None:
        self.config = config
        self._external_session = session is not None
        self._session = session
        self._catalog_ttl = catalog_cache_ttl
        self._dc_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._gpu_cache: tuple[float, list[dict[str, Any]]] | None = None

    @property
    def has_api_key(self) -> bool:
        return bool(self.config.api_key)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.config.request_timeout_seconds)
            self._session = aiohttp.ClientSession(timeout=timeout)
            self._external_session = False
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._external_session and not self._session.closed:
            await self._session.close()

    def clear_cache(self) -> None:
        self._dc_cache = None
        self._gpu_cache = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        api_key: str | None = None,
        json_body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        key = api_key if api_key is not None else self.config.api_key
        if not key:
            raise RunPodNotConfiguredError("RUNPOD_API_KEY is not set.")

        base = self.config.control_api_base_url.rstrip("/")
        url = f"{base}/{path.lstrip('/')}"
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=self.config.request_timeout_seconds)

        attempts = max(1, self.config.max_retries + 1)
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                async with session.request(
                    method,
                    url,
                    headers=headers,
                    json=json_body,
                    params=params,
                    timeout=timeout,
                ) as resp:
                    raw = await resp.text()
                    try:
                        parsed: Any = json.loads(raw) if raw else {}
                    except json.JSONDecodeError:
                        parsed = {"raw": raw}

                    if resp.status in (401, 403):
                        detail = (
                            parsed.get("detail") or parsed.get("message") or parsed.get("error") or raw
                            if isinstance(parsed, dict)
                            else raw
                        )
                        raise RunPodAuthError(f"RunPod authentication failed (HTTP {resp.status}): {detail}")

                    if resp.status in RETRYABLE_STATUS_CODES and attempt < attempts - 1:
                        await asyncio.sleep(self.config.retry_backoff_seconds * (2**attempt))
                        continue

                    if resp.status >= 400:
                        detail = (
                            parsed.get("detail")
                            or parsed.get("message")
                            or parsed.get("error")
                            or parsed.get("title")
                            or raw
                            if isinstance(parsed, dict)
                            else raw
                        )
                        errors = parsed.get("errors") if isinstance(parsed, dict) else None
                        if errors:
                            detail = f"{detail} ({json.dumps(errors)})"
                        raise RunPodAPIError(
                            f"RunPod API error on {method} {path} (HTTP {resp.status}): {detail}",
                            status_code=resp.status,
                            body=parsed,
                        )
                    return parsed
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    await asyncio.sleep(self.config.retry_backoff_seconds * (2**attempt))
                    continue
                raise RunPodError(f"RunPod management API request failed ({method} {path}): {exc}") from exc

        raise RunPodError(f"RunPod management API request exhausted retries: {last_exc}")

    async def validate_api_key(self, api_key: str) -> dict[str, Any]:
        """Validate a RunPod API key by calling an authenticated endpoint."""
        vols = await self._request("GET", "network-volumes", api_key=api_key)
        return {
            "valid": True,
            "volume_count": len(_extract_list(vols, "networkVolumes", "network_volumes")),
        }

    # --- Live Hardware Catalog (zero static hardcoding) ---

    async def list_datacenters(self, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force and self._dc_cache and (now - self._dc_cache[0]) < self._catalog_ttl:
            return self._dc_cache[1]
        data = await self._request(
            "GET", "catalog/datacenters", params={"include": "GPU_AVAILABILITY"}
        )
        raw_list = _extract_list(data, "datacenters", "dataCenters")
        normalized: list[dict[str, Any]] = []
        for dc in raw_list:
            dc_id = str(dc.get("id") or dc.get("dataCenterId") or "").strip()
            if not dc_id:
                continue
            vol_types = dc.get("networkVolumeTypes") or dc.get("network_volume_types") or []
            if isinstance(vol_types, str):
                vol_types = [vol_types]
            vol_price = dc.get("networkVolumePrice") if isinstance(dc.get("networkVolumePrice"), dict) else {}
            gpu_avail_list = dc.get("gpuAvailability") if isinstance(dc.get("gpuAvailability"), list) else []
            avail_gpu_count = sum(
                1
                for g in gpu_avail_list
                if isinstance(g, dict) and str(g.get("availability", "NONE")).upper() != "NONE"
            )
            normalized.append(
                {
                    "id": dc_id,
                    "name": str(dc.get("name") or dc_id),
                    "region": str(dc.get("region") or dc.get("location") or ""),
                    "global_network": bool(dc.get("globalNetwork", dc.get("global_network", False))),
                    "network_volume_types": [str(t) for t in vol_types if t],
                    "network_volume_price": {
                        "standard_per_gb_month": vol_price.get("standardPerGbMonth"),
                        "high_performance_per_gb_month": vol_price.get("highPerformancePerGbMonth"),
                    },
                    "available_gpu_count": avail_gpu_count,
                    "compliance": list(dc.get("compliance") or []),
                }
            )
        normalized.sort(key=lambda d: d["id"])
        self._dc_cache = (now, normalized)
        return normalized

    async def list_gpus(self, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force and self._gpu_cache and (now - self._gpu_cache[0]) < self._catalog_ttl:
            return self._gpu_cache[1]
        data = await self._request(
            "GET",
            "catalog/gpus",
            params={"product": "SERVERLESS", "include": "AVAILABILITY"},
        )
        raw_list = _extract_list(data, "gpus", "gpuTypes")
        normalized: list[dict[str, Any]] = []
        for gpu in raw_list:
            gpu_id = str(gpu.get("id") or gpu.get("gpuId") or "").strip()
            if not gpu_id:
                continue
            pool_raw = gpu.get("pool") if "pool" in gpu else gpu.get("gpuPool")
            pool = str(pool_raw).strip() if pool_raw else None
            memory_gb = int(gpu.get("memory") or gpu.get("memoryInGb") or 0)
            price_obj = gpu.get("price") if isinstance(gpu.get("price"), dict) else {}
            serverless_hr = price_obj.get("serverless")
            price_per_hr = float(serverless_hr) if serverless_hr is not None else None
            price_per_sec = round(price_per_hr / 3600.0, 6) if price_per_hr is not None else None

            dcs_raw = gpu.get("dataCenters") or gpu.get("dataCenterAvailability") or []
            dc_availability: dict[str, str] = {}
            for item in dcs_raw:
                if isinstance(item, str):
                    dc_availability[item.upper()] = str(gpu.get("availability") or "UNKNOWN").upper()
                elif isinstance(item, dict):
                    did = item.get("id") or item.get("dataCenterId") or item.get("dataCenter")
                    if did:
                        dc_availability[str(did).upper()] = str(
                            item.get("availability") or item.get("stockStatus") or "UNKNOWN"
                        ).upper()

            serverless_eligible = bool(pool) and memory_gb > 0 and (price_per_hr is not None)
            normalized.append(
                {
                    "id": gpu_id,
                    "name": str(gpu.get("displayName") or gpu.get("name") or gpu_id),
                    "pool": pool,
                    "serverless_eligible": serverless_eligible,
                    "memory_gb": memory_gb,
                    "availability": str(gpu.get("availability") or gpu.get("stockStatus") or "NONE").upper(),
                    "price_per_hr": price_per_hr,
                    "price_per_sec": price_per_sec,
                    "serverless_price": price_per_hr,
                    "secure_price": price_obj.get("secure", gpu.get("securePricePerHr")),
                    "data_centers": sorted(dc_availability.keys()),
                    "dc_availability": dc_availability,
                }
            )
        normalized.sort(key=lambda g: (g["memory_gb"], g["name"]))
        self._gpu_cache = (now, normalized)
        return normalized

    # --- Network Volumes ---

    async def list_network_volumes(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "network-volumes")
        raw_list = _extract_list(data, "networkVolumes", "network_volumes")
        normalized: list[dict[str, Any]] = []
        for vol in raw_list:
            vid = str(vol.get("id") or "").strip()
            if not vid:
                continue
            normalized.append(
                {
                    "id": vid,
                    "name": str(vol.get("name") or vid),
                    "size": int(vol.get("size") or 0),
                    "data_center": str(
                        vol.get("dataCenter")
                        or vol.get("dataCenterId")
                        or vol.get("data_center")
                        or ""
                    ),
                    "type": str(vol.get("type") or "STANDARD"),
                }
            )
        return normalized

    async def create_network_volume(
        self,
        *,
        name: str,
        size: int,
        data_center: str,
        volume_type: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": name.strip(),
            "size": int(size),
            "dataCenter": data_center.strip(),
        }
        if volume_type:
            payload["type"] = volume_type.strip()
        created = await self._request("POST", "network-volumes", json_body=payload)
        if not isinstance(created, dict):
            raise RunPodError(f"Unexpected create_network_volume response: {created}")
        return {
            "id": str(created.get("id") or ""),
            "name": str(created.get("name") or name),
            "size": int(created.get("size") or size),
            "data_center": str(
                created.get("dataCenter")
                or created.get("dataCenterId")
                or data_center
            ),
            "type": str(created.get("type") or volume_type or "STANDARD"),
        }

    # --- Serverless Endpoints ---

    async def list_endpoints(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "serverless")
        raw_list = _extract_list(data, "endpoints", "serverless")
        normalized: list[dict[str, Any]] = []
        for ep in raw_list:
            eid = str(ep.get("id") or "").strip()
            if not eid:
                continue
            gpu_field = ep.get("gpu")
            pools = (
                ep.get("gpuPools")
                or ep.get("gpu_pools")
                or (gpu_field.get("pools") if isinstance(gpu_field, dict) else None)
                or []
            )
            workers = ep.get("workers") if isinstance(ep.get("workers"), dict) else {}
            vol_id = ""
            mounts = ep.get("mounts")
            if isinstance(mounts, dict):
                net_mounts = mounts.get("network") or mounts.get("global") or []
                if isinstance(net_mounts, list) and net_mounts and isinstance(net_mounts[0], dict):
                    vol_id = str(net_mounts[0].get("volumeId") or "")
            if not vol_id:
                net_vols = ep.get("networkVolumes")
                if isinstance(net_vols, list) and net_vols:
                    vol_id = str(net_vols[0])
            if not vol_id:
                raw_vid = (
                    ep.get("networkVolumeId")
                    or ep.get("network_volume_id")
                    or ep.get("networkVolume")
                    or ""
                )
                vol_id = str(raw_vid.get("id", "") if isinstance(raw_vid, dict) else raw_vid)
            raw_timeout = ep.get("timeout")
            if raw_timeout is not None:
                exec_timeout = int(round(int(raw_timeout) / 1000)) if int(raw_timeout) >= 1000 else int(raw_timeout)
            else:
                exec_timeout = int(ep.get("executionTimeout") or 1200)
            normalized.append(
                {
                    "id": eid,
                    "name": str(ep.get("name") or eid),
                    "image": str(ep.get("image") or ep.get("imageName") or ""),
                    "gpu_pools": [str(p) for p in pools] if isinstance(pools, list) else [],
                    "network_volume_id": str(vol_id),
                    "data_centers": list(ep.get("dataCenterIds") or ep.get("data_center_ids") or []),
                    "min_workers": int(workers.get("min", ep.get("minWorkers", ep.get("workersMin", 0)))),
                    "max_workers": int(workers.get("max", ep.get("maxWorkers", ep.get("workersMax", 1)))),
                    "idle_timeout": int(workers.get("idleTimeout", ep.get("idleTimeout", 60))),
                    "execution_timeout": exec_timeout,
                }
            )
        return normalized

    async def list_workers(self, endpoint_id: str) -> dict[str, Any]:
        """Return live worker summary & list for a Serverless endpoint."""
        eid = endpoint_id.strip()
        if not eid:
            return {"summary": {}, "workers": []}
        data = await self._request("GET", f"serverless/{eid}/workers")
        if not isinstance(data, dict):
            return {"summary": {}, "workers": []}
        summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
        workers_raw = data.get("workers") if isinstance(data.get("workers"), list) else []
        workers = [
            {
                "id": str(w.get("id") or ""),
                "status": str(w.get("status") or "UNKNOWN").upper(),
                "gpu_type": str(w.get("gpuTypeId") or w.get("gpu_type") or ""),
                "data_center": str(w.get("dataCenterId") or ""),
                "started_at": w.get("startedAt"),
            }
            for w in workers_raw
            if isinstance(w, dict)
        ]
        return {
            "summary": {
                "idle": int(summary.get("idle", 0)),
                "initializing": int(summary.get("initializing", 0)),
                "running": int(summary.get("running", 0)),
                "throttled": int(summary.get("throttled", 0)),
                "unhealthy": int(summary.get("unhealthy", 0)),
                "total": int(summary.get("total", len(workers))),
            },
            "workers": workers,
        }

    async def update_endpoint(
        self, endpoint_id: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        """Patch an existing RunPod Serverless endpoint (`PATCH /v2/serverless/{id}`)."""
        eid = endpoint_id.strip()
        if not eid:
            raise ValueError("endpoint_id is required.")
        updated = await self._request("PATCH", f"serverless/{eid}", json_body=updates)
        if not isinstance(updated, dict):
            raise RunPodError(f"Unexpected update_endpoint response: {updated}")
        return updated

    async def create_endpoint(
        self,
        *,
        name: str,
        image: str,
        gpu_pools: list[str],
        network_volume_id: str | None = None,
        data_center_ids: list[str] | None = None,
        min_workers: int = 0,
        max_workers: int = 1,
        idle_timeout: int = 120,
        execution_timeout: int = 1200,
        container_disk_gb: int = 20,
        gpu_count: int = 1,
        flashboot: str | None = "FLASHBOOT",
    ) -> dict[str, Any]:
        clean_name = name.strip()
        payload: dict[str, Any] = {
            "name": clean_name,
            "image": image.strip(),
            "type": "QUEUE",
            "scaling": {
                "type": "QUEUE_DELAY",
                "queueDelay": 4,
            },
            "gpu": {"pools": gpu_pools, "count": int(gpu_count)},
            "workers": {
                "min": int(min_workers),
                "max": int(max_workers),
                "idleTimeout": int(idle_timeout),
            },
            # RunPod API v2 expects `timeout` in milliseconds
            "timeout": int(execution_timeout) * 1000,
            "disk": int(container_disk_gb),
        }
        if network_volume_id:
            payload["mounts"] = {
                "network": [{"volumeId": network_volume_id.strip()}]
            }
        if data_center_ids:
            payload["dataCenterIds"] = list(data_center_ids)
        if flashboot:
            payload["flashboot"] = flashboot

        used_fallback_suffix = False
        try:
            created = await self._request("POST", "serverless", json_body=payload)
        except RunPodAPIError as exc:
            err_lower = str(exc).lower()
            is_template_clash = exc.status_code == 400 and (
                "template" in err_lower and "unique" in err_lower
                or "already exists" in err_lower
            )
            if not is_template_clash:
                raise
            # RunPod reserves deleted endpoint template names for ~2 minutes (or
            # clashes with existing templates). Retry with a short unique suffix
            # so the user never has to manually rename the endpoint.
            fallback_name = f"{clean_name}-{uuid.uuid4().hex[:4]}"
            logger.info(
                "RunPod template name '%s' clashed; retrying endpoint creation as '%s'",
                clean_name,
                fallback_name,
            )
            retry_payload = dict(payload, name=fallback_name)
            created = await self._request("POST", "serverless", json_body=retry_payload)
            used_fallback_suffix = True

        if not isinstance(created, dict):
            raise RunPodError(f"Unexpected create_endpoint response: {created}")

        created_id = str(created.get("id") or "")
        final_name = str(created.get("name") or payload["name"])
        if used_fallback_suffix and created_id:
            # Best-effort restore of the clean display name on the newly created endpoint
            try:
                patched = await self.update_endpoint(created_id, {"name": clean_name})
                final_name = str(patched.get("name") or clean_name)
            except Exception:
                pass

        created_vol_id = network_volume_id or ""
        created_mounts = created.get("mounts")
        if isinstance(created_mounts, dict):
            net_m = created_mounts.get("network") or []
            if isinstance(net_m, list) and net_m and isinstance(net_m[0], dict):
                created_vol_id = str(net_m[0].get("volumeId") or created_vol_id)
        return {
            "id": created_id,
            "name": final_name,
            "image": str(created.get("image") or image),
            "network_volume_id": created_vol_id,
            "gpu_pools": gpu_pools,
        }
