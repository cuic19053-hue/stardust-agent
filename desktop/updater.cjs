const { app, dialog, Menu, shell } = require("electron");
const { execFileSync, spawn } = require("node:child_process");
const { createHash } = require("node:crypto");
const fs = require("node:fs");
const fsp = require("node:fs/promises");
const path = require("node:path");
const { Readable, Transform } = require("node:stream");
const { pipeline } = require("node:stream/promises");
const { setTimeout: delay } = require("node:timers/promises");
const {
  compareVersions, manifestName, releaseAsset, releaseURL, sha256, signatureName, verifyManifest,
} = require("./update-manifest.cjs");

const checkInterval = 6 * 60 * 60 * 1000;

function installLock() {
  return path.join(app.getPath("userData"), "desktop-installing");
}

async function resumeAfterInstall() {
  if (!app.isPackaged || process.platform === "win32") return false;
  const lock = installLock();
  if (!fs.existsSync(lock)) return false;
  while (true) {
    const owner = await fsp.readFile(lock, "utf8").catch(() => "");
    const pid = Number(owner);
    if (!Number.isSafeInteger(pid) || pid <= 0) break;
    try { process.kill(pid, 0); } catch { break; }
    await delay(300);
  }
  await fsp.rm(lock, { force: true });
  // This process was started from the previous bundle while it was being replaced.
  app.relaunch();
  app.exit();
  return true;
}

function installTarget() {
  const arch = process.arch;
  const exe = process.execPath;
  if (!["arm64", "x64"].includes(arch)) return null;
  if (process.platform === "win32") return { platform: "win", arch, extension: "exe" };
  if (process.platform === "darwin") {
    const directory = path.resolve(exe, "../../..");
    if (!directory.endsWith(".app") || directory.includes("/AppTranslocation/")) return null;
    return { platform: "mac", arch, extension: "zip", directory };
  }
  if (process.platform !== "linux") return null;
  try {
    execFileSync("/usr/bin/dpkg-query", ["-S", exe], { stdio: "ignore", timeout: 2000 });
    fs.accessSync("/usr/bin/pkexec", fs.constants.X_OK);
    return { platform: "linux", arch, extension: "deb" };
  } catch {
    const directory = path.dirname(exe);
    // The archive extracts to its own directory. Only replace that directory.
    const expected = new RegExp(`^Stardust-Agent-[0-9]+\\.[0-9]+\\.[0-9]+-linux-${arch}$`);
    if (expected.test(path.basename(directory)) && exe === path.join(directory, "stardust-agent")) {
      return { platform: "linux", arch, extension: "tar.gz", directory };
    }
    return null;
  }
}

async function responseFrom(url, timeout) {
  const response = await fetch(url, { signal: AbortSignal.timeout(timeout) });
  if (!response.ok || !response.body) throw new Error(`下载请求失败（HTTP ${response.status}）。`);
  return response.body;
}

async function getSmallFile(url) {
  const chunks = [];
  let size = 0;
  for await (const chunk of await responseFrom(url, 45_000)) {
    size += chunk.length;
    if (size > 512 * 1024) throw new Error("更新清单或发布证明过大。");
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

async function download(url, file, asset) {
  const hash = createHash("sha256");
  let size = 0;
  const validator = new Transform({
    transform(chunk, _encoding, callback) {
      size += chunk.length;
      if (size > asset.size) return callback(new Error("更新包超过预期大小。"));
      hash.update(chunk);
      callback(null, chunk);
    },
  });
  const temporary = `${file}.partial`;
  try {
    await pipeline(
      Readable.fromWeb(await responseFrom(url, 45 * 60 * 1000)), validator,
      fs.createWriteStream(temporary, { mode: 0o700, flags: "wx" }),
    );
    if (size !== asset.size || hash.digest("hex") !== asset.sha256) throw new Error("更新包校验失败。");
    await fsp.rename(temporary, file);
  } finally {
    await fsp.rm(temporary, { force: true });
  }
}

function runInstaller(target, pending, relaunch, servicePID, logPath) {
  const log = fs.openSync(logPath, "a", 0o600);
  const lock = target.platform === "win" ? null : installLock();
  try {
    let command = pending.file;
    // NSIS reuses the installation directory saved by the first installation.
    let args = ["/S", "--updated", ...(relaunch ? ["--force-run"] : [])];
    if (target.platform !== "win") {
      command = "/bin/sh";
      const script = fs.readFileSync(path.join(__dirname, "install-update.sh"), "utf8");
      args = [
        "-c", script, "stardust-install-update", target.extension, pending.file, target.directory || "",
        relaunch ? "yes" : "no", process.execPath, String(process.pid), String(servicePID || 0), lock,
      ];
    }
    const child = spawn(command, args, { detached: true, cwd: path.dirname(pending.file), stdio: ["ignore", log, log] });
    child.on("error", (error) => {
      if (lock) fs.rmSync(lock, { force: true });
      console.error("Desktop update installer:", error.message);
    });
    if (lock && child.pid) fs.writeFileSync(lock, String(child.pid), { mode: 0o600 });
    child.unref();
  } finally {
    fs.closeSync(log);
  }
}

function createDesktopUpdater(logPath) {
  if (!app.isPackaged || app.commandLine.hasSwitch("stardust-diagnostics")) return null;
  const target = installTarget();
  if (!target) return null;
  const userData = app.getPath("userData");
  if (target.directory && (userData === target.directory || userData.startsWith(target.directory + path.sep))) return null;
  const root = path.join(userData, "desktop-update");
  let pending = null;
  let checkInProgress;
  let relaunch = false;

  function restartItem() {
    return Menu.getApplicationMenu()?.getMenuItemById("stardust-restart-and-update");
  }

  async function check() {
    if (target.directory) await fsp.access(path.dirname(target.directory), fs.constants.W_OK);
    await fsp.mkdir(root, { recursive: true, mode: 0o700 });
    const manifestBytes = await getSmallFile(`${releaseURL}/latest/download/${manifestName}`);
    const version = JSON.parse(manifestBytes).version;
    if (compareVersions(version, app.getVersion()) <= 0) {
      pending = null;
      const item = restartItem();
      if (item) item.enabled = false;
      await fsp.rm(root, { recursive: true, force: true });
      return "当前已是最新版本。";
    }
    const release = `${releaseURL}/download/desktop-v${version}`;
    const bundle = JSON.parse(await getSmallFile(`${release}/${signatureName}`));
    const manifest = await verifyManifest(manifestBytes, bundle);
    const asset = releaseAsset(manifest, target);
    const file = path.join(root, asset.name);
    const stat = await fsp.lstat(file).catch(() => null);
    if (!stat?.isFile() || stat.size !== asset.size || await sha256(file) !== asset.sha256) {
      await fsp.rm(file, { force: true });
      // A previous process can leave an interrupted transfer behind.
      await fsp.rm(`${file}.partial`, { force: true });
      await download(`${release}/${asset.name}`, file, asset);
    }
    pending = { file, version };
    const item = restartItem();
    if (item) item.enabled = true;
    for (const name of await fsp.readdir(root)) {
      if (name !== asset.name) await fsp.rm(path.join(root, name), { force: true });
    }
    return `v${version} 已下载，将在退出工作台时安装。`;
  }

  async function checkForUpdates(manual = false) {
    if (!checkInProgress) checkInProgress = check().finally(() => { checkInProgress = undefined; });
    try {
      const detail = await checkInProgress;
      if (manual) await dialog.showMessageBox({ message: "桌面版更新", detail });
    } catch (error) {
      console.error("Desktop update:", error.message);
      if (manual) {
        const { response } = await dialog.showMessageBox({
          message: "暂时无法检查或下载更新", detail: error.message, buttons: ["关闭", "打开发行页"],
        });
        if (response === 1) await shell.openExternal(`${releaseURL}/latest`);
      }
    }
  }

  return {
    menu: [
      { label: "检查桌面版更新", click: () => void checkForUpdates(true) },
      { label: "重启并安装更新", id: "stardust-restart-and-update", enabled: false,
        click: () => { relaunch = true; app.quit(); } },
    ],
    start() {
      setTimeout(() => void checkForUpdates(), 10_000).unref();
      setInterval(() => void checkForUpdates(), checkInterval).unref();
    },
    apply(servicePID) {
      if (!pending) return;
      try { runInstaller(target, pending, relaunch, servicePID, logPath); }
      catch (error) { console.error("Desktop update installer:", error.message); }
    },
  };
}

module.exports = { createDesktopUpdater, resumeAfterInstall };
