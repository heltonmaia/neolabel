"""Emergency email-code access (break-glass v2).

Only settings.EMERGENCY_ADMIN_EMAIL is eligible. A 6-digit, single-use,
short-lived code is emailed (via services.email) and verified here; success
mints a normal admin session. Independent of Google and of allowlist.json.
"""
from __future__ import annotations

import hmac
import logging
import secrets
import threading
from datetime import datetime, timedelta, timezone

from app.core import storage
from app.core.config import settings
from app.core.security import hash_emergency_code
from app.schemas.user import UserRecord, UserRole
from app.services import email as email_service
from app.services import user as user_service

log = logging.getLogger("neolabel")

_LOCK = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_admin_email(email: str) -> bool:
    admin = (settings.EMERGENCY_ADMIN_EMAIL or "").strip().lower()
    return bool(admin) and (email or "").strip().lower() == admin


def _cooldown(record: dict) -> timedelta:
    """How long after `record` was issued the next code may be generated.

    The base cooldown doubles for every EMERGENCY_CODE_MAX_ATTEMPTS wrong
    guesses made since the last successful login (`failures`, carried from
    code to code), up to EMERGENCY_CODE_MAX_COOLDOWN_SECONDS. A fixed 60 s
    window let an attacker try 5 codes a minute forever — about 0.7% a day
    of guessing a 6-digit code.
    """
    base = settings.EMERGENCY_CODE_COOLDOWN_SECONDS
    strikes = int(record.get("failures", 0)) // max(1, settings.EMERGENCY_CODE_MAX_ATTEMPTS)
    ceiling = max(base, settings.EMERGENCY_CODE_MAX_COOLDOWN_SECONDS)
    return timedelta(seconds=min(ceiling, base * 2 ** min(strikes, 32)))


def request_code(email: str) -> None:
    """If `email` is the emergency admin and no fresh code is within the
    cooldown window, generate + store + email a new 6-digit code. Returns
    nothing so the endpoint responds identically for any email."""
    if not _is_admin_email(email):
        return
    code: str | None = None
    with _LOCK:
        failures = 0
        existing = storage.load_emergency_code()
        if existing:
            created = datetime.fromisoformat(existing["created_at"])
            failures = int(existing.get("failures", 0))
            remaining = _cooldown(existing) - (_now() - created)
            if remaining > timedelta(0):
                if failures:
                    # The caller gets the same generic answer either way, so
                    # this line is the only trace of why no email went out.
                    log.warning(
                        "emergency code: request withheld for another %d s "
                        "(%d wrong guesses on record; delete emergency_code.json "
                        "in DATA_DIR to reset)",
                        int(remaining.total_seconds()),
                        failures,
                    )
                return
        admin = settings.EMERGENCY_ADMIN_EMAIL.strip().lower()
        code = f"{secrets.randbelow(10**6):06d}"
        storage.save_emergency_code(
            {
                "email": admin,
                "code_hash": hash_emergency_code(code),
                "expires_at": (
                    _now() + timedelta(minutes=settings.EMERGENCY_CODE_TTL_MINUTES)
                ).isoformat(),
                "attempts": 0,
                "failures": failures,
                "created_at": _now().isoformat(),
            }
        )
    if code is not None:
        try:
            email_service.send_emergency_code(admin, code)
        except Exception:  # noqa: BLE001 - never leak send status to the caller
            log.exception("emergency code: failed to send email")


def verify_code(email: str, code: str) -> UserRecord | None:
    """Validate a submitted code. On success burn it and return the admin
    user (provisioned if needed). On failure count the attempt; once attempts
    are exhausted the record is merely blocked, not deleted, so
    request_code's cooldown (keyed on the record's created_at) keeps
    withholding a fresh code instead of letting an attacker burn-and-retry
    at network speed. Every wrong guess also adds to `failures`, which
    outlives the code and lengthens the cooldown before the next one (see
    `_cooldown`); only a success clears it. Returns None on any failure."""
    with _LOCK:
        stored = storage.load_emergency_code()
        if not stored or not _is_admin_email(email):
            return None
        if _now() >= datetime.fromisoformat(stored["expires_at"]):
            # An expired record that carries wrong guesses is the only memory
            # of them: deleting it would hand the attacker a fresh start.
            if not stored.get("failures"):
                storage.delete_emergency_code()
            return None
        if stored.get("attempts", 0) >= settings.EMERGENCY_CODE_MAX_ATTEMPTS:
            return None
        if hmac.compare_digest(stored["code_hash"], hash_emergency_code(code)):
            storage.delete_emergency_code()
            return user_service.get_or_provision_google_user(
                email=settings.EMERGENCY_ADMIN_EMAIL.strip().lower(),
                name=None,
                google_sub=None,
                role=UserRole.admin,
            )
        stored["attempts"] = stored.get("attempts", 0) + 1
        stored["failures"] = stored.get("failures", 0) + 1
        storage.save_emergency_code(stored)
        return None
