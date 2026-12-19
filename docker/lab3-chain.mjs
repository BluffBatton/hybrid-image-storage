import { spawn, spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { existsSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { Wallet } from 'ethers';
import { EDR_NETWORK_DEFAULT_PRIVATE_KEYS } from './node_modules/hardhat/dist/src/internal/builtin-plugins/network-manager/edr/edr-constants.js';

const state = '/deployment';
const sessionPath = state + '/chain-instance';
const manifestPath = state + '/local-deployment.json';
const hardhat = './node_modules/hardhat/dist/src/cli.js';

function writeAtomic(path, text, mode = 0o644) {
  const pending = path + '.' + randomUUID();
  writeFileSync(pending, text, { mode, flag: 'wx' });
  renameSync(pending, path);
}

async function rpc(url, method, params = []) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }),
    signal: AbortSignal.timeout(4000),
  });
  const result = await response.json();
  if (!response.ok || result.error || !('result' in result)) throw new Error('Hardhat RPC request failed: ' + method);
  return result.result;
}

function runNode() {
  writeAtomic(sessionPath, randomUUID());
  const child = spawn(process.execPath, [hardhat, 'node', '--hostname', '0.0.0.0'], { stdio: ['ignore', 'pipe', 'pipe'] });
  for (const [input, output] of [[child.stdout, process.stdout], [child.stderr, process.stderr]]) {
    createInterface({ input }).on('line', (line) => {
      if (!/private key|mnemonic/i.test(line)) {
        output.write(line.replace(/(?:0x)?[a-f0-9]{64}/gi, '[redacted]') + '\n');
      }
    });
  }
  for (const signal of ['SIGTERM', 'SIGINT']) process.once(signal, () => child.kill(signal));
  child.on('error', () => { process.exitCode = 1; });
  child.on('exit', (code, signal) => { process.exitCode = code ?? (signal ? 0 : 1); });
}

async function deploy(reinitialize) {
  const url = 'http://hardhat:8545';
  if (await rpc(url, 'eth_chainId') !== '0x7a69') throw new Error('Expected local Hardhat chain 31337');
  const session = readFileSync(sessionPath, 'utf8');
  const previous = existsSync(manifestPath) ? JSON.parse(readFileSync(manifestPath, 'utf8')) : null;
  if (previous?.chainInstance === session) {
    console.log('Existing manifest belongs to this Hardhat process.');
    return;
  }
  if (previous && !reinitialize) throw new Error('Stale local deployment. Stop API/frontend and explicitly run deploy reinitialize.');
  if (reinitialize && !previous) throw new Error('No previous deployment to reinitialize.');
  if (!previous && await rpc(url, 'eth_blockNumber') !== '0x0') {
    throw new Error('Missing deployment manifest on a non-empty chain. Inspect the deployment volume before proceeding.');
  }
  const staging = state + '/deployment-' + randomUUID() + '.json';
  const result = spawnSync(process.execPath, [hardhat, 'run', '--no-compile', 'scripts/deploy.ts', '--network', 'localhost', '--build-profile', 'default'], {
    env: { ...process.env, ETHEREUM_RPC_URL: url, LOCAL_DEPLOYMENT_OUTPUT: staging },
    stdio: 'inherit',
  });
  if (result.status !== 0) throw new Error('Existing local deployment script failed');
  const manifest = JSON.parse(readFileSync(staging, 'utf8'));
  const key = EDR_NETWORK_DEFAULT_PRIVATE_KEYS[3];
  if (new Wallet(key).address !== manifest.accounts.oracle) throw new Error('Oracle signer does not match deployment');
  for (const contract of Object.values(manifest.contracts)) {
    const receipt = await rpc(url, 'eth_getTransactionReceipt', [contract.txHash]);
    if (receipt?.status !== '0x1' || receipt.contractAddress?.toLowerCase() !== contract.address.toLowerCase()) {
      throw new Error('Deployment receipt is inconsistent');
    }
    contract.blockHash = receipt.blockHash;
  }
  if (session !== readFileSync(sessionPath, 'utf8')) throw new Error('Hardhat restarted during deployment');
  manifest.chainInstance = session;
  writeAtomic('/oracle-key/signer', key, 0o600);
  if (previous) writeAtomic(state + '/archived-' + previous.chainInstance + '.json', JSON.stringify(previous, null, 2) + '\n');
  writeAtomic(staging, JSON.stringify(manifest, null, 2) + '\n');
  renameSync(staging, manifestPath);
  console.log('Public local deployment and receipts verified.');
}

try {
  switch (process.argv[2]) {
    case 'node': runNode(); break;
    case 'health':
      if (await rpc('http://127.0.0.1:8545', 'eth_chainId') !== '0x7a69') process.exitCode = 1;
      break;
    case 'deploy': await deploy(process.argv[3] === 'reinitialize'); break;
    default: throw new Error('Expected node, health or deploy');
  }
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
