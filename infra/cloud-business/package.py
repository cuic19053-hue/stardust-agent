"""Stage a locally built Spring Boot JAR and its deploy files. No network access."""
from hashlib import sha256
from pathlib import Path
import shutil
import subprocess
import tempfile
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
ARTIFACT = ROOT / "cloud-business/target/cloud-business.jar"
WORKER_FILES = ("server/material_worker.py", "server/proposal/material_jobs.py",
                "server/proposal/cloud_business.py")


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def verify_jar(path):
    app = "website.stardust.cloud.CloudApplication"
    with ZipFile(path) as jar:
        manifest = jar.read("META-INF/MANIFEST.MF").decode().splitlines()
        required = {"Start-Class: " + app, "Main-Class: org.springframework.boot.loader.launch.JarLauncher"}
        if not required.issubset(manifest):
            raise SystemExit("Expected the dedicated executable Spring Boot JAR.")
        with jar.open("BOOT-INF/classes/" + app.replace(".", "/") + ".class") as main:
            header = main.read(8)
        if header[:4] != bytes.fromhex("cafebabe") or int.from_bytes(header[6:], "big") != 61:
            raise SystemExit("Build with JDK 21 targeting release 17 for the host JVM.")
        for name in jar.namelist():
            if name.startswith("BOOT-INF/classes/") and name.endswith(".class"):
                with jar.open(name) as item:
                    if int.from_bytes(item.read(8)[6:], "big") > 61:
                        raise SystemExit("Application contains newer-than-Java-17 bytecode.")
        # A previous JAR used the primary key on the worker and needed sealed Vercel settings.
        app_config = b"\n".join(jar.read(name) for name in jar.namelist()
                                if name.startswith("BOOT-INF/classes/") and not name.endswith("/"))
        for setting in (b"STARDUST_BUSINESS_WORKER_SECRET", b"STARDUST_BROKER_URL",
                        b"STARDUST_JAVA_SUBMISSION_SECRET"):
            if setting not in app_config:
                raise SystemExit("JAR predates the approved credential contract. Rebuild the module.")
        sealed = (b"${MATERIAL_SUBMIT_SECRET", b"${WORKBENCH_BACKEND_SECRET",
                  b"${WOPALLY_WORKBENCH_API_KEY_ID", b"${WOPALLY_REVIEW_STANDBY_KEY_ID")
        if any(setting in app_config for setting in sealed):
            raise SystemExit("JAR still requests legacy Vercel settings.")
        if jar.testzip() is not None:
            raise SystemExit("JAR integrity check failed.")


def main():
    if not ARTIFACT.is_file():
        raise SystemExit("Build cloud-business/target/cloud-business.jar locally with Java 21 first.")
    commit = git("rev-parse", "HEAD")
    dirty = git("status", "--porcelain", "--untracked-files=all", "--",
                "cloud-business", "infra/cloud-business", *WORKER_FILES)
    source = commit + ("-dirty" if dirty else "")
    dist = HERE / "dist"
    dist.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dist) as temp:
        stage = Path(temp) / "release"
        stage.mkdir()
        jar = stage / "cloud-business.jar"
        shutil.copyfile(ARTIFACT, jar)
        jar.chmod(0o644)
        verify_jar(jar)
        for name in ("stardust-cloud-business.service", "journald.conf", "init-runtime.py",
                     "nginx-location.conf", "smoke.py"):
            shutil.copyfile(HERE / name, stage / name)
        for name in WORKER_FILES:
            path = stage / "worker" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, path)
        (stage / "release.env").write_text(f"STARDUST_SOURCE_COMMIT={source}\n")
        sums = stage / "SHA256SUMS"
        files = sorted(p.relative_to(stage) for p in stage.rglob("*") if p.is_file())
        sums.write_text("".join(f"{digest(stage / name)}  {name}\n" for name in files))
        fingerprint = digest(sums)
        release = dist / fingerprint
        if release.exists():
            if any(not (release / name).is_file() or digest(release / name) != digest(stage / name)
                   for name in [*files, Path("SHA256SUMS")]):
                raise SystemExit("Existing release failed integrity verification.")
        else:
            stage.rename(release)
    print(f"{release}\nSHA256SUMS SHA-256 {fingerprint}\nSource {source}")


if __name__ == "__main__":
    main()
