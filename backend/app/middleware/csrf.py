"""Custom CSRF protection middleware compatible with FastAPI/Starlette."""
from typing import List
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response, JSONResponse
import hmac
from itsdangerous import URLSafeTimedSerializer, BadSignature
import secrets


class CSRFMiddleware(BaseHTTPMiddleware):
    """
    CSRF protection middleware for FastAPI/Starlette (double-submit cookie).

    Sets a signed CSRF token cookie and, on state-changing requests, requires the
    same token in the X-CSRF-Token header.

    Lifetime (#32): tokens are checked by signature only, with no age limit, and
    the cookie is a browser-session cookie (no Max-Age). A token must never
    expire partway through a portal session: when it did, every action after
    the cookie lapsed got a 403 and a retry, and pages without the retry failed.
    The session cookie bounds the useful lifetime: a CSRF token is worthless
    without a valid session. The token is rotated whenever the session cookie
    is set or cleared (login and logout), which also prevents login CSRF and
    token fixation.
    """
    
    def __init__(
        self,
        app,
        secret_key: str,
        exempt_urls: List[str] = None,
        cookie_name: str = "csrf_token",
        header_name: str = "X-CSRF-Token",
        cookie_secure: bool = True,
        cookie_samesite: str = "lax",
        cookie_httponly: bool = False,
        cookie_path: str = "/",
        session_cookie_name: str = "session_token",
    ):
        """
        Initialize CSRF middleware.
        
        Args:
            app: The ASGI application
            secret_key: Secret key for signing tokens
            exempt_urls: List of URL paths exempt from CSRF checks
            cookie_name: Name of the CSRF cookie
            header_name: Name of the CSRF header
            cookie_secure: Whether to set Secure flag on cookie
            cookie_samesite: SameSite cookie policy
            cookie_httponly: Whether to set HttpOnly flag
            cookie_path: Cookie path
            session_cookie_name: Session cookie whose Set-Cookie (login or
                logout) triggers a new CSRF token
        """
        super().__init__(app)
        self.secret_key = secret_key
        self.exempt_urls = exempt_urls or []
        self.cookie_name = cookie_name
        self.header_name = header_name
        self.cookie_secure = cookie_secure
        self.cookie_samesite = cookie_samesite
        self.cookie_httponly = cookie_httponly
        self.cookie_path = cookie_path
        self.session_cookie_name = session_cookie_name
        self.serializer = URLSafeTimedSerializer(secret_key)
    
    def _generate_token(self) -> str:
        """Generate a new CSRF token."""
        random_value = secrets.token_urlsafe(32)
        return self.serializer.dumps(random_value)
    
    def _validate_token(self, token: str) -> bool:
        """
        Validate a CSRF token by its signature only (no age limit; see class docstring).

        Args:
            token: The token to validate

        Returns:
            True if valid, False otherwise
        """
        try:
            self.serializer.loads(token)
            return True
        except (BadSignature, Exception):
            return False
    
    def _is_exempt(self, path: str) -> bool:
        """Check if a path is exempt from CSRF protection."""
        for exempt_pattern in self.exempt_urls:
            # Handle wildcard patterns (e.g., "/api/webhooks/*")
            if exempt_pattern.endswith("/*"):
                prefix = exempt_pattern[:-2]  # Remove "/*"
                if path.startswith(prefix):
                    return True
            # Handle exact match
            elif path == exempt_pattern:
                return True
        return False
    
    def _requires_csrf_check(self, method: str) -> bool:
        """Check if HTTP method requires CSRF validation."""
        return method.upper() in ["POST", "PUT", "DELETE", "PATCH"]
    
    def _set_csrf_cookie(self, response: Response, token: str, needed: bool):
        """Attach a fresh CSRF cookie to the response if one was generated."""
        if not needed:
            return
        # No Max-Age/Expires: a browser-session cookie, so it can't lapse mid-session.
        cookie_value = f"{self.cookie_name}={token}; Path={self.cookie_path}"
        if self.cookie_secure:
            cookie_value += "; Secure"
        if self.cookie_samesite:
            cookie_value += f"; SameSite={self.cookie_samesite}"
        if self.cookie_httponly:
            cookie_value += "; HttpOnly"
        response.headers.append("Set-Cookie", cookie_value)

    async def dispatch(self, request: Request, call_next):
        """Process request with CSRF protection."""
        # Get or create CSRF token, regenerating if expired
        csrf_token = request.cookies.get(self.cookie_name)
        new_token_needed = False

        if not csrf_token:
            csrf_token = self._generate_token()
            new_token_needed = True
        elif not self._validate_token(csrf_token):
            # Token exists but is expired/invalid — regenerate
            csrf_token = self._generate_token()
            new_token_needed = True
        
        # Check if request requires CSRF validation
        if (
            self._requires_csrf_check(request.method)
            and not self._is_exempt(request.url.path)
        ):
            # Get token from header or form data
            token_from_header = request.headers.get(self.header_name)

            # Validate token
            if not token_from_header:
                resp = JSONResponse(
                    status_code=403,
                    content={"detail": "CSRF token missing"}
                )
                self._set_csrf_cookie(resp, csrf_token, new_token_needed)
                return resp

            if not self._validate_token(token_from_header):
                resp = JSONResponse(
                    status_code=403,
                    content={"detail": "CSRF token invalid or expired"}
                )
                self._set_csrf_cookie(resp, csrf_token, new_token_needed)
                return resp

            # Verify token matches cookie
            if not hmac.compare_digest(token_from_header, csrf_token):
                resp = JSONResponse(
                    status_code=403,
                    content={"detail": "CSRF token mismatch"}
                )
                self._set_csrf_cookie(resp, csrf_token, new_token_needed)
                return resp

        # Process request
        response = await call_next(request)
        if self._sets_session_cookie(response):
            # Login or logout: start the new session (or anonymous state) with a new token.
            csrf_token = self._generate_token()
            new_token_needed = True
        self._set_csrf_cookie(response, csrf_token, new_token_needed)
        return response

    def _sets_session_cookie(self, response: Response) -> bool:
        """True if the response sets or clears the session cookie (login or logout)."""
        prefix = f"{self.session_cookie_name}=".lower()
        return any(
            value.lstrip().lower().startswith(prefix)
            for value in response.headers.getlist("set-cookie")
        )
