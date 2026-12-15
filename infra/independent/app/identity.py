"""Password compatibility boundary for a trusted offline migration. No HTTP endpoints.

The caller must obtain the account by trusted ID and commit any replacement with
compare-and-swap. Client input must never select the verifier or account flags.
"""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import Type

_HASH = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1, type=Type.ID)
_OLD = re.compile(r"\$2[aby]\$(?:0[4-9]|1[0-4])\$[./A-Za-z0-9]{53}")


@dataclass(frozen=True)
class Account:
    user_id: UUID
    verifier: str = field(repr=False)
    confirmed: bool
    restricted_until: datetime | None = None
    deleted: bool = False
    anonymous: bool = False
    mfa: bool = False


@dataclass(frozen=True)
class Login:
    user_id: UUID
    replacement: str | None = field(repr=False, default=None)


def authenticate(account: Account, password: str) -> Login | None:
    if (
        not account.confirmed
        or account.deleted
        or account.anonymous
        or account.mfa
        or (
            account.restricted_until is not None
            and account.restricted_until > datetime.now(UTC)
        )
        or not isinstance(password, str)
        or not password
    ):
        return None
    try:
        raw = password.encode("utf-8")
        if len(raw) > 1024:
            return None
        if _OLD.fullmatch(account.verifier):
            # Reject ambiguous legacy truncation. Never silently truncate a password.
            if len(raw) > 72 or not bcrypt.checkpw(
                raw, account.verifier.encode("ascii")
            ):
                return None
            return Login(account.user_id, _HASH.hash(raw))
        if account.verifier.startswith("$argon2id$") and _HASH.verify(
            account.verifier, raw
        ):
            return Login(
                account.user_id,
                _HASH.hash(raw) if _HASH.check_needs_rehash(account.verifier) else None,
            )
    except (InvalidHashError, VerificationError, ValueError, UnicodeError):
        return None
    return None
