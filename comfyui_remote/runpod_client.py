"""Async HTTP client for RunPod Serverless API v2."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiohttp

from comfyui_remote.config import RunPodConfig

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})


class RunPodError(Exception):
    """Base error for RunPod Serverless API interactions."""


class RunPodNotConfiguredError(RunPodError):
    """Raised when RunPod API key or endpoint ID is missing."""


class RunPodAuthError(RunPodError):
    """Raised on HTTP 401/403 from RunPod."""


class RunPodAPIError(RunPodError):
    """Raised on non-2xx RunPod API responses."""

    def __init__(self, message: str, status_code: int = 500, body: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class RunPodClient:
    """Production async client for RunPod Serverless endpoints."""

    def __init__(
        self,
        config: RunPodConfig,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.config = config
        self._external_session = session is not None
        self._session = session

    @property
    def configured(self) -> bool:
        return self.config.is_configured

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.config.request_timeout_seconds)
            self._session = aiohttp.ClientSession(timeout=timeout)
            self._external_session = False
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._external_session and not self._session.closed:
            await self._session.close()

    def _require_configured(self) -> None:
        if not self.config.is_configured:
            raise RunPodNotConfiguredError(
                "RunPod Serverless is not configured. Set RUNPOD_API_KEY and RUNPOD_ENDPOINT_ID."
            )

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        self._require_configured()
        url = f"{self.config.endpoint_url}/{path.lstrip('/')}"
        session = await self._get_session()
        req_timeout = (
            aiohttp.ClientTimeout(total=timeout_seconds)
            if timeout_seconds is not None
            else aiohttp.ClientTimeout(total=self.config.request_timeout_seconds)
        )

        last_exc: Exception | None = None
        attempts = self.config.max_retries + 1
        for attempt in range(attempts):
            try:
                async with session.request(
                    method,
                    url,
                    headers=self._headers(),
                    json=json_body,
                    timeout=req_timeout,
                ) as resp:
                    raw_text = await resp.text()
                    try:
                        parsed: Any = json.loads(raw_text) if raw_text else {}
                    except json.JSONDecodeError:
                        parsed = {"raw": raw_text}

                    if resp.status in (401, 403):
                        raise RunPodAuthError(
                            f"RunPod authentication failed (HTTP {resp.status}): {parsed}"
                        )

                    if resp.status in RETRYABLE_STATUS_CODES and attempt < attempts - 1:
                        delay = self.config.retry_backoff_seconds * (2**attempt)
                        logger.warning(
                            "RunPod %s %s returned %s; retrying in %.1fs (attempt %d/%d)",
                            method,
                            path,
                            resp.status,
                            delay,
                            attempt + 1,
                            attempts,
                        )
                        await asyncio.sleep(delay)
                        continue

                    if resp.status >= 400:
                        raise RunPodAPIError(
                            f"RunPod API error on {method} {path} (HTTP {resp.status}): {parsed}",
                            status_code=resp.status,
                            body=parsed,
                        )

                    return parsed if isinstance(parsed, dict) else {"result": parsed}
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    delay = self.config.retry_backoff_seconds * (2**attempt)
                    logger.warning(
                        "RunPod %s %s transport error (%s); retrying in %.1fs",
                        method,
                        path,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise RunPodError(f"RunPod request failed for {method} {path}: {exc}") from exc

        raise RunPodError(f"RunPod request exhausted retries for {method} {path}: {last_exc}")

    async def run(self, job_input: dict[str, Any]) -> dict[str, Any]:
        """Submit an asynchronous job (`POST /run`)."""
        return await self._request("POST", "run", json_body={"input": job_input})

    async def runsync(
        self, job_input: dict[str, Any], timeout_seconds: float = 120.0
    ) -> dict[str, Any]:
        """Submit a synchronous job (`POST /runsync`)."""
        return await self._request(
            "POST",
            "runsync",
            json_body={"input": job_input},
            timeout_seconds=timeout_seconds,
        )

    async def status(self, job_id: str) -> dict[str, Any]:
        """Poll job status (`GET /status/{job_id}`)."""
        return await self._request("GET", f"status/{job_id}")

    async def stream(self, job_id: str) -> dict[str, Any]:
        """Poll incremental stream chunks (`GET /stream/{job_id}`)."""
        return await self._request("GET", f"stream/{job_id}")

    async def cancel(self, job_id: str) -> dict[str, Any]:
        """Cancel a queued or running job (`POST /cancel/{job_id}`)."""
        return await self._request("POST", f"cancel/{job_id}")

    async def health(self) -> dict[str, Any]:
        """Fetch endpoint worker/queue health (`GET /health`)."""
        return await self._request("GET", "health")

    async def purge_queue(self) -> dict[str, Any]:
        """Purge all queued jobs on this Serverless endpoint (`POST /purge-queue`)."""
        return await self._request("POST", "purge-queue")
