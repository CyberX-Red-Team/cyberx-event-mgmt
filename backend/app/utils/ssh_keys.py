"""SSH key generation and public-key helpers."""
import base64
import hashlib
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


def generate_ssh_keypair(comment: str = "cyberx-event") -> tuple[str, str]:
    """
    Generate an ECDSA (P-256) SSH key pair.

    Returns:
        tuple: (public_key_str, private_key_str)
    """
    key = ec.generate_private_key(ec.SECP256R1())

    # Get private key in OpenSSH format
    private_key = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption()
    ).decode('utf-8')

    # Get public key in OpenSSH format
    public_key = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH,
        serialization.PublicFormat.OpenSSH
    ).decode('utf-8')

    # Add comment to public key
    public_key_with_comment = f"{public_key} {comment}"

    return public_key_with_comment, private_key


def parse_public_key(text: str) -> str:
    """Validate a one-line OpenSSH public key and return it trimmed.

    Raises ValueError if it isn't one ("ssh-ed25519 AAAA... comment").
    """
    line = (text or "").strip()
    if not line or "\n" in line or "PRIVATE KEY" in line:
        raise ValueError("Paste a single OpenSSH public key line (for example 'ssh-ed25519 AAAA... name').")
    try:
        serialization.load_ssh_public_key(line.encode())
    except Exception:
        raise ValueError("That isn't a valid OpenSSH public key.")
    return line


def public_key_fingerprint(public_key: Optional[str]) -> Optional[str]:
    """OpenSSH-style SHA256 fingerprint ("SHA256:..."), or None."""
    if not public_key:
        return None
    parts = public_key.split()
    if len(parts) < 2:
        return None
    try:
        blob = base64.b64decode(parts[1])
    except Exception:
        return None
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return f"SHA256:{digest}"
