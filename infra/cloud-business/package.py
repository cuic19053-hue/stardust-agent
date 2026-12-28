"""Stage a locally built Spring Boot JAR and its deploy files. No network access."""
import argparse
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from zipfile import ZipFile

from start import DIRECT_SECRETS

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
ARTIFACT = ROOT / "cloud-business/target/cloud-business.jar"


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


CLASSES = "BOOT-INF/classes/"
APP = CLASSES + "website/stardust/cloud/"

# Per compiled bean, including Environment.getProperty string constants. The
# runtime-visible class condition is verified separately for every exception.
DIRECT_READERS = {
    "MATERIAL_SUBMIT_SECRET": {"DirectMaterialData", "DirectProjectFiles"},
    "WORKBENCH_BACKEND_SECRET": {"DirectMaterialReview", "DirectEngineResults", "DirectAgentRuns",
                                 "DirectBillingAdmin", "DirectBillingLedger", "DirectBillingSettings"},
    "PURCHASE_BACKEND_SECRET": {"DirectPurchaseEntitlements", "DirectStorefrontDelivery"},
    "ZHUANKUAI_PAID_TOKEN": {"DirectStorefrontDelivery"},
    "ZHUANKUAI_DELIVERY_TOKEN": {"DirectStorefrontDelivery"},
    "ZHUANKUAI_CARD_KEY": {"DirectStorefrontDelivery"},
    "USER_CONFIG_ENCRYPTION_KEY": {"DirectAccountConfig"},
    "STARDUST_AI_ENGINE_URL": {"DirectEngine"},
    "WORKBENCH_REDEEM_ENCRYPTION_KEY": {"DirectBillingRedemption", "DirectBillingSettings"},
    "WOPALLY_WORKBENCH_API_KEY": {"DirectBillingAdmin", "DirectBillingProvider", "DirectBillingSettings"},
    "WOPALLY_SERVICE_ACCESS_TOKEN": {"DirectBillingProvider", "DirectBillingSettings"},
    "WOPALLY_SERVICE_EMAIL": {"DirectBillingProvider", "DirectBillingSettings"},
    "WOPALLY_SERVICE_PASSWORD": {"DirectBillingProvider", "DirectBillingSettings"},
    "REVIEW_CONFIGURE_SECRET": {"DirectAgentRuns"},
    "REVIEW_WORKER_SECRET": {"DirectAgentRuns"},
    "BILLING_DIAGNOSTIC_TOKEN": {"DirectBillingAdmin"},
    "ADMIN_DASHBOARD_TOKEN": {"DirectBillingAdmin"},
    "OBSERVABILITY_WRITE_KEY": {"DirectAccountAudit"},
    "SUB2_PAYMENT_WEBHOOK_SECRET": {"DirectBilling"},
    "SUPABASE_SERVICE_ROLE_KEY": {"DirectBillingLedger", "DirectBillingSettings"},
    "WOPALLY_WORKBENCH_API_KEY_ID": {"DirectBillingSettings"},
    "WOPALLY_REVIEW_STANDBY_KEY_ID": set(),
}
COMPAT_REQUIRED = {
    "CloudIdentity": ("STARDUST_BUSINESS_WORKER_SECRET",),
    "CloudDatabaseBroker": ("STARDUST_JAVA_SUBMISSION_SECRET",),
    "CloudWorkerMeter": ("material_java_worker_meter",),
}
DIRECT_REQUIRED = {
    "DirectWorkbench": ("direct_spring",),
    "DirectEngine": ("STARDUST_AI_ENGINE_URL",),
    "DirectMaterialData": ("MATERIAL_SUBMIT_SECRET",),
    "DirectEngineResults": ("WORKBENCH_BACKEND_SECRET",),
    "DirectAccountConfig": ("USER_CONFIG_ENCRYPTION_KEY",),
}


def verify_direct_conditions(classes):
    if not classes:
        return
    # javap inspects the candidate as data, without loading application code.
    jdk = os.environ.get("JAVA_HOME")
    javap = Path(jdk) / "bin/javap" if jdk else "javap"
    with tempfile.TemporaryDirectory() as temp:
        paths = []
        for bean, data in classes.items():
            path = Path(temp) / (bean + ".class")
            path.write_bytes(data)
            paths.append(path)
        result = subprocess.run([javap, "-J-Duser.language=en", "-J-XX:ActiveProcessorCount=1", "-v", *paths],
                                capture_output=True, check=True, text=True)
    outputs = re.split(r"^Classfile .+\n", result.stdout, flags=re.M)[1:]
    if len(outputs) != len(paths):
        raise SystemExit("Cannot verify runtime annotations in the candidate JAR.")
    for bean, output in zip(classes, outputs):
        verify_condition(bean, output)


def verify_condition(bean, output):
    # Only the class attribute after the member table gates this Spring bean.
    attrs = output.partition("\n}\n")[2]
    visible = re.search(r"^RuntimeVisibleAnnotations:\n((?: +[^\n]*\n)+)", attrs, re.M)
    condition = re.search(r"^    org\.springframework\.boot\.autoconfigure\.condition\.ConditionalOnProperty\(\n"
                          r"((?:      [^\n]*\n)+)    \)$", visible[1], re.M) if visible else None
    if not condition or set(condition[1].split()) != {'name=["stardust.direct-workbench"]', 'havingValue="true"'}:
        raise SystemExit(f"{bean} must be conditional on stardust.direct-workbench=true.")


def verify_dependencies(data, location, bean=None):
    normalized = data.upper().replace(b".", b"_").replace(b"-", b"_")
    found = False
    for setting, allowed in DIRECT_READERS.items():
        token = setting.encode()
        if token not in normalized:
            continue
        if bean not in allowed:
            raise SystemExit(f"Unapproved dependency on {setting} in {location}.")
        if setting != "STARDUST_AI_ENGINE_URL":
            # Optional grants must not become startup requirements or carry
            # a bundled fallback value. DirectEngine always gets its origin.
            placeholder = rb"\$\{" + token + rb"(?=[:}])(?!:\})"
            if re.search(placeholder, normalized):
                raise SystemExit(f"Required or defaulted optional credential {setting} in {location}.")
        found = True
    return found


def verify_jar(path, mode="compat"):
    if mode not in ("compat", "direct"):
        raise SystemExit("Unknown release mode.")
    required = dict(COMPAT_REQUIRED)
    if mode == "direct":
        required.update(DIRECT_REQUIRED)
    with ZipFile(path) as jar:
        if len(jar.namelist()) != len(set(jar.namelist())):
            raise SystemExit("JAR contains duplicate entries.")
        manifest = jar.read("META-INF/MANIFEST.MF").decode().splitlines()
        entry = {"Start-Class: website.stardust.cloud.CloudApplication",
                 "Main-Class: org.springframework.boot.loader.launch.JarLauncher"}
        if not entry.issubset(manifest):
            raise SystemExit("Expected the dedicated executable Spring Boot JAR.")
        main = jar.read(APP + "CloudApplication.class")
        if main[:4] != bytes.fromhex("cafebabe") or int.from_bytes(main[6:8], "big") != 61:
            raise SystemExit("Build with JDK 21 targeting release 17 for the host JVM.")
        direct_beans = {}
        for item in jar.infolist():
            name = item.filename
            if name.startswith("BOOT-INF/lib/") and name.endswith(".jar"):
                with ZipFile(BytesIO(jar.read(item))) as lib:
                    for member in lib.infolist():
                        if not member.is_dir():
                            verify_dependencies(lib.read(member), f"{name}!/{member.filename}")
                continue
            if item.is_dir():
                continue
            if not name.startswith(CLASSES):
                verify_dependencies(jar.read(item), name)
                continue
            data = jar.read(item)
            bean = None
            if name.endswith(".class"):
                if len(data) < 8 or data[:4] != bytes.fromhex("cafebabe") or int.from_bytes(data[6:8], "big") > 61:
                    raise SystemExit(f"Invalid or newer-than-Java-17 bytecode in {name}.")
                if name.startswith(APP):
                    bean = name[len(APP):-len(".class")]
            if verify_dependencies(data, name, bean) or bean in DIRECT_REQUIRED:
                direct_beans[bean] = data
            for marker in required.pop(bean, ()):
                if marker.encode() not in data:
                    raise SystemExit(f"JAR missing {marker} in {name}. Rebuild the module.")
        if required:
            raise SystemExit(f"JAR missing required classes: {', '.join(sorted(required))}.")
        verify_direct_conditions(direct_beans)
        if jar.testzip() is not None:
            raise SystemExit("JAR integrity check failed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("compat", "direct"), default="compat")
    parser.add_argument("--credential", action="append", choices=sorted(DIRECT_SECRETS), default=[],
                        help="Mount this named file in the direct unit (repeat per grant).")
    options = parser.parse_args()
    mode = options.mode
    if mode != "direct" and options.credential:
        parser.error("--credential requires --mode direct")
    if not ARTIFACT.is_file():
        raise SystemExit("Build cloud-business/target/cloud-business.jar locally with Java 21 first.")
    commit = git("rev-parse", "HEAD")
    dirty = git("status", "--porcelain", "--untracked-files=all", "--",
                "cloud-business", "infra/cloud-business")
    source = commit + ("-dirty" if dirty else "")
    dist = HERE / "dist"
    dist.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dist) as temp:
        stage = Path(temp) / "release"
        stage.mkdir()
        jar = stage / "cloud-business.jar"
        shutil.copyfile(ARTIFACT, jar)
        jar.chmod(0o644)
        verify_jar(jar, mode)
        for name in ("journald.conf", "init-runtime.py", "start.py", "smoke.py"):
            shutil.copyfile(HERE / name, stage / name)
        service = "stardust-cloud-business"
        unit = (HERE / f"{service}.service").read_text()
        if mode == "direct":
            service += "-direct"
            unit = unit.replace("/opt/stardust-cloud-business/", f"/opt/{service}/")
            unit = unit.replace("User=stardust-business\n", "User=stardust-business-direct\n")
            unit = unit.replace("LogNamespace=stardust-cloud-business\n", f"LogNamespace={service}\n")
            unit = unit.replace("start.py compat\n", "start.py direct\n")
            if options.credential:
                unit += "\n[Service]\n"
                for name in sorted(set(options.credential)):
                    unit += f"LoadCredential={name}:/etc/stardust-cloud-business/direct/{name}\n"
        else:
            shutil.copyfile(HERE / "nginx-location.conf", stage / "nginx-location.conf")
        (stage / f"{service}.service").write_text(unit)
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
