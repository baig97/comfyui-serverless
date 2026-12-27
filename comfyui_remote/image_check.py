"""GHCR image reference parsing and anonymous latest-digest checks.

Checks the live `Docker-Content-Digest` for public GitHub Container Registry
(`ghcr.io`) images so ComfyUI Remote can detect when a newer `:latest` worker
image has been published and offer a RunPod Serverless rolling update pinned to
that immutable `@sha256:...` digest.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

GHCR_HOST = "ghcr.io"
GHCR_ACCEPT_HEADER = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$", re.IGNORECASE)


@dataclass(frozen=True)
class GhcrImageRef:
    registry: str
    repository: str  # lowercase owner/package
    tag: str
    pinned_digest: str | None = None

    @property
    def base_ref(self) -> str:
        return f"{self.registry}/{self.repository}"

    def pinned_ref(self, digest: str) -> str:
        return f"{self.base_ref}@{digest}"

    @property
    def tagged_ref(self) -> str:
        return f"{self.base_ref}:{self.tag}"


def parse_ghcr_image(image_ref: str) -> GhcrImageRef | None:
    """Parse a `ghcr.io/<owner>/<repo>[:tag][@sha256:...]` ref, or return None if non-GHCR."""
    raw = (image_ref or "").strip()
    if not raw:
        return None
    if not raw.lower().startswith(f"{GHCR_HOST}/"):
        return None

    remainder = raw[len(GHCR_HOST) + 1 :]
    pinned_digest: str | None = None
    if "@" in remainder:
        remainder, digest_part = remainder.split("@", 1)
        cand = digest_part.strip().lower()
        if _DIGEST_RE.match(cand):
            pinned_digest = cand

    tag = "latest"
    if ":" in remainder:
        repo_part, tag_part = remainder.rsplit(":", 1)
        if tag_part.strip():
            tag = tag_part.strip()
    else:
        repo_part = remainder

    repo = repo_part.strip("/").lower()
    if not repo or "/" not in repo:
        return None

    return GhcrImageRef(
        registry=GHCR_HOST,
        repository=repo,
        tag=tag,
        pinned_digest=pinned_digest,
    )


def short_digest(digest: str | None) -> str | None:
    if not digest:
        return None
    d = digest.strip().lower()
    if d.startswith("sha256:"):
        return f"sha256:{d[7:19]}"
    return d[:19]


class GhcrImageChecker:
    """Fetches & TTL-caches live `Docker-Content-Digest` values for public GHCR images."""

    def __init__(
        self,
        *,
        registry_base_url: str = "https://ghcr.io",
        cache_ttl: float = 300.0,
        timeout_seconds: float = 8.0,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._base_url = registry_base_url.rstrip("/")
        self._cache_ttl = cache_ttl
        self._timeout = timeout_seconds
        self._external_session = session is not None
        self._session = session
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout)
            )
            self._external_session = False
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._external_session and not self._session.closed:
            await self._session.close()

    def clear_cache(self) -> None:
        self._cache.clear()

    async def fetch_latest_digest(
        self, repository: str, tag: str = "latest", *, force: bool = False
    ) -> str | None:
        """Return `sha256:...` digest for `<repository>:<tag>`, or None if unavailable."""
        repo = repository.strip("/").lower()
        key = (repo, tag)
        now = time.monotonic()
        if not force and key in self._cache:
            ts, cached_digest = self._cache[key]
            if (now - ts) < self._cache_ttl:
                return cached_digest

        try:
            session = await self._get_session()
            timeout = aiohttp.ClientTimeout(total=self._timeout)

            token_url = f"{self._base_url}/token"
            async with session.get(
                token_url,
                params={"service": GHCR_HOST, "scope": f"repository:{repo}:pull"},
                timeout=timeout,
            ) as tok_resp:
                if tok_resp.status != 200:
                    logger.debug("GHCR token request returned HTTP %s for %s", tok_resp.status, repo)
                    return None
                tok_data: Any = await tok_resp.json(content_type=None)
                token = str(tok_data.get("token") or "") if isinstance(tok_data, dict) else ""
                if not token:
                    return None

            manifest_url = f"{self._base_url}/v2/{repo}/manifests/{tag}"
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": GHCR_ACCEPT_HEADER,
            }
            async with session.head(manifest_url, headers=headers, timeout=timeout) as mf_resp:
                if mf_resp.status != 200:
                    logger.debug(
                        "GHCR manifest HEAD returned HTTP %s for %s:%s",
                        mf_resp.status,
                        repo,
                        tag,
                    )
                    return None
                digest = (mf_resp.headers.get("Docker-Content-Digest") or "").strip().lower()
                if not _DIGEST_RE.match(digest):
                    return None
                self._cache[key] = (now, digest)
                return digest
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            logger.debug("GHCR digest lookup skipped for %s:%s: %s", repo, tag, exc)
            return None
