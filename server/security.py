import base64
import hashlib
import hmac
import os
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken


PASSWORD_ITERATIONS = 310_000


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso_after(*, minutes: int = 0, days: int = 0) -> str:
    return (utc_now() + timedelta(minutes=minutes, days=days)).isoformat(timespec="seconds")


def is_expired(value: str) -> bool:
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc) <= utc_now()
    except (TypeError, ValueError):
        return True


def hash_password(password: str, *, allow_insecure_local_demo: bool = False) -> str:
    if len(password) < 10 and not allow_insecure_local_demo:
        raise ValueError("密码至少需要10个字符")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        PASSWORD_ITERATIONS,
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_text, digest_text = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.urlsafe_b64decode(salt_text.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_text.encode("ascii"))
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        return hmac.compare_digest(actual, expected)
    except (TypeError, ValueError):
        return False


def generate_token() -> str:
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def totp_code(secret: str, timestamp: Optional[int] = None) -> str:
    normalized = secret.strip().upper()
    padding = "=" * ((8 - len(normalized) % 8) % 8)
    key = base64.b32decode(normalized + padding, casefold=True)
    counter = int(timestamp if timestamp is not None else time.time()) // 30
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return "{:06d}".format(value)


def verify_totp(secret: str, code: str, window: int = 1) -> bool:
    if not code.isdigit() or len(code) != 6:
        return False
    current = int(time.time())
    return any(hmac.compare_digest(totp_code(secret, current + offset * 30), code) for offset in range(-window, window + 1))


class SecretCipher:
    def __init__(self, db_path: Path) -> None:
        configured = os.environ.get("CVOPS_MASTER_KEY", "").strip()
        if configured:
            key = configured.encode("ascii")
        else:
            configured_path = os.environ.get("CVOPS_MASTER_KEY_FILE", "").strip()
            key_path = Path(configured_path) if configured_path else db_path.parent / ".cvops_master_key"
            if key_path.exists():
                key = key_path.read_bytes().strip()
            else:
                key_path.parent.mkdir(parents=True, exist_ok=True)
                key = Fernet.generate_key()
                key_path.write_bytes(key + b"\n")
                try:
                    key_path.chmod(0o600)
                except OSError:
                    pass
        try:
            self._fernet = Fernet(key)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("CVOPS_MASTER_KEY 不是有效的Fernet密钥") from exc

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, value: str) -> str:
        try:
            return self._fernet.decrypt(value.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError) as exc:
            raise ValueError("密钥密文无法解密") from exc
