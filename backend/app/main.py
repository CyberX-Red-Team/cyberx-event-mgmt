"""FastAPI application entry point."""
import asyncio
import logging
import os
import sys
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.config import get_settings


_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


def configure_app_logging() -> None:
    """Send app log records (INFO and up) to stdout, whatever handlers other
    modules attached to the root logger first. Idempotent."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(getattr(h, "_cyberx_stdout", False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        handler._cyberx_stdout = True
        root.addHandler(handler)
from app.middleware.csrf import CSRFMiddleware
from app.api.routes import auth, admin, vpn, email, webhooks, views, event, public, sponsor, user
from app.api.routes import instances as instances_routes, cloud_init as cloud_init_routes, license as license_routes, cloud_init_vpn
from app.api.routes import instance_templates, participant_instances
from app.api.routes import settings as settings_routes
from app.api.routes import admin_actions, participant_actions, admin_keycloak, admin_cpe, participant_cpe
from app.api.routes import admin_tls, participant_tls, admin_roles
from app.api.routes.agent import agent_router, participant_router as agent_participant_router, admin_router as agent_admin_router
from app.api.routes import bot as bot_routes, admin_api_keys, admin_discord_roles
from app.api.routes import email_template_sync as email_template_sync_routes
from app.api.routes import redirectors as redirectors_routes
from app.api.routes import redirectors_pages
from app.api.routes import admin_pages
from app.api.routes import admin_privacy
from app.api.routes import guardian as guardian_routes
from app.api.routes import internal as internal_routes
from app.tasks import start_scheduler, stop_scheduler
from app.utils.encryption import init_encryptor
import base64


# Configure logging. Not logging.basicConfig: it does nothing once the root
# logger has any handler, and importing the routes above already adds one
# (internal.py's job-error collector), which silently dropped every app log
# line (nothing reached the container's stdout, i.e. Cloudflare's logs).
configure_app_logging()

# Silence SQLAlchemy query logging (too verbose)
logging.getLogger('sqlalchemy.engine').setLevel(logging.WARNING)
logging.getLogger('sqlalchemy.pool').setLevel(logging.WARNING)

# Silence passlib bcrypt version warning (known compatibility issue with bcrypt 4.x)
logging.getLogger('passlib.handlers.bcrypt').setLevel(logging.ERROR)

settings = get_settings()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager for startup and shutdown events."""
    # Install memory log handler first — captures all startup messages for the log viewer
    from app.services.log_buffer import install_memory_handler
    install_memory_handler()

    # Startup
    logger.info("CyberX Event Management API starting...")
    logger.info("  Environment: %s", settings.ENVIRONMENT.upper())
    logger.info("  Database: %s", settings.DATABASE_URL.split('@')[1] if '@' in settings.DATABASE_URL else 'configured')
    logger.info("  Session expiry: %d hours", settings.SESSION_EXPIRY_HOURS)
    logger.info("  Bulk email interval: %d minutes", settings.BULK_EMAIL_INTERVAL_MINUTES)

    # Initialize field encryptor
    encryption_key = settings.ENCRYPTION_KEY or settings.SECRET_KEY
    # Ensure key is valid Fernet format (32 URL-safe base64 bytes)
    try:
        # Try to use key as-is first
        init_encryptor(encryption_key)
        logger.info("  Field encryption: Initialized with provided key")
    except Exception:
        # If key is not valid Fernet format, derive one from SECRET_KEY
        logger.warning("  Field encryption: Invalid ENCRYPTION_KEY format, deriving from SECRET_KEY")
        # Derive a Fernet key from SECRET_KEY (hash and encode as base64)
        import hashlib
        key_material = hashlib.sha256(encryption_key.encode()).digest()
        fernet_key = base64.urlsafe_b64encode(key_material)
        init_encryptor(fernet_key.decode())
        logger.info("  Field encryption: Initialized with derived key")

    # Seed required email templates (idempotent — creates if missing, no-op if exists)
    try:
        from app.database import AsyncSessionLocal
        from app.services.template_seeder import seed_required_templates
        async with AsyncSessionLocal() as session:
            await seed_required_templates(session)
        logger.info("  Template seeding: Complete")
    except Exception as e:
        logger.error("  Template seeding: Failed - %s", e)

    # Seed required roles (idempotent — creates if missing, updates system role permissions)
    try:
        from app.database import AsyncSessionLocal
        from app.services.role_seeder import seed_required_roles
        async with AsyncSessionLocal() as session:
            await seed_required_roles(session)
        logger.info("  Role seeding: Complete")
    except Exception as e:
        logger.error("  Role seeding: Failed - %s", e)

    # Encrypt event SSH private keys still stored as plaintext (#149; idempotent)
    try:
        from app.database import AsyncSessionLocal
        from app.services.event_key_encryption import encrypt_plaintext_event_keys
        async with AsyncSessionLocal() as session:
            await encrypt_plaintext_event_keys(session)
        logger.info("  Event SSH key encryption: Complete")
    except Exception as e:
        logger.error("  Event SSH key encryption: Failed - %s", e)

    # Bootstrap default admin user if configured
    # Runs AFTER role seeding so the admin role_id can be assigned
    # Only runs if NO admin users exist in the system (prevents accidental password resets)
    if settings.ADMIN_EMAIL and settings.ADMIN_PASSWORD:
        try:
            from sqlalchemy import select, or_
            from app.database import AsyncSessionLocal
            from app.models.user import User, UserRole
            from app.models.role import Role, BaseType
            from app.utils.security import hash_password

            async with AsyncSessionLocal() as session:
                # Check if ANY admin users exist (by role or is_admin flag)
                result = await session.execute(
                    select(User).where(
                        or_(
                            User.role == UserRole.ADMIN.value,
                            User.is_admin == True
                        )
                    ).limit(1)
                )
                existing_admin = result.scalar_one_or_none()

                if existing_admin:
                    logger.info("  Admin bootstrap: Skipped (admin users already exist)")
                else:
                    # Look up the system Admin role (seeded above)
                    role_result = await session.execute(
                        select(Role).where(
                            Role.base_type == BaseType.ADMIN.value,
                            Role.is_system == True
                        )
                    )
                    admin_role = role_result.scalar_one_or_none()

                    # No admins exist - create the initial admin user
                    logger.info("  Admin bootstrap: No admins found, creating initial admin user...")
                    admin_user = User(
                        email=settings.ADMIN_EMAIL,
                        first_name=settings.ADMIN_FIRST_NAME,
                        last_name=settings.ADMIN_LAST_NAME,
                        country="United States",
                        role=UserRole.ADMIN.value,
                        role_id=admin_role.id if admin_role else None,
                        confirmed="UNKNOWN",  # admins aren't event participants (see admin.py: no admin with participation history)
                        email_status="GOOD",
                        is_admin=True,
                        is_active=True,
                        password_hash=hash_password(settings.ADMIN_PASSWORD),
                    )
                    session.add(admin_user)
                    await session.commit()
                    logger.info("  Admin bootstrap: Created initial admin user %s (role_id=%s)",
                                settings.ADMIN_EMAIL, admin_role.id if admin_role else "legacy")
        except Exception as e:
            logger.error("  Admin bootstrap: Failed - %s", e)
            # Don't fail startup if admin creation fails
    else:
        logger.info("  Admin bootstrap: Skipped (ADMIN_EMAIL not configured)")

    # Archive jobs still marked running belong to a previous process: mark them
    # interrupted so the admin UI offers to resume them.
    try:
        from app.services.archive_job_service import mark_stale_jobs_interrupted
        n = await mark_stale_jobs_interrupted()
        if n:
            logger.warning("  Archive jobs: marked %d interrupted job(s)", n)
    except Exception as e:
        logger.error("  Archive jobs: could not check for interrupted jobs - %s", e)

    # Same for bulk CPE certificate jobs (running them again resumes).
    try:
        from app.services.cpe_job_service import mark_stale_jobs_interrupted as mark_stale_cpe_jobs
        n = await mark_stale_cpe_jobs()
        if n:
            logger.warning("  CPE jobs: marked %d interrupted job(s)", n)
    except Exception as e:
        logger.error("  CPE jobs: could not check for interrupted jobs - %s", e)

    # Start the background scheduler
    # Runs scheduled jobs for email processing, session cleanup, and reminders
    logger.info("  Background scheduler: Starting...")
    try:
        await start_scheduler()
        logger.info("  Background scheduler: Started successfully")
    except Exception as e:
        logger.error("  Background scheduler: Failed to start - %s", e)
        # Don't fail startup if scheduler fails

    # Start the instance sync scheduler
    # Runs scheduled jobs for syncing instance status from cloud providers.
    # In external mode the cron Worker calls the "instance_full_sync" job instead.
    if settings.SCHEDULER_MODE == "external":
        logger.info("  Instance sync scheduler: Skipped (SCHEDULER_MODE=external)")
    else:
        logger.info("  Instance sync scheduler: Starting...")
        try:
            from app.services.instance_sync_scheduler import get_scheduler
            instance_scheduler = get_scheduler()
            instance_scheduler.initialize()
            instance_scheduler.start()
            logger.info("  Instance sync scheduler: Started successfully")
        except Exception as e:
            logger.error("  Instance sync scheduler: Failed to start - %s", e)
            # Don't fail startup if scheduler fails

    yield  # Application runs

    # Shutdown
    logger.info("CyberX Event Management API shutting down...")
    try:
        await stop_scheduler()
        logger.info("  Background scheduler: Stopped")
    except Exception as e:
        logger.error("  Background scheduler: Error during shutdown - %s", e)

    # Shutdown instance sync scheduler
    try:
        from app.services.instance_sync_scheduler import get_scheduler
        instance_scheduler = get_scheduler()
        if instance_scheduler.scheduler is not None:
            instance_scheduler.shutdown()
        logger.info("  Instance sync scheduler: Stopped")
    except Exception as e:
        logger.error("  Instance sync scheduler: Error during shutdown - %s", e)


# Create FastAPI application
app = FastAPI(
    title="CyberX Event Management API",
    description="API for managing CyberX event participants, VPN credentials, and communications",
    version="1.0.0",
    docs_url="/api/docs" if settings.DEBUG else None,  # Disable docs in production
    redoc_url="/api/redoc" if settings.DEBUG else None,
    lifespan=lifespan,
)


# Security headers (defense-in-depth alongside nginx)
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next) -> Response:
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        # Lets the Cloudflare edge Worker tell the app's own 503s (e.g.
        # "Gotenberg not ready") from "container unreachable".
        response.headers["X-CyberX-App"] = "1"
        return response


app.add_middleware(SecurityHeadersMiddleware)

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],  # Restrict methods
    allow_headers=["*"],
)

# CSRF protection
# Exempt endpoints that receive external POSTs (webhooks, public actions)
csrf_exempt_urls = [
    "/api/webhooks/sendgrid",  # SendGrid webhook
    "/api/webhooks/discord",   # Discord OAuth callback
    "/api/webhooks/keycloak",  # Keycloak event listener webhook
    "/api/public/confirm",     # Public confirmation endpoint
    "/api/public/decline",     # Public decline endpoint
    "/future-contact/withdraw",  # Consent withdrawal: signed token; mail clients' one-click POST has no CSRF cookie
    "/surveys/opt-out",        # Survey opt-out: signed token; one-click POST has no CSRF cookie (can only turn surveys off)
    "/health",                 # Health check
    "/api/license/blob",       # VM-facing license endpoint (Bearer token auth)
    "/api/license/queue/acquire",  # VM-facing queue acquire (Bearer token auth)
    "/api/license/queue/release",  # VM-facing queue release (Bearer token auth)
    "/api/agent/*",                # Agent endpoints (Bearer token auth)
    "/api/bot/*",                  # Bot endpoints (Bearer token auth)
    "/api/email-templates/sync/*", # Template sync from CI (Bearer service key, email_templates.write)
    "/api/internal/*",             # Cron/queue Workers (shared-secret header auth)
]

app.add_middleware(
    CSRFMiddleware,
    secret_key=settings.CSRF_SECRET_KEY or settings.SECRET_KEY,
    exempt_urls=csrf_exempt_urls,
    cookie_name="csrf_token",
    cookie_secure=not settings.DEBUG,  # HTTPS only in production
    cookie_samesite="lax",
    cookie_httponly=False,  # JavaScript needs to read this for AJAX requests
    header_name="X-CSRF-Token",
    session_cookie_name="session_token",
)


# Mount static files
static_path = Path(__file__).parent.parent.parent / "frontend" / "static"
if static_path.exists():
    app.mount("/static", StaticFiles(directory=str(static_path)), name="static")


# Include API routers
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(sponsor.router)
app.include_router(vpn.router)
app.include_router(email.router)
app.include_router(webhooks.router)
app.include_router(event.router)
app.include_router(public.router)
app.include_router(user.router)
app.include_router(instances_routes.router)
app.include_router(cloud_init_routes.router)
app.include_router(cloud_init_vpn.router)  # Cloud-init VPN config endpoint
app.include_router(license_routes.router)
app.include_router(instance_templates.router)  # Admin instance templates management
app.include_router(participant_instances.router)  # Participant self-service provisioning
app.include_router(settings_routes.router)  # Admin system settings
app.include_router(admin_actions.router)  # Admin participant actions management
app.include_router(participant_actions.router)  # Participant actions (view & respond)
app.include_router(admin_keycloak.router)  # Admin Keycloak sync management
app.include_router(admin_cpe.router)  # Admin CPE certificate management
app.include_router(participant_cpe.router)  # Participant CPE certificate download
app.include_router(admin_tls.router)  # Admin TLS certificate / CA chain management
app.include_router(admin_roles.router)  # Admin role management
app.include_router(participant_tls.router)  # Participant TLS certificate self-service
app.include_router(agent_router)  # Agent-facing endpoints (Bearer token auth)
app.include_router(agent_participant_router)  # Participant agent task management
app.include_router(agent_admin_router)  # Admin agent task management
app.include_router(bot_routes.router)  # External bot API (Discord verification)
app.include_router(email_template_sync_routes.router)  # CI: event-email-templates repo -> portal
app.include_router(admin_api_keys.router)  # Admin API key management
app.include_router(admin_discord_roles.router)  # Discord role labels (#52)
app.include_router(redirectors_routes.router)   # Redirector REST API
app.include_router(redirectors_pages.router)    # Redirector web UI pages
app.include_router(admin_pages.router)           # Admin pages (logs, etc.)
app.include_router(admin_privacy.router)         # Admin privacy: retention, deletion requests, do-not-invite
app.include_router(guardian_routes.router)       # Parent/guardian pages for linked minors (relationship-based)
app.include_router(guardian_routes.admin_router) # Admin minors view and guardian linking
app.include_router(internal_routes.router)       # Cloudflare cron/queue Workers (secret header; 404 when unset)

# Include view routes (HTML pages)
app.include_router(views.router)


# Health check endpoint
@app.get("/health")
async def health_check():
    """Health check endpoint.

    Reports the app version and the deployed git commit (Render sets
    RENDER_GIT_COMMIT; the Docker image bakes in GIT_COMMIT) so deploy
    workflows can confirm the new build is live.
    Both are already public: the version is in the page footer and the
    repository is public.
    """
    from app.version import VERSION
    return {
        "status": "healthy",
        "version": VERSION,
        # "unknown" rather than "": a deploy that forgot GIT_COMMIT should be obvious.
        "commit": (os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("GIT_COMMIT") or "unknown")[:7],
        # Reported, not enforced: /health stays 200 so a database blip (e.g. the
        # weekly PlanetScale maintenance restart) doesn't stop the container from
        # being marked ready. Use /health/ready to fail on it.
        "database": await _database_status(),
    }


# A public endpoint must not turn into a database load generator: reuse the
# last answer for a few seconds.
_DB_STATUS_TTL_SECONDS = 5.0
_DB_STATUS_TIMEOUT_SECONDS = 2.0
_db_status_cache: tuple[float, str] | None = None


async def _database_status() -> str:
    """"ok" or "unreachable" (SELECT 1 within 2 s), cached for 5 s."""
    global _db_status_cache
    now = asyncio.get_running_loop().time()
    if _db_status_cache and now - _db_status_cache[0] < _DB_STATUS_TTL_SECONDS:
        return _db_status_cache[1]
    from app.database import engine
    try:
        async def _ping():
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        await asyncio.wait_for(_ping(), timeout=_DB_STATUS_TIMEOUT_SECONDS)
        result = "ok"
    except Exception as exc:  # timeout, refused, TLS, auth: all mean "can't serve"
        logger.warning("Health check: database unreachable (%s)", type(exc).__name__)
        result = "unreachable"
    _db_status_cache = (now, result)
    return result


@app.get("/health/ready")
async def readiness_check():
    """503 unless the database answers. For deploy checks and uptime monitors."""
    db = await _database_status()
    body = {"status": "ready" if db == "ok" else "not ready", "database": db}
    return JSONResponse(body, status_code=200 if db == "ok" else 503)


# Redirect unauthenticated browser requests to login
@app.exception_handler(FastAPIHTTPException)
async def http_exception_handler(request, exc):
    """Redirect browser 401s to login page; pass API errors through as JSON."""
    if exc.status_code == 401:
        accept = request.headers.get("accept", "")
        is_browser = "text/html" in accept and not request.url.path.startswith("/api/")
        if is_browser:
            return RedirectResponse(url="/login", status_code=302)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


# Global exception handler
@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """Handle unexpected exceptions."""
    if settings.DEBUG:
        # In debug mode, show the error details
        import traceback
        return JSONResponse(
            status_code=500,
            content={
                "detail": str(exc),
                "traceback": traceback.format_exc()
            }
        )
    else:
        # In production, return a generic error
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"}
        )
