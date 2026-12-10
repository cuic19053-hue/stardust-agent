"""Install the daily inactivity reminder in the current macOS login session."""
import argparse
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile

import activity


LABEL = "website.stardust.activity-reminder"


def launch_agent(email, search_path):
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).with_name("daily.py").resolve())],
        "WorkingDirectory": str(activity.STATE_DIR),
        "StartCalendarInterval": {"Hour": 21, "Minute": 0},
        "RunAtLoad": True,
        "ProcessType": "Background",
        "Umask": 0o077,
        "EnvironmentVariables": {
            "STARDUST_ACTIVITY_EMAIL": email,
            "PATH": search_path,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        },
        "StandardErrorPath": str(activity.STATE_DIR / "daily-errors.log"),
    }


def replace_file(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True, help="Address of the connected Gmail account")
    email = parser.parse_args().email.strip().casefold()
    if sys.platform != "darwin" or sys.version_info < (3, 11):
        parser.error("The LaunchAgent needs macOS and Python 3.11 or newer")
    if not re.fullmatch(r'[^@\s"<>]+@[^@\s"<>]+', email):
        parser.error("Enter the connected Gmail address")
    bins = []
    for name in ("codex", "node", str(activity.WRANGLER), str(activity.OPS)):
        program = shutil.which(name)
        if not program:
            parser.error(f"Missing executable: {name}")
        bins.append(str(Path(program).parent))
    search_path = os.pathsep.join(dict.fromkeys([*bins, "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    config = plistlib.dumps(launch_agent(email, search_path))
    activity.STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_bytes() if path.exists() else None
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/{LABEL}"
    loaded = subprocess.run(["/bin/launchctl", "print", service], capture_output=True).returncode == 0
    if loaded and config == old:
        return
    if loaded:
        subprocess.run(["/bin/launchctl", "bootout", service], check=True)
    try:
        replace_file(path, config)
        subprocess.run(["/bin/launchctl", "bootstrap", domain, str(path)], check=True)
    except (OSError, subprocess.CalledProcessError):
        if old is None:
            path.unlink(missing_ok=True)
        else:
            replace_file(path, old)
            if loaded:
                subprocess.run(["/bin/launchctl", "bootstrap", domain, str(path)], check=True)
        raise


if __name__ == "__main__":
    main()
    print("已启用工作台无人使用提醒，每天按 Mac 本地时间 21:00 检查。")
