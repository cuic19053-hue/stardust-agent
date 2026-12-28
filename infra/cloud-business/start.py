"""Launch the packaged JVM with only the selected systemd credential contract."""
import os
from pathlib import Path
import sys

BASE = (
    "SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "STARDUST_BUSINESS_SECRET",
    "STARDUST_BUSINESS_WORKER_SECRET", "STARDUST_JAVA_SUBMISSION_SECRET",
)
DIRECT_SECRETS = {
    "MATERIAL_SUBMIT_SECRET", "WORKBENCH_BACKEND_SECRET", "PURCHASE_BACKEND_SECRET", "USER_CONFIG_ENCRYPTION_KEY",
    "WORKBENCH_REDEEM_ENCRYPTION_KEY", "WOPALLY_WORKBENCH_API_KEY", "WOPALLY_WORKBENCH_API_KEY_ID",
    "WOPALLY_SERVICE_ACCESS_TOKEN", "WOPALLY_SERVICE_EMAIL", "WOPALLY_SERVICE_PASSWORD",
    "REVIEW_CONFIGURE_SECRET", "REVIEW_WORKER_SECRET", "BILLING_DIAGNOSTIC_TOKEN",
    "ADMIN_DASHBOARD_TOKEN", "OBSERVABILITY_WRITE_KEY", "SUB2_PAYMENT_WEBHOOK_SECRET",
    "ZHUANKUAI_PAID_TOKEN", "ZHUANKUAI_DELIVERY_TOKEN", "ZHUANKUAI_CARD_KEY",
}
DIRECT_SETTINGS = {
    "STARDUST_AI_ENGINE_URL", "STARDUST_SCHEDULER_PUBLIC_ORIGIN", "STARDUST_CREDENTIAL_BROKER",
    "MEMBERSHIP_CHECKOUT_ENABLED",
    "STARDUST_MATERIAL_QA_MODEL", "STARDUST_MATERIAL_QA_OLLAMA_PORT", "STARDUST_MATERIAL_QA_PROVIDER",
    "MATERIAL_PIPELINE_ENABLED", "MATERIAL_HARDENED_READY", "MATERIAL_WORKER_READY",
    "MATERIAL_PLATFORM_JOBS_READY", "CLOUD_REVIEW_ENABLED", "BILLING_BACKGROUND_RECONCILIATION",
    "WOPALLY_API_URL", "WOPALLY_ORIGIN_IP", "WOPALLY_MODEL_BASE_URL", "WOPALLY_CARD_SHOP_URL",
    "WOPALLY_WORKBENCH_API_KEY_ID", "WOPALLY_CARD_REDEEM_PATH", "WOPALLY_CARD_REDEEM_HISTORY_PATH", "WOPALLY_SERVICE_USER_ID",
    "WOPALLY_REDEEM_API_VERIFIED", "WOPALLY_ALLOWED_CARD_VALUES_CNY", "WORKBENCH_SHOW_SHOP_LINK",
    "WORKBENCH_VOUCHERS_APPROVED", "WORKBENCH_VOUCHERS_PAUSED", "WORKBENCH_MODEL_BUNDLE_READY",
    "WORKBENCH_MODEL_BUNDLE_PAUSED", "WORKBENCH_CARD_REDEMPTION_APPROVED", "WORKBENCH_CARD_REDEMPTION_PAUSED",
    "TURNSTILE_SITE_KEY", "OBSERVABILITY_ENABLED", "SUB2_PAYMENT_MAX_CNY", "APP_VERSION",
    "VERCEL_ENV", "VERCEL_GIT_COMMIT_SHA",
}
JAVA = "/usr/lib/jvm/java-17-openjdk-amd64/bin/java"
JVM_ARGS = (
    "-Xms32m", "-Xmx192m", "-Xss512k", "-XX:MaxMetaspaceSize=128m",
    "-XX:ReservedCodeCacheSize=48m", "-XX:MaxDirectMemorySize=32m",
    "-XX:ActiveProcessorCount=1", "-XX:+UseSerialGC", "-XX:+ExitOnOutOfMemoryError",
)


def launch(mode, ambient):
    if mode not in ("compat", "direct"):
        raise SystemExit("Unknown cloud business release mode.")
    direct = mode == "direct"
    directory = Path(ambient["CREDENTIALS_DIRECTORY"])
    names = {p.name for p in directory.iterdir()}
    allowed = set(BASE) | DIRECT_SECRETS if direct else set(BASE)
    if not directory.is_absolute() or not set(BASE).issubset(names) or not names.issubset(allowed):
        raise SystemExit("Systemd credentials do not match the selected release mode.")

    # Do not let relaxed Spring binding, JAVA_TOOL_OPTIONS or inherited settings
    # supply capabilities outside the unit's LoadCredential list.
    env = {
        "SPRING_CONFIG_IMPORT": f"configtree:{directory}/",
        "STARDUST_SOURCE_COMMIT": ambient["STARDUST_SOURCE_COMMIT"],
        "STARDUST_LISTEN_ADDRESS": "127.0.0.1",
        "STARDUST_BUSINESS_PORT": "18091",
    }
    if direct:
        env["STARDUST_AI_ENGINE_URL"] = "http://127.0.0.1:8000"
        env["STARDUST_BUSINESS_PORT"] = ambient.get("STARDUST_BUSINESS_PORT", "18092")
        env.update({k: ambient[k] for k in DIRECT_SETTINGS if k in ambient and k not in names})
    args = [JAVA, *JVM_ARGS, "-jar", "cloud-business.jar", "--stardust.direct-workbench=" + str(direct).lower()]
    return args, env


if __name__ == "__main__":
    args, env = launch(sys.argv[1], os.environ)
    os.execve(JAVA, args, env)
