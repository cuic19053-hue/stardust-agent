"""Stage the reviewed code and pinned, previously verified worker runtime. No credentials."""
import argparse
from hashlib import sha256
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT).decode().strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image-id", required=True)
    image = parser.parse_args().image_id
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        parser.error("Use the exact local Docker image ID verified for this host")
    if git("status", "--porcelain"):
        raise SystemExit("Commit the reviewed changes before building")
    out = HERE / "dist"
    out.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as parent:
        stage = Path(parent) / "bundle"
        stage.mkdir()
        for name in ("start.sh", "stardust-offline.service", "30-offline.conf", "probe.py"):
            shutil.copyfile(HERE / name, stage / name)
        (stage / "commit").write_text(git("rev-parse", "HEAD") + "\n")
        (stage / "image.id").write_text(image + "\n")
        files = git("-c", "core.quotepath=false", "ls-files", "-z", "--",
                    "server/offline_compute.py", "server/proposal", "utils", "index.json", "subskills")
        for filename in files.rstrip("\0").split("\0"):
            src = ROOT / filename
            if not src.is_file() or src.is_symlink() or src.suffix not in {".py", ".json", ".md", ".txt", ".yaml", ".yml"}:
                continue
            dst = stage / "app" / filename
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        sums = "".join(f"{sha256(p.read_bytes()).hexdigest()}  {p.relative_to(stage)}\n"
                       for p in sorted(stage.rglob("*")) if p.is_file())
        (stage / "SHA256SUMS").write_text(sums)
        final = out / sha256(sums.encode()).hexdigest()
        if final.exists():
            subprocess.run(["shasum", "-a", "256", "-c", "SHA256SUMS"], cwd=final,
                           check=True, stdout=subprocess.DEVNULL)
            if (final / "SHA256SUMS").read_text() != sums:
                raise ValueError("Stale package")
        else:
            stage.rename(final)
        print(final)


if __name__ == "__main__":
    main()
