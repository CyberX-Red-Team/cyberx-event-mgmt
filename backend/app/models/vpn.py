"""VPN Credential model."""
from sqlalchemy import Column, Integer, String, Boolean, TIMESTAMP, ForeignKey, Text, Index
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship
from app.database import Base


class VPNCredential(Base):
    """VPN Credential model - replaces VPN Configs V2 SharePoint list."""

    __tablename__ = "vpn_credentials"

    # Primary Key
    id = Column(Integer, primary_key=True, index=True)

    # Migration tracking
    sharepoint_id = Column(String(50), unique=True, nullable=True)

    # IP Addresses (comma-separated: IPv4, IPv6 link-local, IPv6 global)
    interface_ip = Column(Text, nullable=False)  # Full string: "10.20.200.149,fd00:a:14:c8:95::95,..."
    ipv4_address = Column(String(50), nullable=True)    # Extracted: 10.20.200.149
    ipv6_local = Column(String(100), nullable=True)     # Extracted: fd00:a:14:c8:95::95
    ipv6_global = Column(String(100), nullable=True)    # Extracted: fd00:a:14:c8:95:ffff:a14:c895

    # WireGuard Keys (base64 encoded)
    private_key = Column(Text, nullable=False)
    preshared_key = Column(Text, nullable=True)  # Optional: provides post-quantum security

    # VPN Configuration
    endpoint = Column(String(100), nullable=False)  # "216.208.235.11:51020"
    key_type = Column(String(20), nullable=False)   # cyber/kinetic

    # Optional fields from original config (NULL if not present - preserves exact structure)
    mtu = Column(String(10), nullable=True)  # MTU from original config
    dns = Column(Text, nullable=True)  # DNS servers from original config
    public_key = Column(Text, nullable=True)  # Server public key from original config
    allowed_ips = Column(Text, nullable=True)  # AllowedIPs from original config
    persistent_keepalive = Column(String(10), nullable=True)  # PersistentKeepalive from original config
    table = Column(String(20), nullable=True)  # Table from original config (routing table number or "off")
    save_config = Column(String(10), nullable=True)  # SaveConfig from original config (true/false)
    fwmark = Column(String(20), nullable=True)  # FwMark from original config (firewall mark)

    # Assignment
    assignment_type = Column(String(30), default="USER_REQUESTABLE", nullable=False)  # USER_REQUESTABLE, INSTANCE_AUTO_ASSIGN, RESERVED
    assigned_to_username = Column(String(255), nullable=True)
    assigned_to_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    assigned_to_email = Column(String(255), nullable=True)  # Snapshot: survives user deletion
    assigned_to_name = Column(String(500), nullable=True)   # Snapshot: survives user deletion
    assigned_at = Column(TIMESTAMP(timezone=True), nullable=True)
    assigned_to_instance_id = Column(Integer, ForeignKey('instances.id', ondelete='SET NULL'), nullable=True)
    assigned_instance_at = Column(TIMESTAMP(timezone=True), nullable=True)

    # Tracking
    file_hash = Column(String(64), nullable=True)
    r2_key = Column(String(500), nullable=True)  # R2 object key for raw config file
    file_id = Column(String(50), nullable=True)
    run_id = Column(String(100), nullable=True)
    request_batch_id = Column(String(50), nullable=True)  # Tracks which request batch this VPN was assigned in

    # Event pool (#46). Every imported row belongs to one event; assignment
    # only draws from the event's own pool. NULL = unscoped (imported before
    # pools were per event, or its event was hard-deleted): never assigned,
    # visible on the VPN page until an admin attributes or deletes it.
    # SET NULL, not CASCADE: a DB cascade would leave the R2 config files.
    event_id = Column(Integer, ForeignKey('events.id', ondelete='SET NULL'), nullable=True)

    # Status
    is_available = Column(Boolean, default=True)
    is_active = Column(Boolean, default=True)

    # Timestamps
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now())
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now())

    # Relationships
    assigned_to_user = relationship("User", backref="vpn_credentials", foreign_keys=[assigned_to_user_id])
    assigned_to_instance = relationship("Instance", backref="vpn_credentials", foreign_keys=[assigned_to_instance_id])
    # No backref: a backref on Event would make session.delete(event) load
    # the event's whole pool.
    event = relationship("Event", foreign_keys=[event_id])

    # Indexes
    __table_args__ = (
        Index('idx_vpn_assigned_to_user_id', 'assigned_to_user_id'),
        Index('idx_vpn_is_available', 'is_available'),
        Index('idx_vpn_key_type', 'key_type'),
        Index('idx_vpn_assigned_to_username', 'assigned_to_username'),
        Index('idx_vpn_request_batch_id', 'request_batch_id'),
        Index('idx_vpn_assignment_type', 'assignment_type'),
        Index('idx_vpn_assigned_to_instance_id', 'assigned_to_instance_id'),
        Index('idx_vpn_event_pool', 'event_id', 'assignment_type', 'is_available'),
    )

    def __repr__(self):
        return f"<VPNCredential(id={self.id}, ip={self.ipv4_address}, type={self.key_type}, available={self.is_available})>"
