"""Start the single-user Java workbench and its two private Python processes."""
import getpass
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def java_executable():
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        preferred = Path(java_home) / "bin/java"
        if preferred.is_file():
            return str(preferred)
    local = ROOT / "business/.toolchain/jdk/bin/java"
    return str(local) if local.is_file() else shutil.which("java")


def local_environment():
    directory = os.environ.get("STARDUST_JAVA_DATA_DIR") or ROOT / ".agent-data/java-workbench"
    folder = Path(directory).expanduser().resolve()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    inherited = (
        "HOME", "PATH", "LANG", "TMPDIR", "OLLAMA_MODEL", "OLLAMA_HOST",
        "STARDUST_PORT", "STARDUST_PYTHON_PORT", "STARDUST_CHAPTER_LIMIT",
    )
    env = {name: os.environ[name] for name in inherited if name in os.environ}
    env["PROPOSAL_AGENT_DATA_DIR"] = str(folder)
    env["PYTHONPATH"] = os.pathsep.join(map(str, (ROOT, ROOT / "server")))
    return env


def main():
    jar = ROOT / "business/target/innovation-business-0.1.0.jar"
    java = java_executable()
    if not java or not jar.is_file():
        sys.exit("请先用 JDK 21 执行 mvn -f business/pom.xml package")
    password = os.environ.get("STARDUST_PASSWORD") or getpass.getpass("设置本次工作台登录密码（至少 12 位）：")
    if len(password) < 12:
        sys.exit("本地密码至少需要 12 位")
    env = local_environment()
    token = secrets.token_urlsafe(36)
    gateway_token = secrets.token_urlsafe(36)
    subprocess.run([sys.executable, "-c", "from proposal.storage import Store; Store()"], env=env, check=True)
    port = env.get("STARDUST_PORT", "8080")
    backend = env.get("STARDUST_PYTHON_PORT", "8101")
    processes = []
    try:
        processes.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
            "--port", backend, "--no-proxy-headers"], cwd=ROOT, env={**env, "STARDUST_LOCAL_GATEWAY_TOKEN": gateway_token}))
        processes.append(subprocess.Popen([java, "-jar", str(jar)], cwd=ROOT, env={**env,
            "STARDUST_PASSWORD": password, "STARDUST_LOCAL_GATEWAY_TOKEN": gateway_token, "STARDUST_WORKER_TOKEN": token}))
        processes.append(subprocess.Popen([sys.executable, str(ROOT / "server/java_chapter_worker.py")], cwd=ROOT,
            env={**env, "STARDUST_WORKER_TOKEN": token}))
        print(f"工作台 http://127.0.0.1:{port} ，用户名 student。", flush=True)
        while all(p.poll() is None for p in processes):
            time.sleep(0.5)
        raise SystemExit("工作台子进程已退出，请检查上方日志。")
    except KeyboardInterrupt:
        pass
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    main()
