import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { network } from "hardhat";

const LOCAL_CHAIN_ID = 31337;
const SEPOLIA_CHAIN_ID = 11155111;

// Publicly known Hardhat default account #0-#5 addresses (forbidden on Sepolia).
const HARDHAT_DEFAULT_ADDRESSES = new Set([
  "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266",
  "0x70997970c51812dc3a010c7d01b50e0d17dc79c8",
  "0x3c44cdddb6a900fa2b585dd299e03d12fa4293bc",
  "0x90f79bf6eb2c4f870365e785982e1f101e93b906",
  "0x15d34aaf54267db7d7c367839aaf71a00a2c6a65",
  "0x9965507d1a55bcc2695c58ba16fb37d819b0a4dc",
]);

function resolveSepoliaAddress(
  ethers: Awaited<ReturnType<typeof network.create>>["ethers"],
  addrEnv: string,
  keyEnv: string,
  fallback: string,
): string {
  const explicitAddr = process.env[addrEnv]?.trim();
  const keyVal = process.env[keyEnv]?.trim();
  let resolved = fallback;
  if (keyVal) {
    resolved = new ethers.Wallet(keyVal).address;
    if (explicitAddr && ethers.getAddress(explicitAddr) !== resolved) {
      throw new Error(`Address mismatch between ${addrEnv} and ${keyEnv}`);
    }
  } else if (explicitAddr) {
    resolved = ethers.getAddress(explicitAddr);
  }
  if (HARDHAT_DEFAULT_ADDRESSES.has(resolved.toLowerCase())) {
    throw new Error(`Refusing well-known Hardhat test address ${resolved} on Sepolia`);
  }
  return resolved;
}

async function main() {
  const connection = await network.create();
  const { ethers } = connection;
  const net = await ethers.provider.getNetwork();
  const chainId = Number(net.chainId);

  if (chainId !== LOCAL_CHAIN_ID && chainId !== SEPOLIA_CHAIN_ID) {
    throw new Error(
      `Unsupported chainId=${chainId}. Allowed: localhost (${LOCAL_CHAIN_ID}) or Sepolia (${SEPOLIA_CHAIN_ID}).`,
    );
  }

  const isSepolia = chainId === SEPOLIA_CHAIN_ID;
  const networkName = isSepolia ? "sepolia" : "localhost";
  const outputPath = isSepolia
    ? path.resolve(process.cwd(), "deployments", "sepolia.json")
    : path.resolve(process.env.LOCAL_DEPLOYMENT_OUTPUT?.trim() || path.join("..", "runtime", "local-deployment.json"));

  if (isSepolia && existsSync(outputPath) && process.env.CONFIRM_OVERWRITE !== "true") {
    throw new Error(
      `Existing Sepolia manifest found at ${outputPath}. Set CONFIRM_OVERWRITE=true to explicitly overwrite.`,
    );
  }

  const signers = await ethers.getSigners();
  if (signers.length === 0) {
    throw new Error("No deployer signer available. Check network configuration and environment variables.");
  }

  const deployer = signers[0];
  const deployerAddr = deployer.address;
  let adminAddr: string;
  let pauserAddr: string;
  let oracleAddr: string;
  let ownerAddr: string;
  let buyerAddr: string;

  if (isSepolia) {
    if (HARDHAT_DEFAULT_ADDRESSES.has(deployerAddr.toLowerCase())) {
      throw new Error("Refusing to deploy to Sepolia with a well-known Hardhat private key");
    }
    adminAddr = resolveSepoliaAddress(ethers, "SEPOLIA_ADMIN_ADDRESS", "SEPOLIA_PRIVATE_KEY", deployerAddr);
    pauserAddr = resolveSepoliaAddress(ethers, "SEPOLIA_PAUSER_ADDRESS", "PAUSER_PRIVATE_KEY", adminAddr);
    oracleAddr = resolveSepoliaAddress(ethers, "SEPOLIA_ORACLE_ADDRESS", "ORACLE_PRIVATE_KEY", "");
    ownerAddr = resolveSepoliaAddress(ethers, "SEPOLIA_OWNER_ADDRESS", "OWNER_PRIVATE_KEY", deployerAddr);
    buyerAddr = resolveSepoliaAddress(ethers, "SEPOLIA_BUYER_ADDRESS", "BUYER_PRIVATE_KEY", "");

    if (!oracleAddr || oracleAddr === ethers.ZeroAddress) {
      throw new Error("Sepolia deployment requires SEPOLIA_ORACLE_ADDRESS or ORACLE_PRIVATE_KEY");
    }
    if (!buyerAddr || buyerAddr === ethers.ZeroAddress) {
      throw new Error("Sepolia deployment requires SEPOLIA_BUYER_ADDRESS or BUYER_PRIVATE_KEY");
    }
    if (buyerAddr.toLowerCase() === ownerAddr.toLowerCase()) {
      throw new Error("Sepolia buyer address must differ from owner address to demonstrate access purchase");
    }
  } else {
    const [, admin, pauser, oracle, owner, buyer] = signers;
    adminAddr = admin.address;
    pauserAddr = pauser.address;
    oracleAddr = oracle.address;
    ownerAddr = owner.address;
    buyerAddr = buyer.address;
  }

  // 1. Deploy ImageRegistry(admin, pauser)
  const imageRegistryArgs = [adminAddr, pauserAddr];
  const imageRegistry = await ethers.deployContract("ImageRegistry", imageRegistryArgs, deployer);
  const irReceipt = await imageRegistry.deploymentTransaction()!.wait();
  if (!irReceipt || irReceipt.status !== 1) {
    throw new Error("ImageRegistry deployment transaction failed");
  }
  const imageRegistryAddress = await imageRegistry.getAddress();

  // 2. Deploy AccessPayment(imageRegistry, admin, pauser)
  const accessPaymentArgs = [imageRegistryAddress, adminAddr, pauserAddr];
  const accessPayment = await ethers.deployContract("AccessPayment", accessPaymentArgs, deployer);
  const apReceipt = await accessPayment.deploymentTransaction()!.wait();
  if (!apReceipt || apReceipt.status !== 1) {
    throw new Error("AccessPayment deployment transaction failed");
  }
  const accessPaymentAddress = await accessPayment.getAddress();

  // 3. Deploy CacheAuditRegistry(admin, pauser, oracle)
  const cacheAuditArgs = [adminAddr, pauserAddr, oracleAddr];
  const cacheAuditRegistry = await ethers.deployContract("CacheAuditRegistry", cacheAuditArgs, deployer);
  const caReceipt = await cacheAuditRegistry.deploymentTransaction()!.wait();
  if (!caReceipt || caReceipt.status !== 1) {
    throw new Error("CacheAuditRegistry deployment transaction failed");
  }
  const cacheAuditRegistryAddress = await cacheAuditRegistry.getAddress();

  // Post-deploy verification: bytecode, wiring, roles, and clean initial state
  for (const [name, address] of [
    ["ImageRegistry", imageRegistryAddress],
    ["AccessPayment", accessPaymentAddress],
    ["CacheAuditRegistry", cacheAuditRegistryAddress],
  ] as const) {
    const code = await ethers.provider.getCode(address);
    if (!code || code === "0x") {
      throw new Error(`No bytecode found for ${name} at ${address}`);
    }
  }

  const defaultAdminRole = await imageRegistry.DEFAULT_ADMIN_ROLE();
  const pauserRole = await imageRegistry.PAUSER_ROLE();
  const oracleRole = await cacheAuditRegistry.ORACLE_ROLE();

  if (
    !(await imageRegistry.hasRole(defaultAdminRole, adminAddr)) ||
    !(await imageRegistry.hasRole(pauserRole, pauserAddr)) ||
    (await imageRegistry.totalImages()) !== 0n ||
    (await imageRegistry.paused())
  ) {
    throw new Error("ImageRegistry post-deploy role/state verification failed");
  }

  if (
    (await accessPayment.imageRegistry()) !== imageRegistryAddress ||
    !(await accessPayment.hasRole(defaultAdminRole, adminAddr)) ||
    !(await accessPayment.hasRole(pauserRole, pauserAddr)) ||
    (await accessPayment.paused())
  ) {
    throw new Error("AccessPayment post-deploy wiring/role verification failed");
  }

  if (
    (await cacheAuditRegistry.activeOracle()) !== oracleAddr ||
    !(await cacheAuditRegistry.hasRole(oracleRole, oracleAddr)) ||
    !(await cacheAuditRegistry.hasRole(defaultAdminRole, adminAddr)) ||
    !(await cacheAuditRegistry.hasRole(pauserRole, pauserAddr)) ||
    (await cacheAuditRegistry.totalAudits()) !== 0n ||
    (await cacheAuditRegistry.paused())
  ) {
    throw new Error("CacheAuditRegistry post-deploy oracle/role verification failed");
  }

  const pkg = JSON.parse(readFileSync(path.resolve(process.cwd(), "package.json"), "utf-8"));

  // Manifest contains strictly public metadata — never private keys, secret RPC URLs, or API keys.
  const manifest: Record<string, unknown> = {
    network: networkName,
    chainId,
    deployedAt: new Date().toISOString(),
    ...(isSepolia
      ? {
          rpcUrlEnv: "SEPOLIA_RPC_URL",
          explorerBaseUrl: "https://sepolia.etherscan.io",
        }
      : {
          rpcUrl: process.env.ETHEREUM_RPC_URL ?? "http://127.0.0.1:8545",
        }),
    compiler: {
      buildProfile: "default",
      solidity: "0.8.38",
      evmVersion: "cancun",
      optimizer: { enabled: true, runs: 200 },
      openzeppelin: pkg.dependencies["@openzeppelin/contracts"],
    },
    contracts: {
      ImageRegistry: {
        address: imageRegistryAddress,
        contractFqn: "contracts/ImageRegistry.sol:ImageRegistry",
        artifact: "contracts/artifacts/contracts/ImageRegistry.sol/ImageRegistry.json",
        constructorArgs: imageRegistryArgs,
        txHash: irReceipt.hash,
        blockNumber: irReceipt.blockNumber,
        gasUsed: Number(irReceipt.gasUsed),
      },
      AccessPayment: {
        address: accessPaymentAddress,
        contractFqn: "contracts/AccessPayment.sol:AccessPayment",
        artifact: "contracts/artifacts/contracts/AccessPayment.sol/AccessPayment.json",
        constructorArgs: accessPaymentArgs,
        txHash: apReceipt.hash,
        blockNumber: apReceipt.blockNumber,
        gasUsed: Number(apReceipt.gasUsed),
      },
      CacheAuditRegistry: {
        address: cacheAuditRegistryAddress,
        contractFqn: "contracts/CacheAuditRegistry.sol:CacheAuditRegistry",
        artifact: "contracts/artifacts/contracts/CacheAuditRegistry.sol/CacheAuditRegistry.json",
        constructorArgs: cacheAuditArgs,
        txHash: caReceipt.hash,
        blockNumber: caReceipt.blockNumber,
        gasUsed: Number(caReceipt.gasUsed),
      },
    },
    accounts: {
      deployer: deployerAddr,
      admin: adminAddr,
      pauser: pauserAddr,
      oracle: oracleAddr,
      owner: ownerAddr,
      buyer: buyerAddr,
    },
  };

  mkdirSync(path.dirname(outputPath), { recursive: true });
  writeFileSync(outputPath, JSON.stringify(manifest, null, 2) + "\n", "utf-8");

  console.log(`Deployed to network=${networkName} chainId=${chainId}`);
  console.log(`ImageRegistry:      ${imageRegistryAddress} (tx=${irReceipt.hash}, gas=${irReceipt.gasUsed})`);
  console.log(`AccessPayment:      ${accessPaymentAddress} (tx=${apReceipt.hash}, gas=${apReceipt.gasUsed})`);
  console.log(`CacheAuditRegistry: ${cacheAuditRegistryAddress} (tx=${caReceipt.hash}, gas=${caReceipt.gasUsed})`);
  console.log(`Saved deployment manifest: ${outputPath}`);
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
