"""First install on the authorized host. Run as root only after release approval."""
from pathlib import Path
import hashlib
import os
import secrets
import stat
import tempfile
from urllib.parse import urlsplit

DEST = Path("/etc/stardust-cloud-business")
SOURCE = Path("/etc/stardust-material-worker/worker.env")
BASE_URL = "https://moblm.com/stardust-business"


def worker_settings():
    metadata = SOURCE.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) & 0o077):
        raise SystemExit("Expected the root-owned private worker runtime file.")
    settings = {}
    with SOURCE.open() as file:
        for line in file:
            name, sep, value = line.rstrip("\r\n").partition("=")
            if name in ("SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY"):
                if not sep or not value or value != value.strip() or name in settings:
                    raise SystemExit(f"Invalid worker setting {name}.")
                settings[name] = value
    if len(settings) != 2:
        raise SystemExit("Worker Supabase settings are incomplete.")
    url = urlsplit(settings["SUPABASE_URL"])
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.path not in ("", "/") or url.query or url.fragment):
        raise SystemExit("Expected a production HTTPS Supabase origin.")
    return settings


def main():
    if os.geteuid() != 0:
        raise SystemExit("Run as root on the worker host.")
    if DEST.exists() or DEST.is_symlink():
        raise SystemExit("Existing runtime directory. Verify and reuse its provisioned credential.")
    os.umask(0o077)
    settings = worker_settings()
    primary = secrets.token_hex(32)
    worker = secrets.token_hex(32)
    submission = secrets.token_hex(32)
    if len({primary, worker, submission}) != 3:
        raise SystemExit("Independent credential generation failed.")
    settings["STARDUST_BUSINESS_SECRET"] = primary
    settings["STARDUST_BUSINESS_WORKER_SECRET"] = worker
    settings["STARDUST_JAVA_SUBMISSION_SECRET"] = submission
    with tempfile.TemporaryDirectory(dir=DEST.parent, prefix=".stardust-business-") as temp:
        staged = Path(temp) / "config"
        runtime = staged / "runtime"
        runtime.mkdir(parents=True)
        for name, value in settings.items():
            path = runtime / name
            path.write_text(value)
            path.chmod(0o600)
        (staged / "worker-client.env").write_text(
            "STARDUST_BUSINESS_URL=" + BASE_URL + "\n"
            "STARDUST_BUSINESS_SECRET=" + worker + "\n"
        )
        digest = hashlib.sha256(submission.encode("ascii")).hexdigest()
        (staged / "submission.sha256").write_text(digest + "\n")
        staged.rename(DEST)
    print("Installed the JVM runtime files and worker client overlay.")


if __name__ == "__main__":
    main()
