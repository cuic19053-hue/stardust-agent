"""Inside the isolated probe container. Report aggregate results only."""

import base64
import hashlib
import json
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import jwt

BUCKET = "stardust-project-files"
OBJ = "/storage/v1/object/" + BUCKET
TUS = "/storage/v1/upload/resumable"
BLOCK = 6291456
KEY = Path("/session.key").read_bytes()


def token(owner, **claims):
    now = int(time.time())
    data = {
        "iss": "stardust-stage",
        "aud": "stardust-stage",
        "role": "authenticated",
        "sub": owner,
        "iat": now,
        "exp": now + 240,
    }
    return "Bearer " + jwt.encode({**data, **claims}, KEY, algorithm="HS256")


def check(ok, label):
    if not ok:
        raise RuntimeError(label)


def client(path):
    return httpx.Client(
        transport=httpx.HTTPTransport(uds=path),
        base_url="http://localhost",
        timeout=30,
        trust_env=False,
    )


def run(payload):
    with client("/rest/read.sock") as reader, client("/storage/file.sock") as files:
        for idx, entry in enumerate(payload["users"]):
            uid = entry["uid"]
            auth = {"Authorization": token(uid)}
            for path, expected in [
                ("projects?select=id", entry["projects"]),
                (
                    "workbench_credit_wallets?select=balance_micro_cny,user_id",
                    entry["wallet"],
                ),
            ]:
                r = reader.get("/" + path, headers=auth)
                if not entry["active"]:
                    check(r.status_code in (401, 403), "blocked account")
                    continue
                check(
                    r.status_code == 200,
                    "rest " + str(r.status_code) + " " + str(r.json().get("code"))
                    if r.status_code != 200
                    else "rest",
                )
                if path.startswith("projects"):
                    check(
                        sorted(x["id"] for x in r.json()) == sorted(expected),
                        "projects",
                    )
                else:
                    check(
                        r.json() == [{"user_id": uid, "balance_micro_cny": expected}],
                        "wallet",
                    )
        print(
            "Account permissions, projects and wallet API verified",
            len(payload["users"]),
            flush=True,
        )
        first = payload["files"][0]["path"]
        owner = first.split("/")[0]
        for override in [
            {"exp": int(time.time()) - 60},
            {"iss": "not-stage"},
            {"aud": "other"},
            {"role": "anon"},
        ]:
            auth = {"Authorization": token(owner, **override)}
            check(
                reader.get("/projects?select=id", headers=auth).status_code
                in (401, 403),
                "invalid rest grant",
            )
            check(
                files.get(OBJ + "/" + first, headers=auth).status_code == 401,
                "invalid file grant",
            )
        check(reader.get("/projects").status_code == 401, "anonymous rest")
        check(files.get(OBJ + "/" + first).status_code == 401, "anonymous file")
        auth = {"Authorization": token(owner)}
        check(
            reader.post("/projects", headers=auth, json={}).status_code
            in (401, 403, 405),
            "readonly scope",
        )
        check(
            files.post(
                TUS,
                headers={
                    **auth,
                    "Tus-Resumable": "1.0.0",
                    "Upload-Length": "2",
                    "Upload-Metadata": meta(first),
                },
            ).status_code
            == 403,
            "sealed import",
        )
        for i, rec in enumerate(payload["files"]):
            url = OBJ + "/" + rec["path"]
            auth = {"Authorization": token(rec["path"].split("/")[0])}
            r = files.get(url, headers=auth)
            check(
                r.status_code == 200,
                "historical file " + str(i) + " status " + str(r.status_code),
            )
            check(
                len(r.content) == rec["size"]
                and hashlib.sha256(r.content).hexdigest() == rec["sha"],
                "file digest",
            )
        print(
            "File API verified",
            len(payload["files"]),
            "objects",
            sum(x["size"] for x in payload["files"]),
            "bytes",
            flush=True,
        )
        synthetic(files, payload["actors"])


def meta(path):
    fields = {
        "bucketName": BUCKET,
        "objectName": path,
        "contentType": "text/plain",
        "cacheControl": "0",
    }
    return ",".join(
        k + " " + base64.b64encode(v.encode()).decode() for k, v in fields.items()
    )


def synthetic(c, actors):
    (owner, pid), (peer, other) = actors
    path = f"{owner}/{pid}/{uuid.uuid4().hex}.txt"
    foreign = f"{peer}/{other}/{uuid.uuid4().hex}.txt"
    forged = f"{owner}/{other}/{uuid.uuid4().hex}.txt"
    url = OBJ + "/" + path
    auth = {"Authorization": token(owner)}
    visitor = {"Authorization": token(peer)}
    tus = {**auth, "Tus-Resumable": "1.0.0"}

    def status(response, want, label):
        check(
            response.status_code == want, label + " status " + str(response.status_code)
        )
        return response

    def begin(name, size):
        return c.post(
            TUS,
            headers={**tus, "Upload-Length": str(size), "Upload-Metadata": meta(name)},
        )

    def patch(where, offset, data):
        return c.patch(
            where,
            content=data,
            headers={
                **tus,
                "Content-Type": "application/offset+octet-stream",
                "Upload-Offset": str(offset),
            },
        )

    data = os.urandom(BLOCK + 137)
    status(begin(forged, len(data)), 403, "project mismatch")
    status(begin(foreign, len(data)), 403, "account mismatch")
    status(begin(path, 50000001), 413, "max bytes")
    loc = status(begin(path, len(data)), 201, "start").headers["location"]
    status(
        c.head(loc, headers={**visitor, "Tus-Resumable": "1.0.0"}),
        404,
        "private session",
    )
    status(patch(loc, 0, b"bad"), 400, "invalid chunk")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: patch(loc, 0, data[:BLOCK]).status_code, range(2))
        )
    check(sorted(results) == [204, 409], "concurrent offset " + str(results))
    status(c.get(url, headers=auth), 404, "partial hidden")
    with client("/storage/file.sock") as second:
        r = status(second.head(loc, headers=tus), 200, "resume")
        check(int(r.headers["upload-offset"]) == BLOCK, "resume offset")
    status(patch(loc, BLOCK, data[BLOCK:]), 204, "last block")
    status(patch(loc, BLOCK, data[BLOCK:]), 409, "repeat completion")
    check(
        status(c.get(url, headers=auth), 200, "download").content == data, "roundtrip"
    )
    r = status(
        c.get(url, headers={**auth, "Range": f"bytes={BLOCK - 12}-{BLOCK + 12}"}),
        206,
        "range",
    )
    check(r.content == data[BLOCK - 12 : BLOCK + 13], "range bytes")
    status(
        c.get(url, headers={**auth, "Range": "bytes=60000000-"}), 416, "unsatisfiable"
    )
    status(c.get(url, headers=visitor), 403, "cross read")
    status(c.delete(url, headers=visitor), 403, "cross delete")
    status(
        c.request("DELETE", OBJ, headers=auth, json={"prefixes": [path, foreign]}),
        403,
        "mixed delete",
    )
    status(c.head(url, headers=auth), 200, "mixed delete rolled back")
    status(
        c.post(url, content=b"example", headers={**auth, "Content-Type": "text/plain"}),
        409,
        "duplicate",
    )
    status(
        c.put(url, content=b"example", headers={**auth, "Content-Type": "text/plain"}),
        200,
        "replace",
    )
    check(c.get(url, headers=auth).content == b"example", "read after replace")
    status(
        c.request("DELETE", OBJ, headers=auth, json={"prefixes": [path]}), 200, "delete"
    )
    status(c.get(url, headers=auth), 404, "after delete")
    cancel = status(begin(path, 1), 201, "cancel start").headers["location"]
    status(c.delete(cancel, headers=tus), 204, "cancel")
    status(c.head(cancel, headers=tus), 404, "cancelled")
    base = "/storage/v1/object/"
    for ext, mime in [(".zip", "application/zip"), ("-image.png", "image/png")]:
        obj = f"{owner}/{pid}/_material/{uuid.uuid4().hex}{ext}"
        send = base + "upload/sign/" + BUCKET + "/" + obj
        receive = base + "sign/" + BUCKET + "/" + obj
        life = {"expiresIn": 7200}
        status(c.post(send, json=life, headers=visitor), 403, "foreign signature")
        status(
            c.post(send, json={"expiresIn": 7201}, headers=auth), 400, "bad lifetime"
        )
        upload = status(
            c.post(send, json=life, headers=auth), 200, "sign upload"
        ).json()["signedURL"]
        if ext == "-image.png":
            read = status(
                c.post(receive, json=life, headers=auth), 200, "presign image"
            ).json()["signedURL"]
            status(c.get(read), 404, "not uploaded")
        up = {"Content-Type": mime}
        status(c.put(upload, content=b"private", headers=up), 200, "signed upload")
        status(c.put(upload, content=b"other", headers=up), 403, "upload replay")
        if ext == ".zip":
            read = status(
                c.post(receive, json=life, headers=auth), 200, "sign read"
            ).json()["signedURL"]
        check(
            status(c.get(read), 200, "signed read").content == b"private",
            "signed result",
        )
        if ext == ".zip":
            short = status(
                c.post(receive, json={"expiresIn": 1}, headers=auth),
                200,
                "short lifetime",
            ).json()["signedURL"]
            time.sleep(1.1)
            status(c.get(short), 403, "expired")
        status(c.get(read.replace(obj, path)), 403, "path bound")
        status(c.get(read + "x"), 403, "tamper")
        status(c.get(read.split("?")[0], headers=auth), 403, "missing signature")
        status(c.delete(OBJ + "/" + obj, headers=auth), 200, "revoke")
        status(c.get(read), 403, "revoked signature")
    print(
        "Signed archives and presigned images, replay protection and revocation passed",
        flush=True,
    )
    print(
        "Resumption, concurrency, ownership, ranges, overwrite and deletion passed",
        flush=True,
    )


if __name__ == "__main__":
    run(json.load(sys.stdin))
