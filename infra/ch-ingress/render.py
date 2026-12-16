"""Render private CH ingress configuration in an owner-only dispatch directory."""
import json
import os
import re
import sys
from pathlib import Path
from uuid import UUID

root = Path(__file__).resolve().parent


def render(directory):
    os.umask(0o077)
    if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ValueError("expected private local directory")
    for file in ("tunnel.json", "keys.json"):
        f = directory / file
        if f.is_symlink() or not f.is_file() or f.stat().st_mode & 0o077:
            raise ValueError("unprotected input")
    tunnel = str(UUID(json.loads((directory / "tunnel.json").read_text())["TunnelID"]))
    secret = json.loads((directory / "keys.json").read_text())["CH_GATEWAY_KEY"]
    if not re.fullmatch(r"[a-f0-9]{64}", secret):
        raise ValueError("invalid secret format")
    for tpl, name, placeholder, replacement in (
        ("tunnel.yml.in", "tunnel.yml", "TUNNEL_ID", tunnel),
        ("origin.conf.in", "nginx.conf", "EDGE_SECRET", secret),
    ):
        data = (root / tpl).read_text()
        if data.count(placeholder) != 1:
            raise ValueError("invalid template")
        with (directory / name).open("x") as stream:
            stream.write(data.replace(placeholder, replacement))


if __name__ == "__main__":
    render(Path(sys.argv[1]).resolve())
