import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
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

function main() {
  const manifestPath = path.resolve(process.cwd(), "deployments", "sepolia.json");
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
  const npxBin = process.platform === "win32" ? "npx.cmd" : "npx";

  for (const name of ["ImageRegistry", "AccessPayment", "CacheAuditRegistry"] as const) {
    const entry = manifest.contracts[name];
    const args = [
      "hardhat",
      "verify",
      "--network",
      "sepolia",
      "--contract",
      entry.contractFqn,
      entry.address,
      ...entry.constructorArgs,
    ];
    console.log(`\n=== Verify ${name} ===`);
    console.log(`Command: npx ${args.join(" ")}`);
    if (!dryRun) {
      execFileSync(npxBin, args, { stdio: "inherit" });
    }
  }
}

main();
