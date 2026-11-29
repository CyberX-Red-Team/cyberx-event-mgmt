"""On-demand sidecar containers (Gotenberg, step-ca) behind one interface.

``RenderSidecarManager`` is the current behaviour, delegating to
``RenderServiceManager`` (render_service.py is unchanged).
``CloudflareSidecarManager`` is a stub for Phase 3, where both sidecars run as
Cloudflare Containers that start on first request and sleep when idle
(see docs/CLOUDFLARE_MIGRATION.md, "Sidecars").

Pick one with SIDECAR_PROVIDER=render|cloudflare (default render).
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Optional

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
    """Phase 3 stub: sidecars as Cloudflare Containers.

    Planned design (not implemented): a sidecar control Worker at
    CLOUDFLARE_SIDECAR_URL owns a Container class per sidecar type.
    Gotenberg is a single named instance that wakes on the first conversion
    request and sleeps after a few idle minutes, so start/stop become no-ops
    plus a warm-up health check. Each step-ca chain is a named instance
    ("stepca-<chain id>") whose CA material is passed as env vars when the
    instance starts. Every call authenticates with INTERNAL_API_SECRET.
    """

    provider = "cloudflare"

    def __init__(self):
        self.base_url = get_settings().CLOUDFLARE_SIDECAR_URL

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def _todo(self, op: str):
        raise NotImplementedError(
            f"CloudflareSidecarManager.{op} is not implemented yet (Phase 3). "
            "Set SIDECAR_PROVIDER=render."
        )

    async def start_gotenberg(self) -> bool:
        self._todo("start_gotenberg")

    async def stop_gotenberg(self) -> bool:
        # Containers sleep on their own after the idle timeout.
        return True

    async def create_service(self, name, dockerfile_path, env_vars):
        self._todo("create_service")

    async def wait_until_ready(self, service_id, health_url, *, deploy_timeout=300):
        self._todo("wait_until_ready")

    async def start_service(self, service_id, health_url):
        self._todo("start_service")

    async def stop_service(self, service_id):
        return True

    async def get_service_status(self, service_id):
        self._todo("get_service_status")

    async def delete_service(self, service_id):
        self._todo("delete_service")


def get_sidecar_manager() -> SidecarManager:
    provider = (get_settings().SIDECAR_PROVIDER or "render").lower()
    if provider == "cloudflare":
        return CloudflareSidecarManager()
    if provider != "render":
        logger.warning("Unknown SIDECAR_PROVIDER %r; using render", provider)
    return RenderSidecarManager()
