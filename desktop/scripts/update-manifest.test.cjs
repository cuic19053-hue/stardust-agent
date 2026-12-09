const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { test } = require("node:test");
const { assetName, compareVersions, nextVersion, releaseAsset, verifyManifest } = require("../update-manifest.cjs");

test("the release version never goes backwards and respects a new floor", () => {
  assert.equal(nextVersion("2.2.1", "2.2.0"), "2.2.1");
  assert.equal(nextVersion("2.2.1", "2.2.9"), "2.2.10");
  assert.equal(nextVersion("3.0.0", "2.2.40"), "3.0.0");
  assert.equal(compareVersions("2.2.10", "2.2.9"), 1);
  assert.throws(() => nextVersion("2.2.1", "../../2.2.0"));
});

test("only the expected artifact with a valid digest and size can be selected", () => {
  const asset = { sha256: "a".repeat(64), size: 10 };
  const manifest = { schema: 1, version: "2.2.1", assets: { "Stardust-Agent-2.2.1-win-arm64.exe": asset } };
  assert.deepEqual(releaseAsset(manifest, { platform: "win", arch: "arm64", extension: "exe" }),
    { name: "Stardust-Agent-2.2.1-win-arm64.exe", ...asset });
  assert.throws(() => releaseAsset(manifest, { platform: "win", arch: "x64", extension: "exe" }));
  asset.size = 0;
  assert.throws(() => releaseAsset(manifest, { platform: "win", arch: "arm64", extension: "exe" }));
});

test("a manifest without a valid provenance bundle is refused", async () => {
  await assert.rejects(verifyManifest(Buffer.from('{"version":"2.2.1"}'), {}));
});

test("release packaging requires all architectures and lists the exact bytes", async () => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "stardust-manifest-"));
  const script = path.join(__dirname, "update-release.cjs");
  const names = [];
  try {
    assert.throws(() => execFileSync(process.execPath, [script, "manifest", directory, "2.2.1"], { stdio: "ignore" }));
    for (const arch of ["arm64", "x64"]) {
      for (const [platform, extension] of [["mac", "dmg"], ["mac", "zip"], ["win", "exe"], ["linux", "deb"], ["linux", "tar.gz"]]) {
        const name = assetName("2.2.1", platform, arch, extension);
        names.push(name);
        await fs.writeFile(path.join(directory, name), "abc");
      }
    }
    execFileSync(process.execPath, [script, "manifest", directory, "2.2.1"]);
    const manifest = JSON.parse(await fs.readFile(path.join(directory, "desktop-update.json")));
    assert.deepEqual(Object.keys(manifest.assets).sort(), names.sort());
    assert.deepEqual(Object.values(manifest.assets)[0], {
      size: 3, sha256: "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    });
  } finally {
    await fs.rm(directory, { recursive: true, force: true });
  }
});
