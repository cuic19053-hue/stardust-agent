const { createHash } = require("node:crypto");
const fs = require("node:fs");
const { createVerifier } = require("sigstore");

const repository = "cuic19053-hue/stardust-agent";
const manifestName = "desktop-update.json";
const signatureName = "desktop-update.sigstore.json";
const releaseURL = `https://github.com/${repository}/releases`;
const versionPattern = /^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$/;
const shaPattern = /^[a-f0-9]{64}$/;

function compareVersions(left, right) {
  if (!versionPattern.test(left) || !versionPattern.test(right)) throw new Error("无效的桌面版本号。");
  const a = left.split(".").map(Number);
  const b = right.split(".").map(Number);
  return a[0] - b[0] || a[1] - b[1] || a[2] - b[2];
}

function nextVersion(base, latest) {
  if (!latest || compareVersions(base, latest) > 0) {
    compareVersions(base, base);
    return base;
  }
  const parts = latest.split(".").map(Number);
  parts[2] += 1;
  const version = parts.join(".");
  compareVersions(version, version);
  return version;
}

function assetName(version, platform, arch, extension) {
  return `Stardust-Agent-${version}-${platform}-${arch}.${extension}`;
}

async function sha256(file) {
  const hash = createHash("sha256");
  for await (const bytes of fs.createReadStream(file)) hash.update(bytes);
  return hash.digest("hex");
}

async function verifyManifest(bytes, bundle) {
  // GitHub signs an in-toto statement containing the manifest's SHA-256.
  const envelope = bundle?.dsseEnvelope;
  if (envelope?.payloadType !== "application/vnd.in-toto+json") throw new Error("无效的更新证明。");
  const verifier = await createVerifier({
    certificateIssuer: "https://token.actions.githubusercontent.com",
    certificateIdentityURI: "^https://github\\.com/cuic19053-hue/stardust-agent/\\.github/workflows/desktop-release\\.yml@refs/heads/main$",
  });
  await verifier.verify(bundle);
  const statement = JSON.parse(Buffer.from(envelope.payload, "base64"));
  const digest = createHash("sha256").update(bytes).digest("hex");
  if (statement._type !== "https://in-toto.io/Statement/v1" ||
      statement.predicateType !== "https://slsa.dev/provenance/v1" ||
      !statement.subject?.some((subject) => subject.name === manifestName && subject.digest?.sha256 === digest)) {
    throw new Error("更新清单与发布证明不匹配。");
  }
  return JSON.parse(bytes);
}

function releaseAsset(manifest, target) {
  compareVersions(manifest.version, manifest.version);
  const name = assetName(manifest.version, target.platform, target.arch, target.extension);
  const asset = manifest.assets?.[name];
  if (manifest.schema !== 1 || !shaPattern.test(asset?.sha256) ||
      !Number.isSafeInteger(asset?.size) || asset.size <= 0 || asset.size > 2_147_483_648) {
    throw new Error("更新清单缺少匹配的安装包。");
  }
  return { name, ...asset };
}

module.exports = { assetName, compareVersions, manifestName, nextVersion, releaseAsset, releaseURL, sha256, signatureName, verifyManifest };
