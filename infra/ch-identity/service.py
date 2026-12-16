"""Private CH session boundary. No external network or signup/recovery fallback."""

import hashlib
import json
import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from identity import _HASH, Account, authenticate
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout
from starlette.concurrency import run_in_threadpool

TIME = 300
MAX_AGE = timedelta(days=7)
POOL = "dbname=ch_accounts host=/db user=ch_login connect_timeout=3"
COLUMNS = "a.id,a.email,a.created_at,a.generation"
ACTIVE = """a.verified AND NOT a.deleted AND NOT a.anonymous AND NOT a.mfa
 AND (a.suspended_until IS NULL OR a.suspended_until<=clock_timestamp())"""
CAPACITY = threading.BoundedSemaphore(2)
NO_CACHE = {"Cache-Control": "private, no-store", "Pragma": "no-cache"}
AUTH = "/auth/v1/"


class Refused(Exception):
    def __init__(self, status=401):
        self.status = status


@asynccontextmanager
async def startup(app):
    # A private restart invalidates all access grants. Refresh still needs a live DB session.
    app.state.key = secrets.token_bytes(64)
    app.state.dummy = Account(uuid4(), _HASH.hash(secrets.token_bytes(32)), True)
    with ConnectionPool(
        POOL,
        min_size=1,
        max_size=4,
        max_waiting=12,
        timeout=3,
        kwargs={"row_factory": dict_row},
        open=False,
    ) as pool:
        pool.open(wait=True, timeout=8)
        app.state.pool = pool
        yield


app = FastAPI(
    lifespan=startup,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
)


def answer(data, status=200):
    return JSONResponse(data, status_code=status, headers=NO_CACHE)


def failure(status):
    return answer(
        {
            "code": status,
            "msg": {
                401: "Invalid login credentials",
                429: "Too many requests",
                400: "Invalid request",
                404: "Not found",
            }.get(status, "Service unavailable"),
        },
        status,
    )


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).digest()


def public(a):
    return {
        "id": str(a["id"]),
        "email": a["email"],
        "created_at": a["created_at"].isoformat(),
        "role": "authenticated",
        "aud": "authenticated",
        "app_metadata": {"provider": "email"},
        "user_metadata": {},
    }


def budget(name):
    # Two fixed-order atomic counters, committed even for failed logins.
    with app.state.pool.connection() as db:
        db.execute(
            "DELETE FROM identity_store.budget WHERE start_at < now() - interval '10 minutes'"
        )
        db.execute("DELETE FROM identity_store.sessions WHERE absolute_end <= now()")
        for label, bound in (("all", 180), ("email/" + name, 8)):
            used = db.execute(
                """INSERT INTO identity_store.budget AS b VALUES (%s,now(),1)
                ON CONFLICT(label) DO UPDATE SET
                  used=CASE WHEN b.start_at<=now()-interval '60 seconds' THEN 1 ELSE b.used+1 END,
                  start_at=CASE WHEN b.start_at<=now()-interval '60 seconds' THEN now() ELSE b.start_at END
                RETURNING used""",
                (digest(label),),
            ).fetchone()["used"]
            if used > bound:
                return False
    return True


def issue(db, account, sid=None, end=None):
    now = datetime.now(UTC)
    until = (
        min(now + timedelta(seconds=TIME), end)
        if end
        else now + timedelta(seconds=TIME)
    )
    if (until - now).total_seconds() < 1:
        raise Refused()
    access = jwt.encode(
        {
            "iss": "ch-identity",
            "aud": "authenticated",
            "role": "authenticated",
            "sub": str(account["id"]),
            "iat": now,
            "exp": until,
            "jti": str(uuid4()),
        },
        app.state.key,
        algorithm="HS256",
    )
    refresh = secrets.token_urlsafe(48)
    vals = (digest(access), digest(refresh), until)
    if sid is None:
        db.execute(
            """INSERT INTO identity_store.sessions
          (access_digest,refresh_digest,valid_until,id,account,generation,absolute_end)
          VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (*vals, uuid4(), account["id"], account["generation"], now + MAX_AGE),
        )
    else:
        db.execute(
            """UPDATE identity_store.sessions SET access_digest=%s,refresh_digest=%s,
              valid_until=%s WHERE id=%s""",
            (*vals, sid),
        )
    return answer(
        {
            "user": public(account),
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": int(until.timestamp()),
            "expires_in": int((until - now).total_seconds()),
            "token_type": "bearer",
        }
    )


def login(body):
    name = body.get("email")
    password = body.get("password")
    if not isinstance(name, str) or not isinstance(password, str) or not password:
        raise Refused(400)
    name = name.strip().lower()
    if not name or len(name) > 320 or "\0" in name or not name.isascii():
        raise Refused(400)
    if not budget(name) or not CAPACITY.acquire(False):
        raise Refused(429)
    try:
        with app.state.pool.connection() as db:
            before = db.execute(
                f"""SELECT a.id,a.verifier,a.generation FROM identity_store.accounts a
            WHERE lower(btrim(a.email))=%s AND {ACTIVE}""",
                (name,),
            ).fetchone()
        acc = (
            Account(before["id"], before["verifier"], True)
            if before
            else app.state.dummy
        )
        result = authenticate(acc, password)
        if not result or not before:
            raise Refused()
        # No locks during expensive password work. Recheck all flags and the original row on commit.
        with app.state.pool.connection() as db:
            row = db.execute(
                f"""UPDATE identity_store.accounts AS a SET verifier=%s
               WHERE a.id=%s AND a.generation=%s AND a.verifier=%s AND lower(btrim(a.email))=%s AND {ACTIVE}
               RETURNING {COLUMNS}""",
                (
                    result.replacement or before["verifier"],
                    result.user_id,
                    before["generation"],
                    before["verifier"],
                    name,
                ),
            ).fetchone()
            if not row:
                raise Refused()
            return issue(db, row)
    finally:
        CAPACITY.release()


def renew(body):
    value = body.get("refresh_token")
    if not isinstance(value, str) or not re.fullmatch("[A-Za-z0-9_-]{64}", value):
        raise Refused()
    with app.state.pool.connection() as db:
        a = db.execute(
            f"""SELECT {COLUMNS},s.id AS sid,s.absolute_end FROM identity_store.sessions s
            JOIN identity_store.accounts a ON s.account=a.id AND s.generation=a.generation
            WHERE s.refresh_digest=%s AND s.absolute_end>clock_timestamp() AND {ACTIVE} FOR UPDATE OF s""",
            (digest(value),),
        ).fetchone()
        if not a:
            raise Refused()
        return issue(db, a, a["sid"], a["absolute_end"])


def session(header, scope=None):
    if not header.startswith("Bearer ") or len(header) > 2048:
        raise Refused()
    token = header[7:]
    try:
        payload = jwt.decode(
            token,
            app.state.key,
            algorithms=["HS256"],
            issuer="ch-identity",
            audience="authenticated",
            options={"require": ["exp", "iat", "sub", "jti"]},
        )
        subject = UUID(payload["sub"])
    except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError):
        raise Refused() from None
    with app.state.pool.connection() as db:
        if scope is not None:
            # Serialize multi-session logout with login and concurrent logout.
            db.execute(
                "SELECT id FROM identity_store.accounts WHERE id=%s FOR UPDATE",
                (subject,),
            )
        a = db.execute(
            f"""SELECT {COLUMNS},s.id AS sid FROM identity_store.sessions s
          JOIN identity_store.accounts a ON s.account=a.id AND s.generation=a.generation
          WHERE s.access_digest=%s AND a.id=%s AND s.valid_until>clock_timestamp() AND {ACTIVE}
          FOR UPDATE OF s""",
            (digest(token), subject),
        ).fetchone()
        if not a:
            raise Refused()
        if scope is None:
            return answer(public(a))
        if scope == "global":
            db.execute(
                "DELETE FROM identity_store.sessions WHERE account=%s", (a["id"],)
            )
        elif scope == "local":
            db.execute("DELETE FROM identity_store.sessions WHERE id=%s", (a["sid"],))
        else:
            raise Refused(400)
        return Response(status_code=204, headers=NO_CACHE)


@app.middleware("http")
async def guard(request, call_next):
    try:
        if "origin" in request.headers:
            return failure(400)
        return await call_next(request)
    except Refused as err:
        return failure(err.status)
    except (psycopg.Error, PoolTimeout):
        return failure(503)
    except Exception:  # noqa: BLE001 - never log submitted fields or DB errors
        return failure(503)


@app.post(AUTH + "token")
async def token(request: Request):
    if (
        request.headers.get("content-type", "").split(";")[0].strip()
        != "application/json"
    ):
        raise Refused(400)
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > 16384:
            raise Refused(400)
        data.extend(part)
    try:
        body = json.loads(data)
    except (ValueError, RecursionError):
        raise Refused(400) from None
    if not isinstance(body, dict):
        raise Refused(400)
    kind = request.query_params.getlist("grant_type")
    if kind == ["password"]:
        return await run_in_threadpool(login, body)
    if kind == ["refresh_token"]:
        return await run_in_threadpool(renew, body)
    raise Refused(400)


@app.get(AUTH + "user")
def user(request: Request):
    return session(request.headers.get("Authorization", ""))


@app.post(AUTH + "logout")
def logout(request: Request):
    return session(
        request.headers.get("Authorization", ""),
        request.query_params.get("scope", "global"),
    )


@app.get(AUTH + "settings")
def settings():
    return answer(
        {
            "external": {"email": True},
            "disable_signup": True,
            "mailer_autoconfirm": False,
        }
    )
