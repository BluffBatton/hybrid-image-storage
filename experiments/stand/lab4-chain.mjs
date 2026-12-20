import { spawn, spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { existsSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { HDNodeWallet, Mnemonic } from 'ethers';

const state = '/deployment';
const session = state + '/chain-instance';
const manifestPath = state + '/local-deployment.json';
const hardhat = './node_modules/hardhat/dist/src/cli.js';
const url = 'http://hardhat:8545';

function atomic(path, content, mode = 0o644) {
  const pending = path + '.' + randomUUID();
  writeFileSync(pending, content, { mode, flag: 'wx' });
  renameSync(pending, path);
}

async function rpc(method, params = []) {
  const response = await fetch(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }),
    signal: AbortSignal.timeout(6000),
  });
  const reply = await response.json();
  if (!response.ok || reply.error || !('result' in reply)) throw new Error('RPC failed: ' + method);
  return reply.result;
}

function node() {
  atomic(session, randomUUID());
  const child = spawn(process.execPath, [hardhat, '--config', 'lab4.config.ts', 'node', '--network', 'lab4', '--hostname', '0.0.0.0'],
    { stdio: ['ignore', 'pipe', 'pipe'] });
  for (const [input, output] of [[child.stdout, process.stdout], [child.stderr, process.stderr]]) {
    createInterface({ input }).on('line', (line) => {
      if (!/private key|mnemonic|seed phrase/i.test(line)) {
        output.write(line.replace(/(?:0x)?[a-f0-9]{64}/gi, '[redacted]') + '\n');
      }
    });
  }
  for (const signal of ['SIGTERM', 'SIGINT']) process.once(signal, () => child.kill(signal));
  child.on('exit', (code, signal) => { process.exitCode = code ?? (signal ? 0 : 1); });
}

async function deploy(reinitialize) {
  if (await rpc('eth_chainId') !== '0x7a69') throw new Error('Expected the Lab 4 local chain');
  const current = readFileSync(session, 'ascii');
  const previous = existsSync(manifestPath) ? JSON.parse(readFileSync(manifestPath, 'utf8')) : null;
  if (previous?.chainInstance === current) return;
  if (previous && !reinitialize) throw new Error('Experimental chain restarted; use explicit reinitialize.');
  if (reinitialize) {
    if (previous?.experimentProject !== 'hybrid-lab4-experiments' ||
        !/^[0-9a-f-]{36}$/.test(previous.chainInstance) || await rpc('eth_blockNumber') !== '0x0') {
      throw new Error('Reinitialization requires the retained Lab 4 manifest and a fresh chain.');
    }
    const archive = state + '/archived-' + previous.chainInstance + '.json';
    const original = readFileSync(manifestPath, 'utf8');
    if (!existsSync(archive)) writeFileSync(archive, original, { flag: 'wx' });
    else if (readFileSync(archive, 'utf8') !== original) throw new Error('Existing archive differs');
  }
  const entropy = process.env.LAB4_ENTROPY;
  if (!entropy || !/^[0-9a-f]{32}$/.test(entropy)) throw new Error('Dedicated Lab 4 wallet entropy is required');
  const wallet = HDNodeWallet.fromMnemonic(Mnemonic.fromEntropy('0x' + entropy), "m/44'/60'/0'/0/3");
  const accounts = await rpc('eth_accounts');
  if (accounts[3]?.toLowerCase() !== wallet.address.toLowerCase()) throw new Error('Unexpected wallet set');
  const staging = state + '/deployment-' + randomUUID() + '.json';
  const deploy = spawnSync(process.execPath, [hardhat, 'run', '--no-compile', 'scripts/deploy.ts', '--network', 'localhost', '--build-profile', 'default'], {
    env: { ...process.env, ETHEREUM_RPC_URL: url, LOCAL_DEPLOYMENT_OUTPUT: staging },
    stdio: 'inherit',
  });
  if (deploy.status !== 0) throw new Error('The original deployment script failed');
  const manifest = JSON.parse(readFileSync(staging, 'utf8'));
  if (wallet.address !== manifest.accounts.oracle) throw new Error('Oracle does not match');
  for (const contract of Object.values(manifest.contracts)) {
    const receipt = await rpc('eth_getTransactionReceipt', [contract.txHash]);
    if (receipt?.status !== '0x1' || receipt.contractAddress?.toLowerCase() !== contract.address.toLowerCase()) {
      throw new Error('Deployment receipt does not match');
    }
    contract.blockHash = receipt.blockHash;
  }
  if (current !== readFileSync(session, 'ascii')) throw new Error('Experimental chain restarted during deploy');
  manifest.chainInstance = current;
  manifest.experimentProject = 'hybrid-lab4-experiments';
  atomic('/oracle-key/signer', wallet.privateKey, 0o600);
  atomic(staging, JSON.stringify(manifest) + '\n');
  renameSync(staging, manifestPath);
  console.log('Lab 4 local deployment receipts and distinct oracle verified.');
}

try {
  if (process.argv[2] === 'node') node();
  else if (process.argv[2] === 'deploy') await deploy(process.argv[3] === 'reinitialize');
  else throw new Error('Expected node or deploy');
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
