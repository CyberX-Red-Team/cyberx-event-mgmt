"""On-demand sidecar containers (Gotenberg, step-ca) behind one interface.

``RenderSidecarManager`` is the current behaviour, delegating to
``RenderServiceManager`` (render_service.py is unchanged).
``CloudflareSidecarManager`` is a stub for Phase 3, where both sidecars run as
Cloudflare Containers that start on first request and sleep when idle
(see docs/CLOUDFLARE_MIGRATION.md, "Sidecars").

Pick one with SIDECAR_PROVIDER=render|cloudflare (default render; app/config.py
rejects anything else at startup). Only the Cloudflare portal sets "cloudflare".
"""
from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Optional

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


class SidecarManager(ABC):
    """Lifecycle operations the app needs from a sidecar platform."""

    #: Human-readable platform name for logs and admin responses.
    provider: str = "none"

    @property
    @abstractmethod
    def enabled(self) -> bool:
        """False when the platform isn't configured (local dev: assume running)."""

    # ---- Gotenberg (one shared instance per environment) ------------------

    @abstractmethod
    async def start_gotenberg(self) -> bool:
        """Make Gotenberg reachable at GOTENBERG_URL; True once healthy."""

    @abstractmethod
    async def stop_gotenberg(self) -> bool:
        """Release Gotenberg after use (suspend / let it sleep)."""

    # ---- Generic sidecars (one step-ca per CA chain) -----------------------

    @abstractmethod
    async def create_service(self, name: str, dockerfile_path: str, env_vars: list[dict]) -> Optional[dict]:
        """Create a sidecar. Returns ``{"id": ..., "url": ...}`` or None on failure."""

    @abstractmethod
    async def wait_until_ready(self, service_id: str, health_url: str, *, deploy_timeout: int = 300) -> bool:
        """Wait for a newly created sidecar to deploy and pass its health check."""

    @abstractmethod
    async def start_service(self, service_id: str, health_url: str) -> bool:
        """Resume a stopped sidecar and wait until healthy."""

    @abstractmethod
    async def stop_service(self, service_id: str) -> bool:
        """Stop (suspend) a sidecar."""

    @abstractmethod
    async def get_service_status(self, service_id: str) -> str:
        """``running`` | ``stopped`` | ``error``."""

    @abstractmethod
    async def delete_service(self, service_id: str) -> bool:
        """Delete a sidecar permanently."""


class RenderSidecarManager(SidecarManager):
    """Current behaviour: Render private services driven by the Render API."""

    provider = "render"

    def __init__(self, render=None):
        from app.services.render_service import RenderServiceManager

        self.render = render or RenderServiceManager()

    @property
    def enabled(self) -> bool:
        return self.render.enabled

    async def start_gotenberg(self) -> bool:
        return await self.render.start_gotenberg()

    async def stop_gotenberg(self) -> bool:
        return await self.render.stop_gotenberg()

    async def create_service(self, name: str, dockerfile_path: str, env_vars: list[dict]) -> Optional[dict]:
        service = await self.render.create_private_service(
            name=name, dockerfile_path=dockerfile_path, env_vars=env_vars, plan="starter",
        )
        if not service:
            return None
        # Render private services listen on PORT (10000 for Docker) and are
        # reachable as https://{service-name}:{port} on the private network.
        return {"id": service.get("id"), "url": f"https://{name}:10000"}

    async def wait_until_ready(self, service_id: str, health_url: str, *, deploy_timeout: int = 300) -> bool:
        if not await self.render.wait_for_deploy_live(service_id, timeout=deploy_timeout, interval=10):
            return False
        return await self.render.wait_for_service_health(health_url, timeout=120, interval=5)

    async def start_service(self, service_id: str, health_url: str) -> bool:
        return await self.render.start_service(service_id=service_id, health_url=health_url, plan="starter")

    async def stop_service(self, service_id: str) -> bool:
        return await self.render.stop_service(service_id)

    async def get_service_status(self, service_id: str) -> str:
        info = await self.render.get_service_info(service_id)
        if not info:
            return "error"
        service = info.get("service", info)
        return "stopped" if service.get("suspended", "not_suspended") == "suspended" else "running"

    async def delete_service(self, service_id: str) -> bool:
        return await self.render.delete_service(service_id)


class CloudflareSidecarManager(SidecarManager):
    """Sidecars as Cloudflare Containers, managed by the portal Worker.

    The portal container reaches them through outbound interception on
    ``*.cyberx.internal`` (cloudflare/workers/portal/src/sidecars.ts), so these
    URLs only work from inside the Cloudflare portal container:

    * Gotenberg: GOTENBERG_URL (``http://gotenberg.cyberx.internal``). It starts
      on the first request and sleeps after 10 idle minutes, so "start" is a
      warm-up health check and "stop" just lets it go idle.
    * step-ca: one container per CA chain named after its service name
      (``cyberx-stepca-<slug>``), reachable at ``http://<name>.cyberx.internal``.
      Its CA material is handed over once through the control API at
      CLOUDFLARE_SIDECAR_URL (``http://sidecars.cyberx.internal``).
    """

    provider = "cloudflare"

    def __init__(self, *, client_factory=None, sleep=None):
        settings = get_settings()
        self.base_url = (settings.CLOUDFLARE_SIDECAR_URL or "").rstrip("/")
        self.gotenberg_url = (settings.GOTENBERG_URL or "").rstrip("/")
        # Injectable for tests (httpx.MockTransport) and to avoid real sleeps.
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=30.0))
        self._sleep = sleep or asyncio.sleep

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    async def _wait_healthy(self, url: str, timeout: int, interval: int = 3) -> bool:
        """Poll ``url`` until it answers 2xx. The first request wakes the container."""
        elapsed = 0
        async with self._client_factory() as client:
            while elapsed < timeout:
                try:
                    resp = await client.get(url, timeout=10.0)
                    if resp.status_code < 300:
                        logger.info("Sidecar ready after %ss: %s", elapsed, url)
                        return True
                except (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError):
                    pass
                await self._sleep(interval)
                elapsed += interval
        logger.error("Sidecar not ready after %ss: %s", timeout, url)
        return False

    async def start_gotenberg(self) -> bool:
        if not self.gotenberg_url:
            logger.error("GOTENBERG_URL is not set")
            return False
        # LibreOffice cold start can take a while on a small instance.
        return await self._wait_healthy(f"{self.gotenberg_url}/health", timeout=180)

    async def stop_gotenberg(self) -> bool:
        # Nothing to suspend: the container stops itself after 10 idle minutes.
        return True

    async def create_service(self, name: str, dockerfile_path: str, env_vars: list[dict]) -> Optional[dict]:
        # dockerfile_path is Render-specific; the step-ca image is part of the portal Worker.
        env = {e["key"]: e["value"] for e in env_vars}
        try:
            async with self._client_factory() as client:
                resp = await client.post(f"{self.base_url}/stepca/{name}", json={"env": env})
        except httpx.HTTPError as e:
            logger.error("Sidecar control API unreachable creating %s: %s", name, e)
            return None
        if resp.status_code != 200:
            logger.error("Creating step-ca %s failed: HTTP %s %s", name, resp.status_code, resp.text[:200])
            return None
        data = resp.json()
        return {"id": data["id"], "url": data["url"]}

    async def wait_until_ready(self, service_id: str, health_url: str, *, deploy_timeout: int = 300) -> bool:
        return await self._wait_healthy(health_url, timeout=min(deploy_timeout, 180), interval=5)

    async def start_service(self, service_id: str, health_url: str) -> bool:
        return await self._wait_healthy(health_url, timeout=120)

    async def stop_service(self, service_id: str) -> bool:
        try:
            async with self._client_factory() as client:
                resp = await client.post(f"{self.base_url}/stepca/{service_id}/stop")
        except httpx.HTTPError as e:
            logger.error("Sidecar control API unreachable stopping %s: %s", service_id, e)
            return False
        return resp.status_code == 200

    async def get_service_status(self, service_id: str) -> str:
        try:
            async with self._client_factory() as client:
                resp = await client.get(f"{self.base_url}/stepca/{service_id}/status")
        except httpx.HTTPError:
            return "error"
        if resp.status_code != 200:
            return "error"
        data = resp.json()
        if not data.get("configured"):
            return "error"
        # Not running just means it's idle: it starts on the next request.
        return "running" if data.get("running") else "stopped"

    async def delete_service(self, service_id: str) -> bool:
        try:
            async with self._client_factory() as client:
                resp = await client.delete(f"{self.base_url}/stepca/{service_id}")
        except httpx.HTTPError as e:
            logger.error("Sidecar control API unreachable deleting %s: %s", service_id, e)
            return False
        return resp.status_code == 200


def get_sidecar_manager() -> SidecarManager:
    if get_settings().SIDECAR_PROVIDER == "cloudflare":
        return CloudflareSidecarManager()
    return RenderSidecarManager()
