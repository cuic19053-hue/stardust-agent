"""Synthetic fixtures in a fresh, socket-only PostgreSQL cluster, never an existing data set."""

import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import bcrypt
import httpx
import psycopg


def check(condition, label):
    if not condition:
        raise RuntimeError(label)


base = "/auth/v1/"
pw = secrets.token_urlsafe(24)
actors = {
    label: uuid4()
    for label in ("first", "other", "pending", "blocked", "anonymous", "removed", "mfa")
}
db = psycopg.connect("host=/db dbname=ch_accounts user=postgres", autocommit=True)
check(
    db.execute(
        "select current_setting('listen_addresses'),count(*) from identity_store.accounts"
    ).fetchone()
    == ("", 0),
    "requires empty offline DB",
)
db.execute("CREATE SCHEMA auth")
db.execute(
    "CREATE TABLE auth.users(id uuid PRIMARY KEY, email text, created_at timestamptz, verified boolean, suspended_until timestamptz,deleted boolean,anonymous boolean,mfa boolean,verifier text)"
)
db.execute(
    "CREATE TABLE auth.identities(id uuid PRIMARY KEY,user_id uuid REFERENCES auth.users)"
)
for name, uid in actors.items():
    db.execute(
        """insert into auth.users values(%s,%s,now(),%s,CASE WHEN %s THEN now()+interval '3 days' END,%s,%s,%s,%s)""",
        (
            uid,
            name + "@example.invalid",
            name != "pending",
            name == "blocked",
            name == "removed",
            name == "anonymous",
            name == "mfa",
            bcrypt.hashpw(pw.encode(), bcrypt.gensalt(rounds=10)).decode(),
        ),
    )
    db.execute("insert into auth.identities values(%s,%s)", (uuid4(), uid))
db.execute("""insert into identity_store.accounts(id,email,created_at,verified,suspended_until,deleted,anonymous,mfa,verifier)
              select id,email,created_at,verified,suspended_until,deleted,anonymous,mfa,verifier from auth.users""")


def client():
    return httpx.Client(
        base_url="http://localhost",
        transport=httpx.HTTPTransport(uds="/sock/auth.sock"),
        trust_env=False,
        timeout=10,
    )


c = client()


def login(name, word=pw):
    return c.post(
        base + "token?grant_type=password",
        json={"email": name + "@example.invalid", "password": word},
    )


def token(response):
    check(response.status_code == 200, "session expected " + str(response.status_code))
    check("no-store" in response.headers["cache-control"], "cache")
    j = response.json()
    check(
        set(j)
        == {
            "user",
            "access_token",
            "refresh_token",
            "expires_at",
            "expires_in",
            "token_type",
        }
        and "verifier" not in j["user"]
        and pw not in response.text,
        "unexpected response",
    )
    return j


def who(s):
    return c.get(
        base + "user", headers={"Authorization": "Bearer " + s["access_token"]}
    )


def renew(s):
    return c.post(
        base + "token?grant_type=refresh_token",
        json={"refresh_token": s["refresh_token"]},
    )


def logout(s, scope):
    return c.post(
        base + "logout?scope=" + scope,
        headers={"Authorization": "Bearer " + s["access_token"]},
    )


for _ in range(40):
    try:
        if c.get(base + "settings").status_code == 200:
            break
    except httpx.TransportError:
        pass
    time.sleep(0.25)
else:
    raise RuntimeError("startup")
check(c.get(base + "user").status_code == 401, "anonymous")
check(
    c.post(base + "token?grant_type=password", content=b"{}").status_code == 400, "mime"
)
check(
    c.post(
        base + "token?grant_type=password", json={"padding": "x" * 16400}
    ).status_code
    == 400,
    "large",
)
check(c.post(base + "signup", json={}).status_code == 404, "closed registration")
check(
    c.post(
        base + "token?grant_type=password",
        headers={"origin": "https://example.invalid"},
        json={},
    ).status_code
    == 400,
    "direct browser",
)
check(login("first", "wrong").status_code == 401, "wrong password")
for name in ("missing", "pending", "blocked", "anonymous", "removed", "mfa"):
    check(login(name).status_code == 401, name)
print(
    "Restricted, unverified, anonymous, removed, MFA, invalid and unknown denied. Input policy OK.",
    flush=True,
)
a = token(login("First"))
check(who(a).json()["id"] == str(actors["first"]), "legacy identity")
check(
    db.execute(
        "SELECT count(*) FROM identity_store.accounts WHERE verifier LIKE '$argon2id$%'"
    ).fetchone()
    == (1,),
    "upgrade",
)
other = token(login("other"))
second = token(login("first"))
check(who(other).json()["id"] == str(actors["other"]), "identity separation")
check(who({"access_token": a["access_token"] + "x"}).status_code == 401, "bad grant")
with ThreadPoolExecutor(2) as pool:
    replies = list(pool.map(renew, [a, a]))
check(sorted(r.status_code for r in replies) == [200, 401], "concurrent rotation")
fresh = token(next(r for r in replies if r.status_code == 200))
check(
    who(a).status_code == 401
    and renew(a).status_code == 401
    and who(fresh).status_code == 200,
    "old grant",
)
check(
    logout(second, "local").status_code == 204
    and who(second).status_code == 401
    and renew(second).status_code == 401
    and who(fresh).status_code == 200,
    "local logout",
)
print(
    "Same password before and after format upgrade. Concurrent refresh, stale grant and local logout OK.",
    flush=True,
)
third = token(login("first"))
check(
    logout(third, "global").status_code == 204
    and who(fresh).status_code == 401
    and renew(fresh).status_code == 401
    and who(other).status_code == 200,
    "global logout isolated",
)
db.execute(
    "UPDATE identity_store.accounts SET generation=generation+1 WHERE id=%s",
    (actors["other"],),
)
check(
    who(other).status_code == 401 and renew(other).status_code == 401,
    "generation change",
)
a = token(login("first"))
db.execute(
    "UPDATE identity_store.accounts SET suspended_until=now()+interval '1 day' WHERE id=%s",
    (actors["first"],),
)
check(who(a).status_code == 401 and renew(a).status_code == 401, "restriction change")
rates = [login("nonexistent").status_code for _ in range(9)]
check(rates == [401] * 8 + [429], "throttle")
print(
    "Account-scoped global logout, session generation, immediate suspension and login throttle OK.",
    flush=True,
)
