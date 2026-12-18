"""Build a content-addressed amd64 package from the Git tree, uv.lock and a pinned base."""
import argparse
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def capture(*args):
    return subprocess.check_output(args, cwd=ROOT).decode()


def dependencies(stage):
    # Match the project's default serverless dependencies plus the ASGI executable.
    # The base image supplies the worker's optional PDF, drawing and OCR libraries.
    lock = capture("uv", "export", "--frozen", "--no-dev", "--no-emit-project")
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    uvicorn, = [p for p in packages if p["name"] == "uvicorn"]
    hashes = " ".join("--hash=" + wheel["hash"] for wheel in uvicorn["wheels"])
    (stage / "cloud.lock").write_text(lock + f"uvicorn=={uvicorn['version']} {hashes}\n")
    subprocess.run([
        "uv", "pip", "install", "--target", str(stage / "vendor"),
        "--python-version", "3.12", "--python-platform", "x86_64-manylinux_2_28",
        "--no-deps", "--require-hashes", "--only-binary", ":all:", "-r", str(stage / "cloud.lock"),
    ], cwd=ROOT, check=True)
    vendor = stage / "vendor"
    for item in vendor.rglob("*"):
        if item.is_symlink():
            raise ValueError("Unexpected link in dependencies")
        if item.is_file() and (
            item.relative_to(vendor).parts[0] == "bin" or item.suffix == ".pyc"
            or item.name in {".lock", "uv_cache.json", "uv_build.json", "INSTALLER", "RECORD"}
        ):
            item.unlink()


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--image-id", required=True)
    image = cli.parse_args().image_id
    if not re.fullmatch("sha256:[0-9a-f]{64}", image):
        cli.error("Pass the full digest of the approved CH worker image")
    if capture("git", "status", "--porcelain"):
        raise SystemExit("Commit the reviewed inputs first.")
    commit = capture("git", "rev-parse", "HEAD").strip()
    out = HERE / "dist"
    out.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp) / "release"
        stage.mkdir()
        (stage / "image.id").write_text(image + "\n")
        (stage / "commit").write_text(commit + "\n")
        dependencies(stage)
        names = capture("git", "ls-files", "-z", "--", "server", "utils", "index.json", "subskills", "infra/ch-engine")
        for name in names.rstrip("\0").split("\0"):
            src = ROOT / name
            if src.is_symlink() or not src.is_file() or src.name.startswith(".env"):
                raise ValueError("Invalid release input")
            if src.parent == HERE:
                if src.name not in {"engine.py", "start.py", "ops.py"} and src.suffix not in {".service", ".socket", ".conf"}:
                    continue
                target = stage / src.name
            elif name.startswith("infra/"):
                continue
            else:
                target = stage / "app" / name
                target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(src, target)
        if (capture("git", "rev-parse", "HEAD").strip() != commit or capture("git", "status", "--porcelain")):
            raise SystemExit("Inputs changed during assembly")
        manifest = []
        for file in sorted(stage.rglob("*")):
            file.chmod(0o755 if file.is_dir() else 0o444)
            if file.is_file():
                manifest.append(f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.relative_to(stage)}\n")
        encoded = "".join(manifest).encode()
        (stage / "SHA256SUMS").write_bytes(encoded)
        final = out / hashlib.sha256(encoded).hexdigest()
        if final.exists():
            if (final / "SHA256SUMS").read_bytes() != encoded:
                raise SystemExit("Existing manifest changed")
            subprocess.run(["shasum", "-a", "256", "-c", "SHA256SUMS"], check=True, cwd=final,
                           stdout=subprocess.DEVNULL)
        else:
            stage.rename(final)
        print(final)


if __name__ == "__main__":
    main()
