"""Private Spring-to-PostgreSQL bridge. Payloads never contain a login token."""

import asyncio
import json
import os
import re
import stat
import struct
from pathlib import Path
from uuid import UUID

from psycopg_pool import AsyncConnectionPool

LIMIT = 6 * 1024 * 1024
SOCKET = Path("/run/workspace/reads.sock")
SLOTS = asyncio.Semaphore(8)


def key(request):
    if set(request) != {"owner", "view", "project", "size"}:
        raise ValueError
    u, v, p, n = (request[k] for k in ("owner", "view", "project", "size"))
    if str(UUID(u)) != u or type(n) is not int:
        raise ValueError
    if v == "list" and p == "" and n == 0:
        return u, v, p, n
    if re.fullmatch("[a-f0-9]{32}", p) and (
        (v in ("one", "documents") and n == 0)
        or (v == "messages" and n in (40, 41, 80, 200))
    ):
        return u, v, p, n
    raise ValueError


async def exchange(pool, reader):
    head, size = struct.unpack("!Ii", await reader.readexactly(8))
    if not 1 <= head <= 512 or not -1 <= size <= LIMIT:
        raise ValueError
    command = json.loads(await reader.readexactly(head))
    if command == {"probe": True} and size == -1:
        async with pool.connection() as conn:
            await conn.execute("SELECT 1 FROM workspace.snapshot LIMIT 0")
        return b"ready"
    fields = key(command)
    body = None if size == -1 else (await reader.readexactly(size)).decode("utf8")
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("SELECT set_config('workspace.owner',%s,true)", fields[:1])
        if body is None:
            result = await conn.execute(
                "SELECT body FROM workspace.snapshot WHERE owner=%s AND view_name=%s AND project=%s AND amount=%s",
                fields,
            )
            row = await result.fetchone()
            return row[0].encode() if row else b""
        await conn.execute(
            """INSERT INTO workspace.snapshot(owner,view_name,project,amount,body)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT (owner,view_name,project,amount)
        DO UPDATE SET body=excluded.body,refreshed_at=clock_timestamp()""",
            (*fields, body),
        )
        return b"ok"


async def serve(pool, reader, writer):
    try:
        if SLOTS.locked():
            return
        async with SLOTS:
            reply = await asyncio.wait_for(exchange(pool, reader), timeout=3)
            writer.write(struct.pack("!I", len(reply)))
            writer.write(reply)
            await asyncio.wait_for(writer.drain(), timeout=2)
    except Exception:  # noqa: BLE001 - no account data or raw database diagnostics in logs
        return
    finally:
        writer.close()


async def main():
    os.umask(0o007)
    if SOCKET.exists():
        if not stat.S_ISSOCK(SOCKET.lstat().st_mode):
            raise RuntimeError("invalid socket")
        SOCKET.unlink()
    async with AsyncConnectionPool(
        "host=/db dbname=stardust_reads user=workspace_reader connect_timeout=2",
        min_size=1,
        max_size=6,
        open=False,
        timeout=1,
    ) as pool:
        await pool.wait(timeout=12)
        server = await asyncio.start_unix_server(
            lambda r, w: serve(pool, r, w), path=SOCKET, backlog=16
        )
        SOCKET.chmod(0o660)
        async with server:
            await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
