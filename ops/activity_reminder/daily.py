"""Daily Stardust inactivity reminder, scheduled by macOS launchd."""
import asyncio
import fcntl
import json
import os
import signal
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import activity


ACCOUNT = os.environ.get("STARDUST_ACTIVITY_EMAIL", "").strip().casefold()
SHANGHAI = ZoneInfo("Asia/Shanghai")
CODEX = "codex"
DIRECTORY = activity.STATE_DIR


@asynccontextmanager
async def gmail_tools():
    """Use the connected mailbox through the CLI's tool RPC, without a model turn."""
    process = await asyncio.create_subprocess_exec(
        CODEX, "app-server", "--listen", "stdio://",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True, limit=12 * 1024 * 1024,
    )
    serial = 0

    async def write(message):
        process.stdin.write((json.dumps(message) + "\n").encode())
        await process.stdin.drain()

    async def rpc(method, params):
        nonlocal serial
        serial += 1
        await write({"id": serial, "method": method, "params": params})
        async with asyncio.timeout(55):
            while line := await process.stdout.readline():
                msg = json.loads(line)
                if "method" in msg:
                    if "id" in msg:
                        raise RuntimeError("Gmail connector requires interactive approval")
                    continue
                if msg.get("id") == serial:
                    if "error" in msg:
                        raise RuntimeError(f"Gmail connector could not complete {method}")
                    return msg["result"]
        raise RuntimeError("Gmail connector closed unexpectedly")

    try:
        await rpc("initialize", {"clientInfo": {"name": "stardust-reminder", "version": "1.0"}})
        await write({"method": "initialized"})
        context = await rpc("thread/start", {"ephemeral": True, "cwd": str(activity.ROOT)})
        thread = context["thread"]["id"]
        services = await rpc("mcpServerStatus/list", {"threadId": thread, "serverName": "codex_apps"})
        required = {"gmail.get_profile", "gmail.search_email_ids", "gmail.send_email"}
        if not any(required.issubset(row.get("tools", {})) for row in services["data"]):
            raise RuntimeError("The connected Gmail search and send tools are unavailable")

        async def call(tool, args):
            reply = await rpc("mcpServer/tool/call", {"server": "codex_apps", "threadId": thread,
                                                      "tool": "gmail." + tool, "arguments": args})
            content = reply.get("structuredContent")
            if reply.get("isError") or not isinstance(content, dict):
                raise RuntimeError(f"Gmail {tool} did not return a confirmed result")
            return content

        profile = await call("get_profile", {})
        if (profile.get("email") or "").casefold() != ACCOUNT:
            raise RuntimeError("Gmail account does not match the configured recipient")
        yield call
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            await process.wait()


def local_time(iso_date):
    return datetime.fromisoformat(iso_date).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")


async def check_or_deliver(call, report=None):
    marker = report["episode"] if report else "STARDUST24-connector-check"
    result = await call("search_email_ids", {
        "query": f'in:sent to:{ACCOUNT} subject:"{marker}"', "max_results": 1,
    })
    ids = result.get("message_ids")
    if not isinstance(ids, list) or any(not isinstance(item, str) or not item for item in ids):
        raise RuntimeError("Gmail sent-mail search is incomplete")
    if report is None:
        return "ready"
    if ids:
        return "already_sent"
    body = (f"<p>北京时间 {local_time(report['window_start'])} 至 {local_time(report['window_end'])}，"
            "星尘工作台未记录到用户登录或使用。</p>"
            '<p><a href="https://agent.stardust.website">打开星尘工作台</a></p>')
    sent = await call("send_email", {
        "to": ACCOUNT, "subject": f"星尘工作台连续 24 小时无登录使用记录 [{marker}]",
        "payload": {"mime_type": "text/html", "charset": "utf-8", "body": {"content": body}},
        "response_fields": ["id"],
    })
    if not isinstance(sent.get("id"), str) or not sent["id"]:
        raise RuntimeError("Gmail did not confirm delivery to the outgoing mailbox")
    return "sent"


def daily_slot(now):
    scheduled = now.replace(hour=21, minute=0, second=0, microsecond=0)
    if now < scheduled:
        scheduled -= timedelta(days=1)
    return scheduled.date().isoformat()


async def run():
    if not ACCOUNT:
        raise RuntimeError("Set STARDUST_ACTIVITY_EMAIL to the connected Gmail account")
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    slot = daily_slot(datetime.now().astimezone())
    last_run = DIRECTORY / "daily-last.json"
    with (DIRECTORY / "daily.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = json.loads(last_run.read_text()) if last_run.exists() else {}
        if previous.get("slot", "") >= slot:
            return
        report = activity.update_delivery(DIRECTORY, sample=activity.main())
        mail = "not_due"
        if report["email_due"] or not previous:
            async with gmail_tools() as call:
                mail = await check_or_deliver(call, report if report["email_due"] else None)
            if report["email_due"]:
                activity.update_delivery(DIRECTORY, ack=report["episode"])
        result = {"slot": slot, "checked_at": report["window_end"], "activity": report["status"], "mail": mail}
        pending = last_run.with_suffix(".tmp")
        pending.write_text(json.dumps(result) + "\n")
        os.replace(pending, last_run)


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except Exception as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        print(f"{datetime.now(SHANGHAI):%Y-%m-%d %H:%M} Stardust reminder failed: {detail}", file=sys.stderr)
        sys.exit(1)
