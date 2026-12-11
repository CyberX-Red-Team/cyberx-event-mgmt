"""SQLAlchemy models."""
from app.models.role import Role, BaseType
from app.models.user import User, UserRole
from app.models.vpn import VPNCredential
from app.models.vpn_import_job import VPNImportJob, VPNImportJobStatus
from app.models.vpn_delete_job import VPNDeleteJob, VPNDeleteJobMode, VPNDeleteJobStatus
from app.models.session import Session
from app.models.audit_log import AuditLog, EmailEvent, VPNRequest
from app.models.event import Event, EventParticipation, ParticipationStatus
from app.models.email_template import EmailTemplate
from app.models.email_queue import EmailQueue, EmailBatchLog, EmailQueueStatus
from app.models.email_workflow import EmailWorkflow, WorkflowTriggerEvent
from app.models.app_setting import AppSetting
from app.models.cloud_init_template import CloudInitTemplate
from app.models.instance_template import InstanceTemplate
from app.models.instance import Instance
from app.models.license import LicenseProduct, LicenseToken, LicenseSlot
from app.models.password_sync_queue import PasswordSyncQueue, SyncOperation
from app.models.cpe_certificate import CPECertificate, CertificateStatus
from app.models.tls_certificate import CAChain, CAChainStatus, TLSCertificate, TLSCertificateStatus
from app.models.agent_task import AgentTask
from app.models.service_api_key import ServiceAPIKey
from app.models.invite_suppression import InviteSuppression
from app.models.guardian_consent import GuardianConsent, GuardianLinkStatus, GuardianRelationship
from app.models.archive_job import ArchiveJob, ArchiveJobStatus  # noqa: F401
from app.models.cpe_job import CPEJob, CPEJobKind, CPEJobStatus  # noqa: F401
from app.models.discord_role import DiscordRole, DiscordRoleAssignment, DiscordRoleScope  # noqa: F401
from app.models.redirector import (  # noqa: F401
    Redirector, StreamConfig, RedirectorStatus, StreamProtocol,
)

__all__ = [
    "ArchiveJob",
    "ArchiveJobStatus",
    "CPEJob",
    "CPEJobKind",
    "CPEJobStatus",
    "Role",
    "BaseType",
    "User",
    "UserRole",
    "VPNCredential",
    "VPNImportJob",
    "VPNImportJobStatus",
    "VPNDeleteJob",
    "VPNDeleteJobMode",
    "VPNDeleteJobStatus",
    "Session",
    "AuditLog",
    "EmailEvent",
    "VPNRequest",
    "Event",
    "EventParticipation",
    "ParticipationStatus",
    "EmailTemplate",
    "EmailQueue",
    "EmailBatchLog",
    "EmailQueueStatus",
    "EmailWorkflow",
    "WorkflowTriggerEvent",
    "AppSetting",
    "CloudInitTemplate",
    "InstanceTemplate",
    "Instance",
    "LicenseProduct",
    "LicenseToken",
    "LicenseSlot",
    "PasswordSyncQueue",
    "SyncOperation",
    "CPECertificate",
    "CertificateStatus",
    "CAChain",
    "CAChainStatus",
    "TLSCertificate",
    "TLSCertificateStatus",
    "AgentTask",
    "ServiceAPIKey",
    "InviteSuppression",
    "GuardianConsent",
    "GuardianLinkStatus",
    "GuardianRelationship",
    "Redirector",
    "StreamConfig",
    "RedirectorStatus",
    "StreamProtocol",
]
