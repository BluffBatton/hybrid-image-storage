import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { network } from "hardhat";
import type { Contract } from "ethers";

function asSigner(contract: Contract, signer: Parameters<Contract["connect"]>[0]): Contract {
  return contract.connect(signer) as Contract;
}

async function gasOf(txPromise: Promise<{ wait: () => Promise<{ gasUsed: bigint } | null> }>): Promise<number> {
  const tx = await txPromise;
  const receipt = await tx.wait();
  if (!receipt) {
    throw new Error("Transaction receipt missing");
  }
  return Number(receipt.gasUsed);
}

async function main() {
  const connection = await network.create();
  const { ethers, networkHelpers } = connection;
  const [deployer, admin, pauser, oracle, newOracle, owner, buyer1, buyer2, otherUser] =
    await ethers.getSigners();

  // Fixed, identical inputs used before and after optimizations
  const cid1 = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"; // 59 bytes
  const cid2 = "bafybeihkoviema7g3gxyt6la7vd5ho32ictqbilu3wnlo3rs7ewhnp7lly"; // 59 bytes
  const reportUri1 = "ipfs://bafkreia4mqwjm7k7mgyiopxpsnama4pynrrnf3a3xwpryul5xdzps62faa"; // 66 bytes
  const reportUri2 = "ipfs://bafkreigdveftwtxjsiv5n6zhxev4wsxb6vipomdjkx554x6z6mqdrkmlvm"; // 66 bytes
  const hash1 = ethers.sha256(ethers.toUtf8Bytes("benchmark-image-1"));
  const hash2 = ethers.sha256(ethers.toUtf8Bytes("benchmark-image-2"));
  const inputHash = ethers.sha256(ethers.toUtf8Bytes("benchmark-features-2026-10-05"));
  const reportHash1 = ethers.sha256(ethers.toUtf8Bytes("benchmark-report-1"));
  const reportHash2 = ethers.sha256(ethers.toUtf8Bytes("benchmark-report-2"));
  const modelVersion = ethers.encodeBytes32String("mock-v1.0");
  const price1 = ethers.parseEther("0.1");
  const price2 = ethers.parseEther("0.2");

  // 1. Deployment measurements (fresh contracts)
  const regTx = await ethers.deployContract("ImageRegistry", [admin.address, pauser.address], deployer);
  const regReceipt = await regTx.deploymentTransaction()!.wait();
  const regAddr = await regTx.getAddress();
  const regCodeBytes = (await ethers.provider.getCode(regAddr)).length / 2 - 1;

  const payTx = await ethers.deployContract(
    "AccessPayment",
    [regAddr, admin.address, pauser.address],
    deployer,
  );
  const payReceipt = await payTx.deploymentTransaction()!.wait();
  const payAddr = await payTx.getAddress();
  const payCodeBytes = (await ethers.provider.getCode(payAddr)).length / 2 - 1;

  const audTx = await ethers.deployContract(
    "CacheAuditRegistry",
    [admin.address, pauser.address, oracle.address],
    deployer,
  );
  const audReceipt = await audTx.deploymentTransaction()!.wait();
  const audAddr = await audTx.getAddress();
  const audCodeBytes = (await ethers.provider.getCode(audAddr)).length / 2 - 1;

  const deployments = {
    ImageRegistry: { gasUsed: Number(regReceipt!.gasUsed), runtimeBytes: regCodeBytes },
    AccessPayment: { gasUsed: Number(payReceipt!.gasUsed), runtimeBytes: payCodeBytes },
    CacheAuditRegistry: { gasUsed: Number(audReceipt!.gasUsed), runtimeBytes: audCodeBytes },
  };

  // 2. State-changing function benchmarks on controlled states
  const functions: Array<{ contract: string; fn: string; scenario: string; gasUsed: number }> = [];
  const record = (contract: string, fn: string, scenario: string, gasUsed: number) => {
    functions.push({ contract, fn, scenario, gasUsed });
  };

  // --- ImageRegistry ---
  record("ImageRegistry", "registerImage", "1st image (cold)", await gasOf(asSigner(regTx, owner).registerImage(cid1, hash1)));
  record("ImageRegistry", "registerImage", "2nd image (warm)", await gasOf(asSigner(regTx, owner).registerImage(cid2, hash2)));
  record("ImageRegistry", "suspendImage", "Active -> Suspended", await gasOf(asSigner(regTx, owner).suspendImage(1n)));
  record("ImageRegistry", "activateImage", "Suspended -> Active", await gasOf(asSigner(regTx, owner).activateImage(1n)));
  record("ImageRegistry", "pause", "PAUSER_ROLE", await gasOf(asSigner(regTx, pauser).pause()));
  record("ImageRegistry", "unpause", "PAUSER_ROLE", await gasOf(asSigner(regTx, pauser).unpause()));
  const irPauserRole = await regTx.PAUSER_ROLE();
  record("ImageRegistry", "grantRole", "PAUSER_ROLE", await gasOf(asSigner(regTx, admin).grantRole(irPauserRole, otherUser.address)));
  record("ImageRegistry", "revokeRole", "PAUSER_ROLE", await gasOf(asSigner(regTx, admin).revokeRole(irPauserRole, otherUser.address)));
  await asSigner(regTx, admin).grantRole(irPauserRole, otherUser.address);
  record("ImageRegistry", "renounceRole", "PAUSER_ROLE", await gasOf(asSigner(regTx, otherUser).renounceRole(irPauserRole, otherUser.address)));

  // --- AccessPayment ---
  record("AccessPayment", "setSale", "1st enable (0 -> non-zero)", await gasOf(asSigner(payTx, owner).setSale(1n, price1, true)));
  record("AccessPayment", "setSale", "update price (warm)", await gasOf(asSigner(payTx, owner).setSale(1n, price2, true)));
  record("AccessPayment", "setSale", "disable (reset to 0)", await gasOf(asSigner(payTx, owner).setSale(1n, 0n, false)));
  await asSigner(payTx, owner).setSale(1n, price1, true);
  record("AccessPayment", "grantAccess", "free grant", await gasOf(asSigner(payTx, owner).grantAccess(1n, otherUser.address)));
  record("AccessPayment", "revokeAccess", "revoke granted", await gasOf(asSigner(payTx, owner).revokeAccess(1n, otherUser.address)));

  const deadline = BigInt((await networkHelpers.time.latest()) + 3600);
  record("AccessPayment", "buyAccess", "1st purchase (owner balance 0 -> >0)", await gasOf(asSigner(payTx, buyer1).buyAccess(1n, deadline, { value: price1 })));
  record("AccessPayment", "buyAccess", "2nd purchase (owner balance >0 -> >0)", await gasOf(asSigner(payTx, buyer2).buyAccess(1n, deadline, { value: price1 })));
  record("AccessPayment", "withdraw", "partial (balance >0 -> >0)", await gasOf(asSigner(payTx, owner).withdraw(price1)));
  record("AccessPayment", "withdraw", "full (balance >0 -> 0)", await gasOf(asSigner(payTx, owner).withdraw(price1)));
  record("AccessPayment", "pause", "PAUSER_ROLE", await gasOf(asSigner(payTx, pauser).pause()));
  record("AccessPayment", "unpause", "PAUSER_ROLE", await gasOf(asSigner(payTx, pauser).unpause()));
  const apPauserRole = await payTx.PAUSER_ROLE();
  record("AccessPayment", "grantRole", "PAUSER_ROLE", await gasOf(asSigner(payTx, admin).grantRole(apPauserRole, otherUser.address)));
  record("AccessPayment", "revokeRole", "PAUSER_ROLE", await gasOf(asSigner(payTx, admin).revokeRole(apPauserRole, otherUser.address)));
  await asSigner(payTx, admin).grantRole(apPauserRole, otherUser.address);
  record("AccessPayment", "renounceRole", "PAUSER_ROLE", await gasOf(asSigner(payTx, otherUser).renounceRole(apPauserRole, otherUser.address)));

  // --- CacheAuditRegistry ---
  const periodStart = 1_791_158_400n;
  const periodEnd = 1_791_244_800n;
  record(
    "CacheAuditRegistry",
    "publishAudit",
    "1st audit + new modelVersion",
    await gasOf(
      asSigner(audTx, oracle).publishAudit({
        imageId: 1n,
        modelVersion,
        inputDataHash: inputHash,
        reportHash: reportHash1,
        periodStart,
        periodEnd,
        predictedRequestsScaled: 20429n,
        shouldCache: true,
        reportURI: reportUri1,
      }),
    ),
  );
  record(
    "CacheAuditRegistry",
    "publishAudit",
    "2nd audit + existing modelVersion",
    await gasOf(
      asSigner(audTx, oracle).publishAudit({
        imageId: 2n,
        modelVersion,
        inputDataHash: inputHash,
        reportHash: reportHash2,
        periodStart,
        periodEnd,
        predictedRequestsScaled: 1500n,
        shouldCache: true,
        reportURI: reportUri2,
      }),
    ),
  );
  record("CacheAuditRegistry", "replaceOracle", "DEFAULT_ADMIN_ROLE", await gasOf(asSigner(audTx, admin).replaceOracle(newOracle.address)));
  record("CacheAuditRegistry", "pause", "PAUSER_ROLE", await gasOf(asSigner(audTx, pauser).pause()));
  record("CacheAuditRegistry", "unpause", "PAUSER_ROLE", await gasOf(asSigner(audTx, pauser).unpause()));
  const caPauserRole = await audTx.PAUSER_ROLE();
  record("CacheAuditRegistry", "grantRole", "PAUSER_ROLE", await gasOf(asSigner(audTx, admin).grantRole(caPauserRole, otherUser.address)));
  record("CacheAuditRegistry", "revokeRole", "PAUSER_ROLE", await gasOf(asSigner(audTx, admin).revokeRole(caPauserRole, otherUser.address)));
  await asSigner(audTx, admin).grantRole(caPauserRole, otherUser.address);
  record("CacheAuditRegistry", "renounceRole", "PAUSER_ROLE", await gasOf(asSigner(audTx, otherUser).renounceRole(caPauserRole, otherUser.address)));

  // 3. Controlled Main Lab 2 Scenario on a completely fresh set of contracts
  const freshReg = await ethers.deployContract("ImageRegistry", [admin.address, pauser.address], deployer);
  const freshPay = await ethers.deployContract("AccessPayment", [await freshReg.getAddress(), admin.address, pauser.address], deployer);
  const freshAud = await ethers.deployContract("CacheAuditRegistry", [admin.address, pauser.address, oracle.address], deployer);
  const freshDeadline = BigInt((await networkHelpers.time.latest()) + 3600);

  const mainScenarioSteps = [
    {
      step: 1,
      contract: "ImageRegistry",
      fn: "registerImage",
      gasUsed: await gasOf(asSigner(freshReg, owner).registerImage(cid1, hash1)),
    },
    {
      step: 2,
      contract: "AccessPayment",
      fn: "setSale",
      gasUsed: await gasOf(asSigner(freshPay, owner).setSale(1n, price1, true)),
    },
    {
      step: 3,
      contract: "AccessPayment",
      fn: "buyAccess",
      gasUsed: await gasOf(asSigner(freshPay, buyer1).buyAccess(1n, freshDeadline, { value: price1 })),
    },
    {
      step: 4,
      contract: "CacheAuditRegistry",
      fn: "publishAudit",
      gasUsed: await gasOf(
        asSigner(freshAud, oracle).publishAudit({
          imageId: 1n,
          modelVersion,
          inputDataHash: inputHash,
          reportHash: reportHash1,
          periodStart,
          periodEnd,
          predictedRequestsScaled: 20429n,
          shouldCache: true,
          reportURI: reportUri1,
        }),
      ),
    },
    {
      step: 5,
      contract: "AccessPayment",
      fn: "withdraw",
      gasUsed: await gasOf(asSigner(freshPay, owner).withdraw(price1)),
    },
    {
      step: 6,
      contract: "AccessPayment",
      fn: "revokeAccess",
      gasUsed: await gasOf(asSigner(freshPay, owner).revokeAccess(1n, buyer1.address)),
    },
  ];
  const mainScenarioTotalGas = mainScenarioSteps.reduce((acc, s) => acc + s.gasUsed, 0);

  const pkg = JSON.parse(readFileSync(path.resolve(process.cwd(), "package.json"), "utf-8"));
  const result = {
    label: process.env.GAS_LABEL ?? "baseline",
    environment: {
      solidity: "0.8.38",
      evmVersion: "cancun",
      optimizer: { enabled: true, runs: 200 },
      openzeppelin: pkg.dependencies["@openzeppelin/contracts"],
      hardhat: pkg.devDependencies.hardhat,
      ethers: pkg.devDependencies.ethers,
      node: process.version,
    },
    inputs: {
      cidBytes: cid1.length,
      reportUriBytes: reportUri1.length,
      modelVersion: "mock-v1.0",
    },
    deployments,
    totalDeploymentGas:
      deployments.ImageRegistry.gasUsed +
      deployments.AccessPayment.gasUsed +
      deployments.CacheAuditRegistry.gasUsed,
    functions,
    mainScenario: {
      steps: mainScenarioSteps,
      totalGasUsed: mainScenarioTotalGas,
    },
  };

  const outRel = process.env.GAS_OUT_PATH ?? "../docs/lab2/gas/baseline.json";
  const outPath = path.resolve(process.cwd(), outRel);
  mkdirSync(path.dirname(outPath), { recursive: true });
  writeFileSync(outPath, JSON.stringify(result, null, 2) + "\n", "utf-8");

  console.log(`=== Gas Benchmark (${result.label}) ===`);
  console.log(
    `Deployments: ImageRegistry=${deployments.ImageRegistry.gasUsed} (${regCodeBytes}B), ` +
      `AccessPayment=${deployments.AccessPayment.gasUsed} (${payCodeBytes}B), ` +
      `CacheAuditRegistry=${deployments.CacheAuditRegistry.gasUsed} (${audCodeBytes}B), ` +
      `Total=${result.totalDeploymentGas}`,
  );
  for (const row of functions) {
    console.log(`${row.contract}.${row.fn} [${row.scenario}]: ${row.gasUsed}`);
  }
  console.log(`Main scenario total gas: ${mainScenarioTotalGas}`);
  console.log(`Saved: ${outRel}`);
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
