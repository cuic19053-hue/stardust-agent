const fs = require("node:fs/promises");
const path = require("node:path");
const { assetName, sha256, manifestName, nextVersion, verifyManifest } = require("../update-manifest.cjs");

const targets = [
  ["mac", "dmg"], ["mac", "zip"], ["win", "exe"], ["linux", "deb"], ["linux", "tar.gz"],
];

async function main() {
  const [command, first, second] = process.argv.slice(2);
  if (command === "version") {
    console.log(nextVersion(first, second));
    return;
  }
  if (command === "verify") {
    const bytes = await fs.readFile(first);
    const bundle = JSON.parse(await fs.readFile(second));
    const manifest = await verifyManifest(bytes, bundle);
    console.log(`Verified the desktop manifest for v${manifest.version}.`);
    return;
  }
  if (command !== "manifest") throw new Error(`Unknown release command: ${command}`);

  const [directory, version] = [first, nextVersion(second)];
  const assets = {};
  for (const arch of ["arm64", "x64"]) {
    for (const [platform, extension] of targets) {
      const name = assetName(version, platform, arch, extension);
      const file = path.join(directory, name);
      const { size } = await fs.stat(file);
      if (size === 0) throw new Error(`Empty desktop asset: ${name}`);
      assets[name] = { sha256: await sha256(file), size };
    }
  }
  const manifest = JSON.stringify({ schema: 1, version, assets }, null, 2) + "\n";
  await fs.writeFile(path.join(directory, manifestName), manifest);
  const checksums = Object.entries(assets).map(([name, { sha256: digest }]) => `${digest}  ${name}\n`).join("");
  await fs.writeFile(path.join(directory, "SHA256SUMS.txt"), checksums);
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
