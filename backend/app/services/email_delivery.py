"""Provider-neutral outgoing email, and delivery through Amazon SES.

email_service builds one OutgoingEmail per message; EmailService._deliver hands
it to SendGrid (converted to a sendgrid Mail) or to SesSender (raw MIME through
SES v2 SendEmail), chosen by settings.EMAIL_PROVIDER.
"""
import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formataddr, formatdate, make_msgid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Message tags carried into every SES event (and SendGrid custom args):
# env keeps staging and production events apart, template names the email.
ENV_TAG = "env"
TEMPLATE_TAG = "template"


@dataclass
class OutgoingAttachment:
    filename: str
    content: bytes
    mimetype: str = "text/plain"


@dataclass
class OutgoingEmail:
    from_email: str
    to_email: str
    subject: str = ""
    from_name: Optional[str] = None
    to_name: Optional[str] = None
    html: Optional[str] = None
    text: Optional[str] = None
    # RFC 8058 one-click unsubscribe target, for optional emails only.
    unsubscribe_url: Optional[str] = None
    attachments: List[OutgoingAttachment] = field(default_factory=list)
    tags: Dict[str, str] = field(default_factory=dict)
    # Validate but don't deliver.
    sandbox: bool = False
    # SendGrid dynamic template (SendGrid only; nothing active uses one).
    sendgrid_template_id: Optional[str] = None
    template_data: Optional[Dict[str, Any]] = None


def email_sandbox_enabled(settings) -> bool:
    return bool(getattr(settings, "EMAIL_SANDBOX_MODE", False) or getattr(settings, "SENDGRID_SANDBOX_MODE", False))


def ses_from_address(email: OutgoingEmail) -> str:
    """FromEmailAddress for SES: "Name <address>" (RFC 2047-encoded when not ASCII).

    SES rewrites the raw message's From header to FromEmailAddress, so a bare
    address here drops the display name the MIME From header carries.
    """
    if not email.from_name:
        return email.from_email
    return formataddr((email.from_name, email.from_email), charset="utf-8")


def unsubscribe_headers(url: Optional[str]) -> List[Tuple[str, str]]:
    if not url:
        return []
    return [("List-Unsubscribe", f"<{url}>"), ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click")]


# ----------------------------------------------------------------------- MIME

def build_mime(email: OutgoingEmail) -> bytes:
    """RFC 5322 message: text + HTML alternatives, unsubscribe headers, attachments.

    Header values containing CR/LF raise ValueError (no header injection).
    """
    msg = EmailMessage()
    msg["From"] = Address(display_name=email.from_name or "", addr_spec=email.from_email)
    msg["To"] = Address(display_name=email.to_name or "", addr_spec=email.to_email)
    msg["Subject"] = email.subject
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = make_msgid(domain=email.from_email.rsplit("@", 1)[-1])
    for name, value in unsubscribe_headers(email.unsubscribe_url):
        msg[name] = value

    if email.text:
        msg.set_content(email.text)
        if email.html:
            msg.add_alternative(email.html, subtype="html")
    else:
        msg.set_content(email.html or "", subtype="html")

    for att in email.attachments:
        maintype, _, subtype = att.mimetype.partition("/")
        msg.add_attachment(att.content, maintype=maintype, subtype=subtype or "octet-stream",
                           filename=att.filename)
    return msg.as_bytes(policy=SMTP)


_TAG_UNSAFE = re.compile(r"[^A-Za-z0-9_.@-]")


def ses_tag_value(value: Any) -> str:
    """SES tag values allow only ASCII letters, digits, _ - . @ (max 256)."""
    cleaned = _TAG_UNSAFE.sub("_", str(value))[:256]
    return cleaned or "none"


# ------------------------------------------------------------------- sending

class SesConfigError(RuntimeError):
    """EMAIL_PROVIDER=ses but a required setting is missing."""


class SesSendError(RuntimeError):
    """SES refused the message."""


class _RateLimiter:
    """Spaces calls at least 1/rate seconds apart (per process)."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def wait(self, rate: float) -> None:
        if not rate or rate <= 0:
            return
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
                now = self._next
            self._next = now + 1.0 / rate


_rate_limiter = _RateLimiter()
_clients: Dict[Tuple[str, str], Any] = {}


def _ses_client(settings):
    key = (settings.AWS_SES_REGION, settings.AWS_SES_ACCESS_KEY_ID)
    client = _clients.get(key)
    if client is None:
        import boto3
        from botocore.config import Config
        client = boto3.client(
            "sesv2",
            region_name=settings.AWS_SES_REGION,
            aws_access_key_id=settings.AWS_SES_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SES_SECRET_ACCESS_KEY,
            # "standard" retries throttling (TooManyRequestsException) and
            # transient errors with backoff.
            config=Config(retries={"mode": "standard", "max_attempts": 5},
                          connect_timeout=5, read_timeout=20),
        )
        _clients[key] = client
    return client


class SesSender:
    def __init__(self, settings, client=None):
        self.settings = settings
        self._client = client

    def _check_config(self) -> None:
        s = self.settings
        missing = [name for name in ("AWS_SES_ACCESS_KEY_ID", "AWS_SES_SECRET_ACCESS_KEY",
                                     "AWS_SES_REGION", "AWS_SES_CONFIGURATION_SET")
                   if not getattr(s, name, "")]
        if missing:
            # The configuration set is required, not optional: IAM can't insist on
            # one, and a send without it produces no bounce/complaint events.
            raise SesConfigError(f"EMAIL_PROVIDER=ses needs {', '.join(missing)}")

    def request(self, email: OutgoingEmail) -> Dict[str, Any]:
        """The SES v2 SendEmail parameters for this message."""
        if email.sendgrid_template_id:
            raise SesSendError("SendGrid dynamic templates can't be sent through SES; "
                               "render the template in the portal instead")
        self._check_config()
        raw = build_mime(email)  # also refuses header injection in the names
        return {
            "FromEmailAddress": ses_from_address(email),
            "Destination": {"ToAddresses": [email.to_email]},
            "Content": {"Raw": {"Data": raw}},
            "ConfigurationSetName": self.settings.AWS_SES_CONFIGURATION_SET,
            "EmailTags": [{"Name": k, "Value": ses_tag_value(v)} for k, v in email.tags.items()],
        }

    async def send(self, email: OutgoingEmail) -> Optional[str]:
        """Send; returns the SES MessageId (None in sandbox mode). Raises on failure."""
        params = self.request(email)  # build (and validate) even in sandbox mode
        if email.sandbox:
            logger.info("[SANDBOX] SES send skipped: to=%s template=%s",
                        email.to_email, email.tags.get(TEMPLATE_TAG))
            return None
        await _rate_limiter.wait(float(self.settings.AWS_SES_MAX_SEND_RATE or 0))
        client = self._client or _ses_client(self.settings)
        try:
            response = await asyncio.to_thread(client.send_email, **params)
        except Exception as exc:  # botocore ClientError and transport errors
            code = getattr(exc, "response", {}).get("Error", {}).get("Code") if hasattr(exc, "response") else None
            raise SesSendError(f"SES {code or type(exc).__name__}: {exc}") from exc
        return response.get("MessageId")
