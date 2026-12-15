"""Internal project-file endpoint. Only a local socket is mounted in the stage."""

import base64
import json
import re
import secrets
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import jwt
import psycopg
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from psycopg_pool import AsyncConnectionPool
from sealed import AESGCM, BLOCK, MAX_FILE, Upload

BUCKET = "stardust-project-files"
OBJECT = "/storage/v1/object/" + BUCKET
TUS = "/storage/v1/upload/resumable"
READ_LINK = "/storage/v1/object/sign/" + BUCKET + "/"
WRITE_LINK = "/storage/v1/object/upload/sign/" + BUCKET + "/"
VERSION = {"Tus-Resumable": "1.0.0"}
TYPES = {
    "txt": "text/plain",
    "md": "text/markdown",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}
DOC = re.compile(r"[a-f0-9]{32}\.(txt|md|docx|pdf|jpg|jpeg|webp|png)")
FIGURE = re.compile(r"_generated/diagram-[a-f0-9]{32}\.(png|jpg|jpeg|webp)")
ARTIFACT = re.compile(r"_material/[a-f0-9]{32}\.zip")
EXPORT = re.compile(r"_generated/(?:export-[a-f0-9]{32}\.docx|generated-docx)")


@asynccontextmanager
async def lifespan(app):
    app.state.secret = Path("/run/session.key").read_bytes()
    if len(app.state.secret) < 48:
        raise RuntimeError("missing session key")
    app.state.cipher = AESGCM(Path("/run/files.key").read_bytes())
    async with AsyncConnectionPool(
        "host=/db dbname=stardust_stage user=file_api connect_timeout=3",
        min_size=1,
        max_size=4,
        timeout=5,
        open=False,
    ) as pool:
        await pool.wait(timeout=8)
        app.state.pool = pool
        yield


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
)


def check(cond, status=400):
    if not cond:
        raise HTTPException(status, "Request denied")


def subject(header, key):
    check(header.startswith("Bearer ") and len(header) <= 4096, 401)
    try:
        claims = jwt.decode(
            header[7:],
            key,
            algorithms=["HS256"],
            issuer="stardust-stage",
            audience="stardust-stage",
            options={"require": ["exp", "iat", "sub", "role"]},
        )
        check(
            claims["role"] == "authenticated"
            and claims["aud"] == "stardust-stage"
            and type(claims["iat"]) is int
            and type(claims["exp"]) is int
            and 0 < claims["exp"] - claims["iat"] <= 300,
            401,
        )
        return str(UUID(claims["sub"]))
    except (ValueError, TypeError, jwt.InvalidTokenError, AttributeError):
        raise HTTPException(401, "Invalid session") from None


def parse_path(owner, path, documents_only=False):
    check(isinstance(path, str) and len(path) <= 256, 403)
    parts = path.split("/", 2)
    check(
        len(parts) == 3
        and parts[0] == owner
        and re.fullmatch("[a-f0-9]{32}", parts[1]),
        403,
    )
    name = parts[2]
    if DOC.fullmatch(name) or (not documents_only and FIGURE.fullmatch(name)):
        return parts[1], TYPES[name.split(".")[-1]]
    if not documents_only and re.fullmatch(r"_material/[a-f0-9]{32}-image[.]png", name):
        return parts[1], "image/png"
    if not documents_only and ARTIFACT.fullmatch(name):
        return parts[1], "application/zip"
    if not documents_only and EXPORT.fullmatch(name):
        return parts[1], TYPES["docx"]
    raise HTTPException(403, "Forbidden path")


def metadata(value):
    check(0 < len(value) <= 4000)
    fields = {}
    try:
        for pair in value.split(","):
            key, data = pair.strip().split()
            check(
                key in ("bucketName", "objectName", "contentType", "cacheControl")
                and key not in fields
            )
            fields[key] = base64.b64decode(data, validate=True).decode()
    except (UnicodeError, ValueError):
        raise HTTPException(400, "Malformed metadata") from None
    check(fields.get("bucketName") == BUCKET and fields.get("objectName"))
    return fields


def number(text):
    check(isinstance(text, str) and re.fullmatch(r"[0-9]{1,10}", text))
    return int(text)


def byte_range(header, size):
    if header is None:
        return 0, size - 1
    m = re.fullmatch(r"bytes=([0-9]{0,12})-([0-9]{0,12})", header)
    if m:
        a, b = m.groups()
        if a:
            start, stop = int(a), min(int(b), size - 1) if b else size - 1
            if start <= stop:
                return start, stop
        elif b and int(b):
            return max(0, size - int(b)), size - 1
    raise HTTPException(
        416, "Invalid range", headers={"Content-Range": f"bytes */{size}"}
    )


@app.middleware("http")
async def protect(request, call_next):
    try:
        check(b"%" not in request.scope["raw_path"])
        request.state.ticket = None
        if request.scope["query_string"]:
            prefix = {"GET": READ_LINK, "PUT": WRITE_LINK}.get(request.method)
            check(
                prefix
                and request.url.path.startswith(prefix)
                and not request.headers.getlist("authorization"),
                403,
            )
            match = re.fullmatch(
                rb"token=([A-Za-z0-9_-]{43})", request.scope["query_string"]
            )
            check(match, 403)
            request.state.ticket = sha256(match.group(1)).digest()
            # Only derive the RLS scope here. The database must also match the exact ticket and object.
            request.state.owner = request.url.path[len(prefix) :].split("/")[0]
            check(
                re.fullmatch(
                    "[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}", request.state.owner
                ),
                403,
            )
        else:
            check(len(request.headers.getlist("authorization")) == 1, 401)
            request.state.owner = subject(
                request.headers["authorization"], app.state.secret
            )
        result = await call_next(request)
    except HTTPException as ex:
        result = JSONResponse({"error": "denied"}, status_code=ex.status_code)
    except psycopg.errors.UniqueViolation:
        result = JSONResponse({"error": "already exists"}, status_code=409)
    except Exception:  # noqa: BLE001 - suppress private SQL and file diagnostics at the HTTP boundary
        # No SQL diagnostics, object names, JWTs or uploaded data in the logs.
        result = JSONResponse({"error": "unavailable"}, status_code=503)
    result.headers["Cache-Control"] = "private, no-store"
    result.headers["X-Content-Type-Options"] = "nosniff"
    return result


async def one(db, sql, args=()):
    return await (await db.execute(sql, args)).fetchone()


@asynccontextmanager
async def session(request, write=False):
    async with app.state.pool.connection() as db:
        if not write:
            await db.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
        owner = request.state.owner
        await db.execute(
            "SELECT set_config('request.jwt.claims',%s,true)",
            (json.dumps({"sub": owner}),),
        )
        valid, allowed = await one(
            db, "SELECT auth.active_account(),file_store.writable()"
        )
        check(valid, 403)
        check(not write or allowed, 403)
        yield db


async def owned(db, request, path, documents_only=False):
    pid, mime = parse_path(request.state.owner, path, documents_only)
    check(
        await one(
            db,
            "SELECT 1 FROM public.projects WHERE id=%s AND owner_id=auth.uid()",
            (pid,),
        ),
        403,
    )
    return mime


async def read_body(req, cap):
    data = bytearray()
    async for part in req.stream():
        check(len(data) + len(part) <= cap, 413)
        data.extend(part)
    return bytes(data)


async def begin(db, u):
    await db.execute(
        """INSERT INTO file_store.uploads(id,name,mime,size) VALUES(%s,%s,%s,%s)""",
        (u.id, u.name, u.mime, u.size),
    )


async def append(db, u, offset, block, replace=False):
    check(
        0 <= offset < u.size
        and offset % BLOCK == 0
        and len(block) == min(BLOCK, u.size - offset)
    )
    sealed = u.seal(app.state.cipher, offset, block)
    await db.execute(
        "INSERT INTO file_store.parts VALUES(%s,%s,%s)", (u.id, offset, sealed)
    )
    end = offset + len(block)
    done = end == u.size
    if done:
        if replace:
            await db.execute(
                "DELETE FROM file_store.uploads WHERE name=%s AND complete", (u.name,)
            )
            await db.execute(
                "DELETE FROM storage.objects WHERE bucket_id=%s AND name=%s",
                (BUCKET, u.name),
            )
        await db.execute(
            """INSERT INTO storage.objects(bucket_id,name,mime,size,version,created_at,updated_at)
                          VALUES(%s,%s,%s,%s,%s,now(),now())""",
            (BUCKET, u.name, u.mime, u.size, str(u.id)),
        )
    row = await one(
        db,
        """UPDATE file_store.uploads SET received=%s,complete=%s
                       WHERE id=%s AND received=%s AND NOT complete RETURNING received""",
        (end, done, u.id, offset),
    )
    check(row, 409)
    return end


@app.post(TUS)
async def create(req: Request):
    check(req.headers.get("tus-resumable") == "1.0.0", 412)
    check(not await read_body(req, 0))
    size = number(req.headers.get("upload-length"))
    check(0 < size <= MAX_FILE, 413)
    fields = metadata(req.headers.get("upload-metadata", ""))
    path = fields["objectName"]
    async with session(req, True) as db:
        mime = await owned(db, req, path, True)
        check(fields.get("contentType") == mime, 415)
        check(
            not await one(
                db,
                "SELECT 1 FROM storage.objects WHERE bucket_id=%s AND name=%s",
                (BUCKET, path),
            ),
            409,
        )
        u = Upload(uuid4(), path, mime, size)
        await begin(db, u)
    return Response(
        status_code=201,
        headers={**VERSION, "Location": f"{TUS}/{u.id}", "Upload-Offset": "0"},
    )


@app.api_route(TUS + "/{uid}", methods=["HEAD", "PATCH", "DELETE"])
async def resume(uid: UUID, req: Request):
    check(req.headers.get("tus-resumable") == "1.0.0", 412)
    patch = req.method == "PATCH"
    if patch:
        check(req.headers.get("content-type") == "application/offset+octet-stream", 415)
        offset = number(req.headers.get("upload-offset"))
        payload = await read_body(req, BLOCK)
    async with session(req, req.method != "HEAD") as db:
        lock = " FOR UPDATE" if req.method != "HEAD" else ""
        row = await one(
            db,
            """SELECT name,mime,size,received,complete FROM file_store.uploads
             WHERE id=%s AND created_at>now()-interval '24 hours'"""
            + lock,
            (uid,),
        )
        check(row, 404)
        name, mime, size, received, done = row
        await owned(db, req, name, True)
        if req.method == "DELETE":
            check(not done, 409)
            await db.execute("DELETE FROM file_store.uploads WHERE id=%s", (uid,))
            return Response(status_code=204, headers=VERSION)
        if patch:
            check(not done and offset == received, 409)
            received = await append(db, Upload(uid, name, mime, size), offset, payload)
    return Response(
        status_code=204 if patch else 200,
        headers={**VERSION, "Upload-Offset": str(received), "Upload-Length": str(size)},
    )


@app.post(READ_LINK + "{path:path}")
@app.post(WRITE_LINK + "{path:path}")
async def sign(path: str, req: Request):
    upload = req.url.path.startswith(WRITE_LINK)
    try:
        params = json.loads(await read_body(req, 1024))
    except ValueError:
        raise HTTPException(400, "Invalid lifetime") from None
    check(isinstance(params, dict))
    ttl = params.get("expiresIn")
    check(type(ttl) is int and 1 <= ttl <= 7200)
    material = path.split("/", 2)[-1].startswith("_material/")
    check(not upload or material, 403)
    secret = secrets.token_urlsafe(32)
    async with session(req, write=True) as db:
        await owned(db, req, path)
        current = await one(
            db, "SELECT id FROM file_store.uploads WHERE name=%s AND complete", (path,)
        )
        if upload:
            check(not current, 409)
        elif not current:
            check(
                material
                and path.endswith("-image.png")
                and (await one(db, "SELECT file_store.writable()"))[0],
                404,
            )
        await db.execute("DELETE FROM file_store.tickets WHERE expires<=now()")
        await db.execute(
            """INSERT INTO file_store.tickets(digest,name,direction,version,expires)
            VALUES(%s,%s,%s,%s,now()+make_interval(secs=>%s))""",
            (
                sha256(secret.encode()).digest(),
                path,
                "PUT" if upload else "GET",
                current[0] if current else None,
                ttl,
            ),
        )
    return {"signedURL": req.url.path + "?token=" + secret}


@app.get(READ_LINK + "{path:path}")
async def read_signed(path: str, req: Request):
    check(req.state.ticket, 403)
    return await download(path, req)


@app.put(WRITE_LINK + "{path:path}")
async def write_signed(path: str, req: Request):
    check(req.state.ticket, 403)
    return await put(path, req)


@app.api_route(OBJECT + "/{path:path}", methods=["GET", "HEAD"])
async def download(path: str, req: Request):
    async with session(req) as db:
        mime = await owned(db, req, path)
        version = None
        if req.state.ticket:
            record = await one(
                db,
                """SELECT version FROM file_store.tickets
                WHERE digest=%s AND name=%s AND direction='GET' AND expires>now()""",
                (req.state.ticket, path),
            )
            check(record, 403)
            version = record[0]
            check(version, 404)
        row = await one(
            db,
            """SELECT u.id,u.size FROM file_store.uploads u JOIN storage.objects o USING(name)
                 WHERE o.bucket_id=%s AND u.name=%s AND u.complete AND u.mime=o.mime AND u.size=o.size
                   AND u.mime=%s""",
            (BUCKET, path, mime),
        )
        check(row, 404)
        check(not version or version == row[0], 403)
        u = Upload(row[0], path, mime, row[1])
        rg = req.headers.get("range")
        start, stop = byte_range(rg, u.size)
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(stop - start + 1),
            "Content-Disposition": "attachment",
        }
        if rg:
            headers["Content-Range"] = f"bytes {start}-{stop}/{u.size}"
        out = bytearray()
        if req.method == "GET":
            for idx in range(start // BLOCK, stop // BLOCK + 1):
                off = idx * BLOCK
                part = await one(
                    db,
                    "SELECT sealed FROM file_store.parts WHERE upload_id=%s AND start_at=%s",
                    (u.id, off),
                )
                check(part, 503)
                data = u.open(app.state.cipher, off, part[0])
                out.extend(data[max(start - off, 0) : stop + 1 - off])
            check(len(out) == stop - start + 1, 503)
    return Response(
        bytes(out), media_type=mime, status_code=206 if rg else 200, headers=headers
    )


@app.api_route(OBJECT + "/{path:path}", methods=["POST", "PUT"])
async def put(path: str, req: Request):
    mime = parse_path(req.state.owner, path)[1]
    check(req.headers.get("content-type", "").split(";")[0] == mime, 415)
    size = number(req.headers.get("content-length"))
    check(0 < size <= MAX_FILE, 413)
    data = await read_body(req, size)
    check(len(data) == size)
    replace = req.method == "PUT" or req.headers.get("x-upsert") == "true"
    async with session(req, True) as db:
        await owned(db, req, path)
        if req.state.ticket:
            replace = False
            check(
                await one(
                    db,
                    """DELETE FROM file_store.tickets WHERE digest=%s AND name=%s
                AND direction='PUT' AND expires>now() RETURNING 1""",
                    (req.state.ticket, path),
                ),
                403,
            )
        u = Upload(uuid4(), path, mime, size)
        await begin(db, u)
        for offset in range(0, size, BLOCK):
            await append(db, u, offset, data[offset : offset + BLOCK], replace)
        if req.state.ticket:
            await db.execute(
                """UPDATE file_store.tickets SET version=%s WHERE name=%s AND version IS NULL
              AND direction='GET' AND expires>now()""",
                (u.id, path),
            )
    return {"Key": BUCKET + "/" + path}


@app.delete(OBJECT)
@app.delete(OBJECT + "/{path:path}")
async def remove(req: Request, path: str = ""):
    if req.url.path == OBJECT:
        try:
            body = json.loads(await read_body(req, 262144))
        except ValueError:
            raise HTTPException(400, "Invalid request") from None
        check(isinstance(body, dict))
        paths = body.get("prefixes")
        check(isinstance(paths, list) and 0 < len(paths) <= 1000)
    else:
        paths = [path]
    async with session(req, True) as db:
        for name in paths:
            await owned(db, req, name)
        await db.execute(
            "DELETE FROM storage.objects WHERE bucket_id=%s AND name=ANY(%s)",
            (BUCKET, paths),
        )
        await db.execute("DELETE FROM file_store.tickets WHERE name=ANY(%s)", (paths,))
        await db.execute("DELETE FROM file_store.uploads WHERE name=ANY(%s)", (paths,))
    return [{"name": name} for name in paths]
