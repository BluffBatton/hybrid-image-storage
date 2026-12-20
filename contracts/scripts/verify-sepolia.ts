import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";

interface DeployedEntry {
  address: string;
  contractFqn: string;
  constructorArgs: string[];
}

interface DeploymentManifest {
  network: string;
  chainId: number;
  contracts: Record<string, DeployedEntry>;
}

const require = createRequire(import.meta.url);

function resolveHardhatCliPath(): string {
  const pkgPath = require.resolve("hardhat/package.json");
  const pkg = JSON.parse(readFileSync(pkgPath, "utf-8")) as {
    bin?: string | Record<string, string>;
  };
  const relBin = typeof pkg.bin === "string" ? pkg.bin : pkg.bin?.hardhat;
  if (!relBin) {
    throw new Error("Unable to locate Hardhat CLI entry point in hardhat/package.json");
  }
  return path.resolve(path.dirname(pkgPath), relBin);
}

function main() {
  const manifestPath = process.env.VERIFY_MANIFEST_PATH
    ? path.resolve(process.env.VERIFY_MANIFEST_PATH)
    : path.resolve(process.cwd(), "deployments", "sepolia.json");
  if (!existsSync(manifestPath)) {
    throw new Error(
      `Sepolia deployment manifest not found at ${manifestPath}. Run npm run deploy:sepolia first.`,
    );
  }

  const manifest = JSON.parse(readFileSync(manifestPath, "utf-8")) as DeploymentManifest;
  if (manifest.chainId !== 11155111) {
    throw new Error(`Expected Sepolia chainId=11155111, found ${manifest.chainId}`);
  }

  const dryRun = process.env.VERIFY_DRY_RUN === "true";
  const hardhatCli = resolveHardhatCliPath();

  for (const name of ["ImageRegistry", "AccessPayment", "CacheAuditRegistry"] as const) {
    const entry = manifest.contracts[name];
    if (!entry?.address || !entry?.contractFqn || !Array.isArray(entry.constructorArgs)) {
      throw new Error(`Incomplete deployment entry for ${name} in ${manifestPath}`);
    }
    const args = [
      "verify",
      "etherscan",
      "--network",
      "sepolia",
      "--build-profile",
      "default",
      "--contract",
      entry.contractFqn,
      entry.address,
      ...entry.constructorArgs,
    ];
    console.log(`\n=== Verify ${name} ===`);
    console.log(`Command: npx hardhat ${args.join(" ")}`);
    if (!dryRun) {
      // Invoke Node directly on Hardhat's JS CLI to avoid Windows .cmd EINVAL (CVE-2024-27980)
      // without enabling shell argument interpolation.
      execFileSync(process.execPath, [hardhatCli, ...args], { stdio: "inherit" });
    }
  }
}

main();
