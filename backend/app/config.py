"""Application configuration management."""
from pydantic import field_validator
from pydantic_settings import BaseSettings
from functools import lru_cache
import subprocess
import logging


class Settings(BaseSettings):
    """Application settings."""

    # Database
    DATABASE_URL: str

    @property
    def async_database_url(self) -> str:
        """Get DATABASE_URL with asyncpg driver for async SQLAlchemy.

        Converts postgresql:// to postgresql+asyncpg:// automatically.
        This allows flexibility in how the DATABASE_URL is provided.
        """
        if self.DATABASE_URL.startswith("postgresql://"):
            return self.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
        return self.DATABASE_URL

    # Database engine tuning (defaults reproduce the pre-migration engine exactly;
    # see docs/CLOUDFLARE_MIGRATION.md for the PlanetScale values)
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 50
    DB_POOL_RECYCLE_SECONDS: int = -1  # -1 = never recycle (SQLAlchemy default)
    DB_POOL_TIMEOUT_SECONDS: int = 30
    # "" = leave TLS to the URL/driver default (current behaviour);
    # "require" = encrypt, no certificate check; "verify-full" = verify CA + hostname
    DB_SSL_MODE: str = ""
    DB_SSL_ROOT_CERT: str = ""  # CA bundle path for verify-full; "" = system trust store
    # True when connecting through a transaction-mode pooler (PgBouncer):
    # disables asyncpg's own statement cache and uses unique prepared-statement names
    DB_PGBOUNCER_MODE: bool = False
    DB_APPLICATION_NAME: str = ""  # shown in pg_stat_activity / PlanetScale Insights

    # Scheduling: "apscheduler" runs all periodic jobs in-process (current behaviour);
    # "external" registers none of them and expects the Cloudflare cron Worker to call
    # /api/internal/jobs/{name}. One-shot jobs (invitation emails) stay in-process either way.
    SCHEDULER_MODE: str = "apscheduler"
    # Shared secret for /api/internal/* (cron Worker, queue consumer). Empty = endpoints disabled (404).
    INTERNAL_API_SECRET: str = ""

    # Sidecar containers (Gotenberg, step-ca): "render" (Render API) or "cloudflare"
    # (Cloudflare Containers via the portal Worker; only valid inside the Cloudflare portal)
    SIDECAR_PROVIDER: str = "render"
    CLOUDFLARE_SIDECAR_URL: str = ""  # sidecar control API, http://sidecars.cyberx.internal on the Cloudflare portal

    @field_validator("SCHEDULER_MODE", mode="before")
    @classmethod
    def _check_scheduler_mode(cls, v):
        # A typo must not silently fall back to APScheduler while the cron
        # Worker also runs the jobs (everything would run twice).
        mode = str(v).strip().lower()
        if mode not in ("apscheduler", "external"):
            raise ValueError(f"SCHEDULER_MODE must be 'apscheduler' or 'external', got {v!r}")
        return mode

    @field_validator("SIDECAR_PROVIDER", mode="before")
    @classmethod
    def _check_sidecar_provider(cls, v):
        provider = str(v).strip().lower()
        if provider not in ("render", "cloudflare"):
            raise ValueError(f"SIDECAR_PROVIDER must be 'render' or 'cloudflare', got {v!r}")
        return provider

    @field_validator("EMAIL_PROVIDER", mode="before")
    @classmethod
    def _check_email_provider(cls, v):
        # A typo must not silently keep sending through the other provider.
        provider = str(v).strip().lower()
        if provider not in ("sendgrid", "ses"):
            raise ValueError(f"EMAIL_PROVIDER must be 'sendgrid' or 'ses', got {v!r}")
        return provider

    # Application
    ENVIRONMENT: str = "development"  # development, staging, or production
    SECRET_KEY: str = ""  # Required for web service, optional for scripts
    CSRF_SECRET_KEY: str = ""  # If empty, uses SECRET_KEY
    ENCRYPTION_KEY: str = ""  # Field-level encryption key (Fernet), if empty uses SECRET_KEY
    DEBUG: bool = False
    ALLOWED_HOSTS: str = "localhost,127.0.0.1"
    CORS_ORIGINS: list[str] = ["http://localhost:3000", "http://localhost:8000"]
    FRONTEND_URL: str = "http://localhost:8000"  # Base URL for frontend links in emails

    # Default Admin User (optional - for automatic bootstrapping on startup)
    ADMIN_EMAIL: str = ""  # If set, creates/updates admin user on startup
    ADMIN_PASSWORD: str = ""  # Required if ADMIN_EMAIL is set
    ADMIN_FIRST_NAME: str = "Admin"
    ADMIN_LAST_NAME: str = "User"

    # SendGrid (optional - only needed for sending emails)
    SENDGRID_API_KEY: str = ""
    SENDGRID_FROM_EMAIL: str = ""
    SENDGRID_FROM_NAME: str = "CyberX Red Team"
    SENDGRID_SANDBOX_MODE: bool = False  # Enable to validate emails without sending
    SENDGRID_WEBHOOK_VERIFICATION_KEY: str = ""  # Verification key for webhook signature validation
    TEST_EMAIL_OVERRIDE: str = ""  # If set, all emails go to this address instead

    # Email delivery provider: "sendgrid" (default) or "ses" (Amazon SES v2).
    # Sender address/name still come from SENDGRID_FROM_EMAIL / SENDGRID_FROM_NAME.
    EMAIL_PROVIDER: str = "sendgrid"
    # Validate-but-don't-deliver for any provider (SENDGRID_SANDBOX_MODE also enables it).
    EMAIL_SANDBOX_MODE: bool = False
    # Amazon SES (only when EMAIL_PROVIDER=ses). One IAM user per environment,
    # allowed only ses:SendEmail as the From address through this environment's
    # configuration set, so every send must name the set.
    AWS_SES_ACCESS_KEY_ID: str = ""
    AWS_SES_SECRET_ACCESS_KEY: str = ""
    AWS_SES_REGION: str = "us-east-2"
    AWS_SES_CONFIGURATION_SET: str = ""  # cyberx-production / cyberx-staging
    AWS_SES_MAX_SEND_RATE: float = 10.0  # messages/second; the account allows 14

    # PowerDNS (optional - only needed if using PowerDNS integration)
    POWERDNS_API_URL: str = ""
    POWERDNS_USERNAME: str = ""
    POWERDNS_PASSWORD: str = ""
    POWERDNS_API_KEY: str = ""          # API key for zone operations (created in PowerDNS-Admin UI)
    POWERDNS_ACCOUNT_NAME: str = "cyberx"  # Account to auto-assign users to on first login

    # Render API (optional - for sidecar lifecycle management)
    RENDER_API_KEY: str = ""
    RENDER_OWNER_ID: str = ""  # Render owner ID for creating new services
    RENDER_REPO_URL: str = ""  # GitHub repo URL for creating new Render services (e.g. https://github.com/org/repo)
    GOTENBERG_RENDER_SERVICE_ID: str = ""

    # step-ca Configuration (optional - for TLS certificate issuance)
    STEPCA_DEFAULT_DURATION: str = "2160h"  # 90 days
    STEPCA_PROVISIONER_PASSWORD: str = ""
    STEPCA_CA_FILES_R2_PREFIX: str = "tls/ca-chains"

    # VPN Server Configuration (optional - only needed if using VPN features)
    VPN_SERVER_PUBLIC_KEY: str = ""
    VPN_SERVER_ENDPOINT: str = ""
    VPN_DNS_SERVERS: str = "10.20.200.1"
    VPN_ALLOWED_IPS: str = "10.0.0.0/8,fd00:a::/32"

    # VPN Import (background job for ZIP imports of WireGuard configs)
    VPN_IMPORT_MAX_FILE_SIZE_MB: int = 20  # Reject staged uploads above this size
    VPN_IMPORT_RETENTION_DAYS: int = 30  # Auto-delete completed/failed jobs older than this
    VPN_IMPORT_R2_PARALLELISM: int = 10  # Concurrent R2 uploads per chunk

    # Session Configuration
    SESSION_EXPIRY_HOURS: int = 24
    # Unused since #32 (CSRF tokens no longer expire on their own; the session
    # cookie bounds them). Kept so an existing env var or .env entry still loads.
    CSRF_TOKEN_MAX_AGE: int = 0

    # Email Job
    BULK_EMAIL_INTERVAL_MINUTES: int = 45

    # OpenStack Integration (optional - only needed for instance provisioning)
    OS_AUTH_URL: str = ""
    OS_AUTH_TYPE: str = "v3applicationcredential"  # or "password"
    OS_APPLICATION_CREDENTIAL_ID: str = ""
    OS_APPLICATION_CREDENTIAL_SECRET: str = ""
    OS_USERNAME: str = ""
    OS_PASSWORD: str = ""
    OS_PROJECT_NAME: str = ""
    OS_USER_DOMAIN_NAME: str = "Default"
    OS_PROJECT_DOMAIN_NAME: str = "Default"
    OS_NOVA_URL: str = ""      # Optional, auto-discovered from Keystone catalog
    OS_NEUTRON_URL: str = ""   # Optional, auto-discovered from Keystone catalog
    OS_GLANCE_URL: str = ""    # Optional, auto-discovered from Keystone catalog

    # Default Instance Configuration (optional - can be overridden per-request)
    OS_DEFAULT_FLAVOR_ID: str = ""
    OS_DEFAULT_IMAGE_ID: str = ""
    OS_DEFAULT_NETWORK_ID: str = ""
    OS_DEFAULT_KEY_NAME: str = ""

    # DigitalOcean Integration (optional - only needed for DO provisioning)
    DO_API_TOKEN: str = ""
    DO_DEFAULT_REGION: str = "nyc1"
    DO_DEFAULT_SIZE: str = "s-1vcpu-1gb"
    DO_DEFAULT_IMAGE: str = "ubuntu-22-04-x64"
    DO_SSH_KEY_ID: str = ""  # Optional: DigitalOcean SSH key ID or fingerprint

    # Download Link Generation - Cloudflare R2 (optional)
    R2_ACCOUNT_ID: str = ""
    R2_ACCESS_KEY_ID: str = ""
    R2_SECRET_ACCESS_KEY: str = ""
    R2_BUCKET: str = ""
    R2_CUSTOM_DOMAIN: str = ""
    # Set to R2_BUCKET's exact value to confirm that bucket belongs to THIS
    # environment only. Enables the orphan VPN config sweep (#17), which deletes
    # vpn-configs/ files no credential references; a shared bucket would lose the
    # other environment's files, so it stays off unless the names match.
    R2_SWEEP_BUCKET: str = ""

    # Download Link Generation - nginx secure_link alternative (optional)
    DOWNLOAD_SECRET: str = ""
    DOWNLOAD_BASE_URL: str = ""
    DOWNLOAD_LINK_MODE: str = "r2"     # "r2", "nginx", or "edge" (Cloudflare edge Worker serves from R2)
    DOWNLOAD_LINK_EXPIRY: int = 3600   # Default 1 hour
    CLOUD_INIT_LINK_EXPIRY: int = 14400  # Default 4 hours (cloud-init may run late)

    # CPE Certificate Configuration
    CPE_TEMPLATE_R2_KEY: str = ""           # R2 object key for DOCX template (e.g. "templates/cpe_template.docx")
    CPE_SIGNATURE_1_R2_KEY: str = ""        # R2 object key for first signer's signature image (PNG, transparent bg)
    CPE_SIGNATURE_2_R2_KEY: str = ""        # R2 object key for second signer's signature image (PNG, transparent bg)
    CPE_SIGNER_1_NAME: str = ""             # First signer name+title (e.g. "Wes Spencer / Director")
    CPE_SIGNER_2_NAME: str = ""             # Second signer name+title (e.g. "Yves Manzi / Lead Instructor")
    CPE_CONVERSION_MODE: str = "gotenberg"  # "gotenberg" or "libreoffice"
    GOTENBERG_URL: str = ""                 # e.g. "http://gotenberg:3000"
    CPE_HOURS_DEFAULT: float = 32.0

    # Cloud-Init Template Variables
    # Note: License server URL is derived from FRONTEND_URL + "/api/license"
    # Note: license_token is auto-generated per-instance (no config needed)

    # Keycloak Integration (optional - only needed for Keycloak SSO sync)
    KEYCLOAK_URL: str = ""  # e.g. https://auth.cyberxredteam.org
    KEYCLOAK_REALM: str = "cyberx"
    KEYCLOAK_ADMIN_CLIENT_ID: str = "admin-cli"
    KEYCLOAK_ADMIN_CLIENT_SECRET: str = ""
    KEYCLOAK_USER_GROUPS: str = ""  # Comma-separated group names for synced users (e.g. "cyberx-users,participants")
    KEYCLOAK_WEBHOOK_SECRET: str = ""  # HMAC secret for verifying inbound Keycloak webhooks
    KEYCLOAK_WEBHOOK_DEBUG: bool = False  # Log raw webhook payloads for debugging

    # Discord Integration (optional - for per-event invite links)
    DISCORD_INVITE_ENABLED: bool = False  # Master toggle
    BOT_API_KEY: str = ""  # Shared secret for external bot API access

    # Password Sync to Keycloak
    PASSWORD_SYNC_ENABLED: bool = False  # Master toggle for Keycloak sync job
    PASSWORD_SYNC_INTERVAL_MINUTES: int = 5
    PASSWORD_SYNC_MAX_RETRIES: int = 5

    # Instance Agent Configuration
    AGENT_TASK_TIMEOUT_MINUTES: int = 10
    AGENT_HEARTBEAT_STALE_MINUTES: int = 2
    AGENT_TRUST_PROXY_HEADERS: bool = False  # Trust X-Forwarded-For (set True on Render)

    # Invitation Reminder Configuration
    REMINDER_1_ENABLED: bool = False
    REMINDER_1_DAYS_AFTER_INVITE: int = 7  # First reminder: 7 days after initial invitation
    REMINDER_1_MIN_DAYS_BEFORE_EVENT: int = 14  # Don't send if event is less than 14 days away
    REMINDER_2_ENABLED: bool = False
    REMINDER_2_DAYS_AFTER_INVITE: int = 14  # Second reminder: 14 days after initial invitation
    REMINDER_2_MIN_DAYS_BEFORE_EVENT: int = 7  # Don't send if event is less than 7 days away
    REMINDER_3_ENABLED: bool = False
    REMINDER_3_DAYS_BEFORE_EVENT: int = 3  # Final reminder: 3 days before event starts
    REMINDER_CHECK_INTERVAL_HOURS: int = 24  # How often to check for reminders to send

    # Data retention (periods match the public Privacy Policy; change both together)
    RETENTION_ENABLED: bool = False  # False = the daily job runs as a dry run (counts only)
    RETENTION_INVITEE_MONTHS: int = 12  # Never-registered invitees, after their latest invitation
    RETENTION_INACTIVE_ACCOUNT_MONTHS: int = 24  # Accounts without taking part in an event
    RETENTION_INACTIVE_WARNING_DAYS: int = 30  # Notice sent this long before an inactive account is deleted
    RETENTION_LOG_DAYS: int = 365  # Security logs and email records
    RETENTION_EVENT_CLOSEOUT_DAYS: int = 30  # Remind admins to close out an event this long after it ends
    RETENTION_JOB_HOUR_UTC: int = 3  # Daily retention job time (off-hours)
    RETENTION_BATCH_SIZE: int = 5000  # Rows per DELETE statement for log purges

    # Privacy / consent
    PRIVACY_POLICY_URL: str = "https://cyberxredteam.org/privacy"
    PRIVACY_CONTACT_EMAIL: str = "hello@cyberxredteam.org"
    # Sender identification for email footers (CAN-SPAM / CASL): the default
    # {{org_address}} for every template, and a line in the footer of optional
    # emails (announcements, surveys). Empty = no address line.
    ORG_NAME: str = "CyberX Red Team"
    ORG_ADDRESS: str = ""
    # Transition for the 2027 event: people whose records predate consent collection
    # (no future-contact choice recorded) still get automatic next-event invitations.
    # Turn off once those people have had a chance to record a choice.
    LEGACY_FUTURE_INVITES_ENABLED: bool = True
    # Optional dedicated key for the do-not-invite list hashes. Empty = derived from SECRET_KEY.
    # Changing it (or SECRET_KEY when this is empty) makes existing entries unmatchable.
    INVITE_SUPPRESSION_KEY: str = ""

    # Personal-data export (access requests)
    DATA_EXPORT_LINK_EXPIRY_DAYS: int = 7  # Emailed download links (R2 presigned URLs max out at 7 days)
    DATA_EXPORT_R2_PREFIX: str = "exports/"  # Where emailed export ZIPs are stored
    DATA_EXPORT_RETENTION_DAYS: int = 30  # Stored export ZIPs are deleted after this
    DATA_EXPORT_SELF_SERVICE_HOURS: int = 24  # One self-service (or guardian) export per this many hours

    class Config:
        env_file = ".env"
        case_sensitive = True


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()


def get_version() -> str:
    """
    Get application version string.

    In staging: Returns version with commit hash (e.g., "v1.0.0+abc1234")
    In production: Returns clean version (e.g., "v1.0.0")
    """
    from app.version import VERSION

    settings = get_settings()
    version_str = f"v{VERSION}"

    # Add commit hash in staging environment
    if settings.ENVIRONMENT == "staging":
        import os
        # Container images have no git; they bake GIT_COMMIT in (Render sets RENDER_GIT_COMMIT).
        baked = os.environ.get("GIT_COMMIT") or os.environ.get("RENDER_GIT_COMMIT")
        if baked:
            return f"{version_str}+{baked[:7]}"
        try:
            # Get short commit hash (7 characters)
            commit_hash = subprocess.check_output(
                ["git", "rev-parse", "--short=7", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True
            ).strip()
            version_str = f"{version_str}+{commit_hash}"
        except (subprocess.CalledProcessError, FileNotFoundError):
            # If git is not available or not a git repo, just return version
            logger = logging.getLogger(__name__)
            logger.warning("Could not retrieve git commit hash for version string")

    return version_str
