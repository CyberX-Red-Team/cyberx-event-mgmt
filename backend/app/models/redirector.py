"""Redirector and StreamConfig ORM models for nginx stream proxy management."""
import enum
import uuid

from sqlalchemy import (
    Column, String, Boolean, Integer, TIMESTAMP, Text, ForeignKey, JSON,
    UniqueConstraint,
)
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship

from app.database import Base


def _new_uuid() -> str:
    return str(uuid.uuid4())


class RedirectorStatus(str, enum.Enum):
    """Connectivity status of a redirector, updated by test-connection and deploy."""
    UNKNOWN = "unknown"
    ONLINE = "online"
    OFFLINE = "offline"
    ISOLATED = "isolated"  # Source instance was deleted; redirector config is orphaned


class StreamProtocol(str, enum.Enum):
    """Protocol for a stream config."""
    TCP = "tcp"
    UDP = "udp"
    DNS = "dns"   # UDP on port 53 + proxy_responses 1


class Redirector(Base):
    """
    A remote nginx redirector server managed via SSH.

    SSH private key and optional passphrase are stored Fernet-encrypted.
    The nginx_stream_dir must already be included in nginx.conf via:
        stream { include /etc/nginx/stream.d/*.conf; }
    This app only writes/deletes files inside stream_dir — never touches nginx.conf.
    """
    __tablename__ = "redirectors"
    __table_args__ = {'extend_existing': True}

    id = Column(String(36), primary_key=True, default=_new_uuid)
    name = Column(String(255), unique=True, nullable=False, index=True)
    current_ip = Column(String(45), nullable=False)
    ssh_port = Column(Integer, nullable=False, default=22)
    ssh_username = Column(String(255), nullable=False)

    # When True, SSH operations use the active event's infrastructure key pair
    # instead of a per-redirector BYOD key (ssh_private_key will be NULL).
    use_infrastructure_key = Column(Boolean, nullable=False, default=False)

    # Fernet-encrypted at rest. Decrypted only in route handler scope, never logged.
    # NULL when use_infrastructure_key=True (event's key is used instead).
    ssh_private_key = Column(Text, nullable=True)
    ssh_key_passphrase = Column(Text, nullable=True)        # nullable — passphrase is optional

    # Directory where individual .conf files are written (must exist on redirector)
    nginx_stream_dir = Column(String(500), nullable=False, default="/etc/nginx/stream.d")

    notes = Column(Text, nullable=True)

    # Link to a CyberX-provisioned cloud instance (NULL for BYOD redirectors)
    instance_id = Column(
        Integer,
        ForeignKey("instances.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
        index=True,
    )
    instance = relationship("Instance", foreign_keys=[instance_id], lazy="noload")

    # Owner — participants own the redirectors they create; admins see all
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    owner = relationship("User", foreign_keys=[owner_id])

    # Visibility — "private" (owner only) or "public" (visible to all participants)
    visibility = Column(String(20), nullable=False, default="private", index=True)

    # Updated by test-connection and deploy operations
    status = Column(String(20), nullable=False, default=RedirectorStatus.UNKNOWN.value)
    os_info = Column(JSON, nullable=True)  # Populated by test-connection: {os, arch, kernel, uptime, ...}
    last_deployed_at = Column(TIMESTAMP(timezone=True), nullable=True)
    last_tested_at = Column(TIMESTAMP(timezone=True), nullable=True)
    # Last reboot requested through the portal (#36): enforces the cooldown
    last_reboot_at = Column(TIMESTAMP(timezone=True), nullable=True)

    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now())
    updated_at = Column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    stream_configs = relationship(
        "StreamConfig",
        back_populates="redirector",
        cascade="all, delete-orphan",
    )

    @property
    def stream_count(self) -> int:
        """Number of associated stream configs (requires eager load)."""
        return len(self.stream_configs) if self.stream_configs is not None else 0

    def __repr__(self):
        return f"<Redirector(id={self.id}, name={self.name!r}, status={self.status})>"


class StreamConfig(Base):
    """
    A single nginx stream server block, written to cyberx_<id>.conf on the redirector.

    Each enabled StreamConfig results in one file in the redirector's stream_dir.
    Disabled StreamConfigs have their file deleted from the remote server.

    SNI routing (two-tier):
        When sni_hostname is set, this stream participates in an SNI router
        that lets multiple streams share one public listen_port (typically 443).
        The outer router (generated per (redirector_id, listen_port) with any
        SNI streams) uses ssl_preread to read $ssl_preread_server_name and
        proxies TCP to 127.0.0.1:<internal_bridge_port>. This stream's own
        file is an "inner terminator" that listens on that loopback port with
        its own legit certificate and bridges to (cs_ip:cs_port). Non-SNI
        streams on other ports are unaffected.
    """
    __tablename__ = "stream_configs"
    __table_args__ = (
        # A given listen_port on a redirector can hold either one legacy
        # (non-SNI) stream or N SNI streams differentiated by hostname.
        # This constraint enforces uniqueness per (listen_port, sni_hostname),
        # where NULL sni_hostname represents "legacy exclusive stream on this
        # port". The collision rule "can't mix NULL with non-NULL on the same
        # port" is enforced in the service layer because SQL NULLs in unique
        # indexes aren't equal to each other.
        UniqueConstraint(
            'redirector_id', 'listen_port', 'sni_hostname',
            name='uq_stream_configs_redirector_port_sni',
        ),
        UniqueConstraint(
            'redirector_id', 'internal_bridge_port',
            name='uq_stream_configs_redirector_bridge_port',
        ),
        {'extend_existing': True},
    )

    id = Column(String(36), primary_key=True, default=_new_uuid)
    redirector_id = Column(
        String(36),
        ForeignKey("redirectors.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    name = Column(String(255), nullable=False)
    protocol = Column(String(10), nullable=False, default=StreamProtocol.TCP.value)
    listen_port = Column(Integer, nullable=False)
    cs_ip = Column(String(255), nullable=False)   # CS teamserver IP or hostname
    cs_port = Column(Integer, nullable=False)

    # SNI routing — when set, this stream is behind the per-port SNI router
    # and listens only on 127.0.0.1:internal_bridge_port. The router matches
    # $ssl_preread_server_name against this hostname exactly and routes the
    # TCP connection to the inner terminator that holds this stream's cert.
    sni_hostname = Column(String(253), nullable=True, index=True)
    # Allocated from SNI_BRIDGE_PORT_RANGE on create, released on delete.
    # Only set when sni_hostname is set.
    internal_bridge_port = Column(Integer, nullable=True)

    # Access control: allow/deny by CIDR
    access_control_enabled = Column(Boolean, nullable=False, default=False)
    allowed_cidrs = Column(JSON, nullable=True)   # list[str], e.g. ["10.0.0.0/8", "1.2.3.4"]

    # SSL/TLS termination (TCP only; ignored for UDP/DNS)
    ssl_enabled = Column(Boolean, nullable=False, default=False)
    ssl_cert_path = Column(String(500), nullable=True)
    ssl_key_path = Column(String(500), nullable=True)
    ssl_protocols = Column(String(100), nullable=False, default="TLSv1.2 TLSv1.3")
    ssl_ciphers = Column(String(200), nullable=False, default="HIGH:!aNULL:!MD5")

    # When set, the generator emits this verbatim instead of rendering from
    # the structured fields. Used by the "View/Edit config" modal to let
    # operators hand-edit the nginx config for advanced cases. Cleared by
    # "Reset to Generated". The authoritative syntax check is nginx -t on
    # the redirector — we only do cheap structural sanity in the service.
    custom_config_override = Column(Text, nullable=True)

    # If False, the .conf file is removed from the remote redirector
    enabled = Column(Boolean, nullable=False, default=False)
    # True when the config file has been deployed to the remote redirector
    deployed = Column(Boolean, nullable=False, default=False)

    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now())
    updated_at = Column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    redirector = relationship("Redirector", back_populates="stream_configs")

    @property
    def filename(self) -> str:
        """Remote filename for this stream config."""
        return f"cyberx_{self.id}.conf"

    @property
    def has_custom_override(self) -> bool:
        """True when this stream has a hand-edited config override."""
        return bool(self.custom_config_override)

    @property
    def is_sni_routed(self) -> bool:
        """True when this stream is behind the per-port SNI router."""
        return bool(self.sni_hostname)

    def __repr__(self):
        return (
            f"<StreamConfig(id={self.id}, name={self.name!r}, "
            f"protocol={self.protocol}, port={self.listen_port})>"
        )
