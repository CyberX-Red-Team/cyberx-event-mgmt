"""Cloud provider protocol defining the interface all providers must implement."""
from typing import Protocol, Optional


class RebootRefused(Exception):
    """A provider refused a reboot for a known reason (#152), so the route can say why.

    kind is one of:
      - "permission": the API credentials aren't allowed to reboot (401/403);
      - "busy": another action is in progress on the server (retrying later helps);
      - "not_found": the server doesn't exist at the provider;
      - "other_environment": the server is tagged for another environment.
    Failures with no known reason still return False from reboot_instance.
    """

    KINDS = ("permission", "busy", "not_found", "other_environment")

    def __init__(self, kind: str, detail: str = ""):
        if kind not in self.KINDS:
            raise ValueError(f"unknown RebootRefused kind: {kind}")
        super().__init__(detail or kind)
        self.kind = kind


class CloudProviderInterface(Protocol):
    """Protocol defining the contract for cloud provider services.

    All cloud provider services (OpenStack, DigitalOcean, AWS, etc.) must
    implement these methods to work with the unified InstanceService.
    """

    async def authenticate(self) -> bool:
        """Authenticate with the cloud provider.

        Returns:
            True if authentication successful, raises exception otherwise
        """
        ...

    async def create_instance(
        self,
        name: str,
        size: str,
        image: str,
        region: str | None = None,
        network: str | None = None,
        key_name: str | None = None,
        user_data: str | None = None,
    ) -> Optional[dict]:
        """Create instance on the cloud provider.

        Args:
            name: Instance name
            size: Instance size/flavor (e.g., 'm1.small' or 's-1vcpu-1gb')
            image: Image ID or slug
            region: Region/availability zone (required for DO, optional for OS)
            network: Network ID (required for OpenStack, ignored for DO)
            key_name: SSH key name or ID
            user_data: Cloud-init user data (plain text)

        Returns:
            Provider-specific instance dict with 'id' and 'status' keys,
            or None if creation failed
        """
        ...

    async def delete_instance(self, instance_id: str) -> bool:
        """Delete instance by provider ID.

        Args:
            instance_id: Provider's instance UUID/ID

        Returns:
            True if deleted successfully
        """
        ...

    async def reboot_instance(self, instance_id: str, hard: bool = False) -> bool:
        """Reboot an instance (#36). hard=False asks the OS to restart;
        hard=True power-cycles it (like pulling the plug).

        Returns:
            True if the provider accepted the request (the reboot itself is
            asynchronous), False for a failure with no known reason

        Raises:
            RebootRefused: the provider refused for a known reason (see its kinds)
        """
        ...

    async def get_instance_status(self, instance_id: str) -> Optional[dict]:
        """Get instance status from provider.

        Args:
            instance_id: Provider's instance UUID/ID

        Returns:
            Provider-specific instance dict with status info,
            or None if instance not found
        """
        ...

    async def list_sizes(self) -> list[dict]:
        """List available instance sizes/flavors.

        Returns:
            List of size/flavor dicts (provider-specific format)
        """
        ...

    async def list_images(self) -> list[dict]:
        """List available images.

        Returns:
            List of image dicts (provider-specific format)
        """
        ...

    async def list_regions_or_networks(self) -> list[dict]:
        """List regions (DigitalOcean) or networks (OpenStack).

        Returns:
            List of region/network dicts (provider-specific format)
        """
        ...

    def normalize_status(self, provider_status: str) -> str:
        """Normalize provider-specific status to standard status codes.

        Standard statuses: BUILDING, ACTIVE, ERROR, SHUTOFF, DELETED

        Args:
            provider_status: Provider's status string

        Returns:
            Normalized status (BUILDING, ACTIVE, ERROR, SHUTOFF, DELETED)
        """
        ...

    def extract_ip_address(self, instance_data: dict) -> str | None:
        """Extract IP address from provider instance data.

        Args:
            instance_data: Provider-specific instance dict

        Returns:
            Primary IPv4 address or None
        """
        ...
