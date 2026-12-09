"""Pydantic schemas for redirector and stream config management.

Security note: ssh_private_key is ALWAYS returned as "**REDACTED**" in output
schemas. The key is never serialized in API responses, regardless of what is
stored in the database.
"""
import ipaddress
import re
from typing import Optional, List
from datetime import datetime
from pydantic import BaseModel, Field, field_validator


# ---------------------------------------------------------------------------
# Shared validation constants
# ---------------------------------------------------------------------------

_SAFE_PATH_RE = re.compile(r"^/[a-zA-Z0-9_./-]+$")
_SAFE_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")
_SAFE_HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_SAFE_CIPHER_RE = re.compile(r"^[a-zA-Z0-9_:!+\-@.]+$")
# DNS-ish hostname for SNI routing. Matches the generator's safety regex.
_SNI_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)[a-zA-Z0-9_]([a-zA-Z0-9_.-]*[a-zA-Z0-9_])?$"
)

_ALLOWED_SSL_PROTOCOLS = {"TLSv1", "TLSv1.1", "TLSv1.2", "TLSv1.3"}
_UNSAFE_NGINX_CHARS = re.compile(r"[;\n\r{}]")


def _validate_host(v: str) -> str:
    """Validate a redirector host: any valid IPv4/IPv6 address or safe hostname.

    Redirectors may live on the public internet, in a private lab network,
    or behind an internal DNS name — so we only enforce basic character
    safety here. The SSH connection itself will fail later if the host is
    unreachable.
    """
    try:
        ipaddress.ip_address(v)
        return v
    except ValueError:
        pass
    if not _SAFE_HOSTNAME_RE.match(v):
        raise ValueError(
            f"'{v}' is not a valid IP address or hostname. "
            "Enter an IPv4/IPv6 address (e.g. 203.0.113.10) or a hostname "
            "containing only letters, digits, dots, dashes, and underscores."
        )
    return v


# ---------------------------------------------------------------------------
# Redirector schemas
# ---------------------------------------------------------------------------

class RedirectorCreate(BaseModel):
    """Create a BYOD redirector. SSH key is required for initial bootstrap."""
    name: str = Field(..., max_length=255)
    current_ip: str = Field(..., max_length=45)
    ssh_port: int = Field(default=22, ge=1, le=65535)
    ssh_username: str = Field(..., max_length=255)
    ssh_private_key: str  # Required — used once to bootstrap infra key
    ssh_key_passphrase: Optional[str] = None
    nginx_stream_dir: str = Field(default="/etc/nginx/stream.d", max_length=500)
    notes: Optional[str] = Field(None, max_length=2000)
    visibility: str = Field(default="private", pattern="^(private|public)$")

    @field_validator("current_ip")
    @classmethod
    def validate_ip(cls, v: str) -> str:
        return _validate_host(v)

    @field_validator("ssh_username")
    @classmethod
    def validate_ssh_username(cls, v: str) -> str:
        if not _SAFE_USERNAME_RE.match(v):
            raise ValueError("ssh_username contains invalid characters (allowed: a-z A-Z 0-9 _ . -)")
        return v

    @field_validator("nginx_stream_dir")
    @classmethod
    def validate_stream_dir(cls, v: str) -> str:
        if not _SAFE_PATH_RE.match(v):
            raise ValueError("nginx_stream_dir must be an absolute path with safe characters only")
        return v


class RedirectorFromInstance(BaseModel):
    """Create a CyberX redirector from a provisioned cloud instance."""
    instance_id: int
    name: Optional[str] = Field(None, max_length=255)
    nginx_stream_dir: str = Field(default="/etc/nginx/stream.d", max_length=500)
    notes: Optional[str] = Field(None, max_length=2000)
    visibility: str = Field(default="private", pattern="^(private|public)$")

    @field_validator("nginx_stream_dir")
    @classmethod
    def validate_stream_dir(cls, v: str) -> str:
        if not _SAFE_PATH_RE.match(v):
            raise ValueError("nginx_stream_dir must be an absolute path with safe characters only")
        return v


_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9 _.\-]+$")


class ProvisionRedirectorRequest(BaseModel):
    """Provision a new CyberX redirector instance from a template."""
    template_id: int
    name: str = Field(..., min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        if not _SAFE_NAME_RE.match(v):
            raise ValueError("name contains invalid characters (allowed: a-z A-Z 0-9 _ . -)")
        return v


class AvailableInstanceOut(BaseModel):
    """Lightweight instance info for the CyberX redirector picker."""
    id: int
    name: str
    ip_address: Optional[str] = None
    provider: str
    status: str
    visibility: str = "private"
    created_at: datetime

    model_config = {"from_attributes": True}


class InstanceStatusOut(BaseModel):
    """Polling response for instance provisioning status."""
    id: int
    name: str
    ip_address: Optional[str] = None
    status: str
    visibility: str = "private"

    model_config = {"from_attributes": True}


class RedirectorTemplateOut(BaseModel):
    """Redirector-eligible instance template for the provisioning picker."""
    id: int
    name: str
    description: Optional[str] = None
    provider: str

    model_config = {"from_attributes": True}


class RedirectorUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    current_ip: Optional[str] = Field(None, max_length=45)
    ssh_port: Optional[int] = Field(None, ge=1, le=65535)
    ssh_username: Optional[str] = Field(None, max_length=255)
    # Empty string or None → keep existing key; non-empty string → update key
    ssh_private_key: Optional[str] = None
    ssh_key_passphrase: Optional[str] = None
    nginx_stream_dir: Optional[str] = Field(None, max_length=500)
    notes: Optional[str] = Field(None, max_length=2000)
    visibility: Optional[str] = Field(None, pattern="^(private|public)$")

    @field_validator("current_ip")
    @classmethod
    def validate_ip(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            return _validate_host(v)
        return v

    @field_validator("ssh_username")
    @classmethod
    def validate_ssh_username(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not _SAFE_USERNAME_RE.match(v):
            raise ValueError("ssh_username contains invalid characters (allowed: a-z A-Z 0-9 _ . -)")
        return v

    @field_validator("nginx_stream_dir")
    @classmethod
    def validate_stream_dir(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not _SAFE_PATH_RE.match(v):
            raise ValueError("nginx_stream_dir must be an absolute path with safe characters only")
        return v


class RebootRequest(BaseModel):
    """hard=True power-cycles the host (admins only); default is a normal reboot."""
    hard: bool = False


class RebootResult(BaseModel):
    success: bool
    message: str
    hard: bool
    cooldown_seconds: int


class RedirectorOut(BaseModel):
    id: str
    name: str
    current_ip: str
    ssh_port: int
    ssh_username: str
    use_infrastructure_key: bool = False
    ssh_private_key: str = "**REDACTED**"
    ssh_key_passphrase: Optional[str] = None  # populated as "**REDACTED**" or None
    nginx_stream_dir: str
    notes: Optional[str]
    instance_id: Optional[int] = None
    status: str
    os_info: Optional[dict] = None
    last_deployed_at: Optional[datetime]
    last_tested_at: Optional[datetime]
    last_reboot_at: Optional[datetime] = None
    stream_count: int = 0
    created_at: datetime
    updated_at: Optional[datetime]
    owner_id: Optional[int] = None
    owner_username: Optional[str] = None
    visibility: str = "private"
    instance_visibility: Optional[str] = None

    model_config = {"from_attributes": True}


class RedirectorListOut(BaseModel):
    redirectors: List[RedirectorOut]
    total: int


# ---------------------------------------------------------------------------
# StreamConfig schemas
# ---------------------------------------------------------------------------

class StreamConfigCreate(BaseModel):
    name: str = Field(..., max_length=255)
    protocol: str = Field(default="tcp", pattern="^(tcp|udp|dns)$")
    listen_port: int = Field(..., ge=1, le=65535)
    cs_ip: str = Field(..., max_length=255)
    cs_port: int = Field(..., ge=1, le=65535)
    access_control_enabled: bool = False
    allowed_cidrs: Optional[List[str]] = None
    # SNI routing — when set, this stream joins the per-port SNI router and
    # is reachable via TLS SNI matching on listen_port. Requires ssl_enabled
    # and ssl_cert_path/ssl_key_path. The service layer allocates the
    # internal bridge port; clients do NOT provide it.
    sni_hostname: Optional[str] = Field(None, max_length=253)

    @field_validator("sni_hostname")
    @classmethod
    def validate_sni_hostname(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        if not _SNI_HOSTNAME_RE.match(v):
            raise ValueError(
                "sni_hostname must be a valid DNS-style hostname "
                "(letters, digits, dots, dashes, underscores; max 253 chars)."
            )
        return v.lower()

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        if _UNSAFE_NGINX_CHARS.search(v):
            raise ValueError("name must not contain semicolons, newlines, or braces")
        return v

    @field_validator("cs_ip")
    @classmethod
    def validate_cs_ip(cls, v: str) -> str:
        try:
            ipaddress.ip_address(v)
            return v
        except ValueError:
            pass
        if not _SAFE_HOSTNAME_RE.match(v):
            raise ValueError("cs_ip must be a valid IP address or hostname")
        return v

    @field_validator("allowed_cidrs")
    @classmethod
    def validate_cidrs(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        if v is None:
            return v
        for cidr in v:
            try:
                ipaddress.ip_network(cidr.strip(), strict=False)
            except ValueError:
                raise ValueError(f"Invalid CIDR notation: {cidr!r}")
        return v

    ssl_enabled: bool = False
    ssl_cert_path: Optional[str] = Field(None, max_length=500)
    ssl_key_path: Optional[str] = Field(None, max_length=500)
    ssl_protocols: str = Field(default="TLSv1.2 TLSv1.3", max_length=100)
    ssl_ciphers: str = Field(default="HIGH:!aNULL:!MD5", max_length=200)
    enabled: bool = False

    @field_validator("ssl_cert_path", "ssl_key_path")
    @classmethod
    def validate_ssl_path(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not _SAFE_PATH_RE.match(v):
            raise ValueError("SSL path must be an absolute path with safe characters only")
        return v

    @field_validator("ssl_protocols")
    @classmethod
    def validate_ssl_protocols(cls, v: str) -> str:
        for token in v.split():
            if token not in _ALLOWED_SSL_PROTOCOLS:
                raise ValueError(f"Unknown SSL protocol: {token!r}")
        return v

    @field_validator("ssl_ciphers")
    @classmethod
    def validate_ssl_ciphers(cls, v: str) -> str:
        if not _SAFE_CIPHER_RE.match(v):
            raise ValueError("ssl_ciphers contains invalid characters")
        return v


class StreamConfigUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    protocol: Optional[str] = Field(None, pattern="^(tcp|udp|dns)$")
    listen_port: Optional[int] = Field(None, ge=1, le=65535)
    cs_ip: Optional[str] = Field(None, max_length=255)
    cs_port: Optional[int] = Field(None, ge=1, le=65535)
    access_control_enabled: Optional[bool] = None
    allowed_cidrs: Optional[List[str]] = None
    # Rename supported; legacy <-> SNI toggle is rejected in the service.
    sni_hostname: Optional[str] = Field(None, max_length=253)

    @field_validator("sni_hostname")
    @classmethod
    def validate_sni_hostname_update(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        if not _SNI_HOSTNAME_RE.match(v):
            raise ValueError(
                "sni_hostname must be a valid DNS-style hostname "
                "(letters, digits, dots, dashes, underscores; max 253 chars)."
            )
        return v.lower()

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and _UNSAFE_NGINX_CHARS.search(v):
            raise ValueError("name must not contain semicolons, newlines, or braces")
        return v

    @field_validator("cs_ip")
    @classmethod
    def validate_cs_ip(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        try:
            ipaddress.ip_address(v)
            return v
        except ValueError:
            pass
        if not _SAFE_HOSTNAME_RE.match(v):
            raise ValueError("cs_ip must be a valid IP address or hostname")
        return v

    @field_validator("allowed_cidrs")
    @classmethod
    def validate_cidrs(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        if v is None:
            return v
        for cidr in v:
            try:
                ipaddress.ip_network(cidr.strip(), strict=False)
            except ValueError:
                raise ValueError(f"Invalid CIDR notation: {cidr!r}")
        return v

    ssl_enabled: Optional[bool] = None
    ssl_cert_path: Optional[str] = Field(None, max_length=500)
    ssl_key_path: Optional[str] = Field(None, max_length=500)
    ssl_protocols: Optional[str] = Field(None, max_length=100)
    ssl_ciphers: Optional[str] = Field(None, max_length=200)
    enabled: Optional[bool] = None

    @field_validator("ssl_cert_path", "ssl_key_path")
    @classmethod
    def validate_ssl_path(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not _SAFE_PATH_RE.match(v):
            raise ValueError("SSL path must be an absolute path with safe characters only")
        return v

    @field_validator("ssl_protocols")
    @classmethod
    def validate_ssl_protocols(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            for token in v.split():
                if token not in _ALLOWED_SSL_PROTOCOLS:
                    raise ValueError(f"Unknown SSL protocol: {token!r}")
        return v

    @field_validator("ssl_ciphers")
    @classmethod
    def validate_ssl_ciphers(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not _SAFE_CIPHER_RE.match(v):
            raise ValueError("ssl_ciphers contains invalid characters")
        return v


class StreamConfigOut(BaseModel):
    id: str
    redirector_id: str
    name: str
    protocol: str
    listen_port: int
    cs_ip: str
    cs_port: int
    access_control_enabled: bool
    allowed_cidrs: Optional[List[str]]
    ssl_enabled: bool
    ssl_cert_path: Optional[str]
    ssl_key_path: Optional[str]
    ssl_protocols: str
    ssl_ciphers: str
    sni_hostname: Optional[str] = None
    internal_bridge_port: Optional[int] = None
    is_sni_routed: bool = False
    enabled: bool
    deployed: bool
    has_custom_override: bool = False
    filename: str
    created_at: datetime
    updated_at: Optional[datetime]

    model_config = {"from_attributes": True}


class StreamConfigContentUpdate(BaseModel):
    """Payload for PUT /streams/{id}/config — hand-edited nginx file body.

    The content is validated by nginx_config_service.validate_custom_override
    in the route handler, then immediately deployed (test + reload on the
    redirector) so the DB and deployed file stay in sync.
    """
    content: str = Field(..., min_length=1, max_length=32768)


# ---------------------------------------------------------------------------
# SSH operation request/result schemas
# ---------------------------------------------------------------------------

class CheckPortRequest(BaseModel):
    """Typed request body for the check-port endpoint (replaces untyped dict)."""
    port: int = Field(..., ge=1, le=65535)
    protocol: str = Field(default="tcp", pattern="^(tcp|udp|dns)$")


class DeployResult(BaseModel):
    success: bool
    nginx_test_output: str = ""
    nginx_reload_output: str = ""
    stream_module_present: bool = True
    files_written: List[str] = []
    files_deleted: List[str] = []
    message: str = ""


class TestConnectionResult(BaseModel):
    success: bool
    status: str          # "online" | "offline"
    message: str
    stream_module_present: bool = False
    rtt_ms: Optional[float] = None


class ConfigPreview(BaseModel):
    filename: str
    content: str
