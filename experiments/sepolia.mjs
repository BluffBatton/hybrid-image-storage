import { appendFileSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { parseEnv } from 'node:util';

const base = resolve('..', 'hybrid-image-storage');
const { Interface, Wallet, ZeroHash, formatEther, getAddress, keccak256, toQuantity, version } =
  createRequire(resolve(base, 'contracts/package.json'))('ethers');
const env = parseEnv(readFileSync(resolve(base, '.env'), 'utf8'));
const manifest = JSON.parse(readFileSync('contracts/deployments/sepolia.json', 'utf8'));
const rpcUrl = env.SEPOLIA_RPC_URL;
const label = 'configured project Sepolia profile';
const chain = 11155111n;
const maxFee = 2000000000n;
const tip = 100000000n;
const purchase = 500000000000000n;
const budget = 20000000000000000n;
const caps = { registerImage: 750000n, setSale: 200000n, grantAccess: 375000n, buyAccess: 350000n };
const projectedGas = 6434595n;
const totalGas = Object.values(caps).reduce((a,b) => a+b, 0n)*5n;
const gapMs = 120000;
const pollMs = 1000;
const timeoutMs = 180000;
const out = 'runtime/lab4/e02-sepolia-final';
const journal = out + '/events.jsonl';
const args = process.argv.slice(2);
const submit = args[0] === '--submit-sepolia-11155111';
const checkFile = args[0] === '--check' ? args[1] : null;
const now = () => new Date().toISOString();
let requestId = 0;
let submissions = 0;
let fees = 0n;
let valuePaid = 0n;
let nextWindow = 1;
let nextOperation = '';
let previousBlock = 0n;
let digest = '';
let started = false;

const identifiers = [manifest.accounts.owner, manifest.accounts.buyer, manifest.accounts.oracle].map(getAddress);
const [ownerAddress, buyerAddress, recipient] = identifiers;
const signerFor = (address, names) => {
  for (const name of names) {
    if (!env[name]) continue;
    try {
      const signer = new Wallet(env[name]);
      if (signer.address === address) return signer;
    } catch { }
  }
  throw new Error('Configured local signer does not match the test wallet');
};
const owner = signerFor(ownerAddress, ['OWNER_PRIVATE_KEY', 'SEPOLIA_PRIVATE_KEY']);
const buyer = signerFor(buyerAddress, ['BUYER_PRIVATE_KEY']);

function expect(value, problem) {
  if (!value) throw new Error(problem);
}

async function rpc(method, params = []) {
  let response;
  try {
    response = await fetch(rpcUrl, {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', id: ++requestId, method, params }),
      signal: AbortSignal.timeout(10000), redirect: 'error',
    });
  } catch {
    throw new Error(method + ' transport failure');
  }
  if (!response.ok) throw new Error(method + ' HTTP ' + response.status);
  const payload = await response.json().catch(() => null);
  expect(payload && Object.hasOwn(payload, 'result') && !payload.error,
    method + ' invalid response or RPC error ' + (Number.isInteger(payload?.error?.code) ? payload.error.code : '?'));
  return payload.result;
}
const abi = new Interface([
  'function registerImage(string cid, bytes32 originalHash) returns (uint256)',
  'function setSale(uint256 imageId, uint128 priceWei, bool enabled)',
  'function grantAccess(uint256 imageId, address user)',
  'function buyAccess(uint256 imageId, uint64 deadline) payable',
  'function totalImages() view returns (uint256)',
  'function ownerOf(uint256 imageId) view returns (address)',
  'function paused() view returns (bool)',
  'function hasAccess(uint256 imageId,address user) view returns (bool)',
  'function hasRole(bytes32 role,address account) view returns (bool)',
  'function imageRegistry() view returns (address)',
  'function activeOracle() view returns (address)',
  'event ImageRegistered(uint256 indexed imageId,address indexed owner,bytes32 indexed originalHash,string cid)',
]);
const registry = getAddress(manifest.contracts.ImageRegistry.address);
const payment = getAddress(manifest.contracts.AccessPayment.address);
const audit = getAddress(manifest.contracts.CacheAuditRegistry.address);

async function call(to, name, values = []) {
  const result = await rpc('eth_call', [{ to, data: abi.encodeFunctionData(name, values) }, 'latest']);
  return abi.decodeFunctionResult(name, result)[0];
}
function fixture(window) {
  const hash = createHash('sha256').update('hybrid-image-storage-LAB4-02-Sepolia-client-latency-v1-' + window).digest();
  const bytes = Buffer.concat([Buffer.from([1, 0x55, 0x12, 0x20]), hash]);
  const alphabet = 'abcdefghijklmnopqrstuvwxyz234567';
  let cid = 'b', held = 0, bits = 0;
  for (const byte of bytes) {
    held = (held << 8) | byte;
    bits += 8;
    while (bits >= 5) { bits -= 5; cid += alphabet[(held >>> bits) & 31]; }
  }
  if (bits) cid += alphabet[(held << (5-bits)) & 31];
  return [cid, '0x'+hash.toString('hex')];
}
function row(kind, data) {
  appendFileSync(journal, JSON.stringify({ kind, utc: now(), ...data }) + '\n');
}
async function header() {
  expect(BigInt(await rpc('eth_chainId')) === chain, 'Expected Sepolia chain ID 11155111');
  const head = await rpc('eth_getBlockByNumber', ['latest', false]);
  expect(head?.number && head?.hash && head?.baseFeePerGas, 'Invalid Sepolia head');
  expect(BigInt(head.baseFeePerGas) + tip <= maxFee, 'Current Sepolia base fee plus tip exceeds 2 gwei');
  return head;
}
function txArgs(signer, to, op, values, value) {
  return { from: signer.address, to, data: abi.encodeFunctionData(op, values), value: toQuantity(value) };
}

async function preflight() {
  expect(manifest.chainId === Number(chain) && /^https:\/\//.test(rpcUrl || '') &&
    new Set(identifiers).size === 3 && new Set([registry,payment,audit]).size === 3, 'Unexpected test configuration');
  expect(totalGas === 8375000n && totalGas*maxFee+5n*purchase <= budget, 'Series budget mismatch');
  const head = await header();
  const contracts = {};
  for (const [name, {address}] of Object.entries(manifest.contracts)) {
    const code = await rpc('eth_getCode', [address,'latest']);
    expect(/^0x[0-9a-f]{2,}$/i.test(code), 'Missing Sepolia bytecode for ' + name);
    const admin = await call(address, 'hasRole', [ZeroHash, manifest.accounts.admin]);
    const paused = await call(address, 'paused');
    expect(admin && !paused, 'Deployed contract role or pause check failed for ' + name);
    contracts[name] = { address, bytes: (code.length-2)/2, code_hash: keccak256(code), admin, paused };
  }
  expect(await call(payment, 'imageRegistry') === registry &&
    await call(audit, 'activeOracle') === recipient, 'Sepolia deployment links or active oracle mismatch');
  const balances = Object.fromEntries(await Promise.all(
    [['owner',ownerAddress],['buyer',buyerAddress],['recipient',recipient]].map(async ([name,address]) =>
      [name, formatEther(await rpc('eth_getBalance',[address,'latest']))])));
  const ownerWei = BigInt(await rpc('eth_getBalance',[ownerAddress,'latest']));
  const buyerWei = BigInt(await rpc('eth_getBalance',[buyerAddress,'latest']));
  expect(ownerWei >= (caps.registerImage+caps.setSale+caps.grantAccess)*maxFee*5n &&
    buyerWei >= (caps.buyAccess*maxFee+purchase)*5n, 'Insufficient Sepolia test funds; no top-up authorized by this runner');
  const count = await call(registry, 'totalImages');
  const estimates = [];
  for (let window=1; window<=5; window++) {
    const estimate = BigInt(await rpc('eth_estimateGas',[txArgs(owner,registry,'registerImage',fixture(window),0n)]));
    expect(estimate <= caps.registerImage, 'Registration estimate is above the approved cap');
    estimates.push(Number(estimate));
  }
  return {
    utc: now(), endpoint: label, chain_id: Number(chain), head: Number(BigInt(head.number)), head_hash: head.hash,
    base_fee_wei: String(BigInt(head.baseFeePerGas)), priority_cap_wei: String(tip),
    ethers: version, node: process.version, contracts, account_addresses: { owner: ownerAddress, buyer: buyerAddress, recipient },
    test_eth_balances: balances, images_before: Number(count), register_gas_estimates: estimates,
    caps_gas: Object.fromEntries(Object.entries(caps).map(([k,v])=>[k, Number(v)])),
    total_gas_cap: Number(totalGas), max_fee_wei: String(maxFee), budget_test_eth: formatEther(budget),
    conservative_max_test_eth: formatEther(totalGas*maxFee+5n*purchase),
    historical_gas_reference: Number(projectedGas),
    estimate_test_eth_fees_and_payments: formatEther(projectedGas*(BigInt(head.baseFeePerGas)+tip)+5n*purchase),
    wait_between_windows_ms: gapMs, polling_ms: pollMs, receipt_timeout_ms: timeoutMs,
    topups: 0, receive_first_receipt_only: true, source_sha256: digest,
    source_git_base: 'a6115e059606c0396121a198369a7894895e3025',
  };
}

async function send(window, signer, to, op, values, value = 0n) {
  nextOperation = op;
  const estimateArgs = txArgs(signer, to, op, values, value);
  await header();
  expect(submissions < 20 && fees+valuePaid+caps[op]*maxFee+value <= budget, 'Remaining budget or count exceeded');
  const estimatedGas = BigInt(await rpc('eth_estimateGas', [estimateArgs]));
  expect(estimatedGas <= caps[op], op + ' estimate exceeds its approved gas cap');
  const nonce = await rpc('eth_getTransactionCount', [signer.address, 'pending']);
  expect(nonce === await rpc('eth_getTransactionCount', [signer.address, 'latest']), 'Concurrent pending test wallet transaction');
  const balance = BigInt(await rpc('eth_getBalance', [signer.address, 'latest']));
  expect(balance >= caps[op]*maxFee + value, 'Test wallet balance now insufficient');
  const raw = await signer.signTransaction({
    chainId: chain, type: 2, nonce: Number(BigInt(nonce)), to, data: estimateArgs.data, value,
    gasLimit: caps[op], maxFeePerGas: maxFee, maxPriorityFeePerGas: tip,
  });
  const expectedHash = keccak256(raw);
  const fields = { window, operation: op, measured: op !== 'setSale', tx_hash: expectedHash,
    estimated_gas: Number(estimatedGas), gas_limit: Number(caps[op]), value_wei: String(value) };
  row('intent', fields);
  const startedAt = performance.now(), submitUtc = now();
  submissions++;
  const acknowledged = await rpc('eth_sendRawTransaction', [raw]);
  const ackMs = performance.now()-startedAt, ackUtc = now();
  expect(acknowledged === expectedHash, 'RPC returned an unexpected transaction hash');
  row('ack', { ...fields, submit_utc: submitUtc, ack_utc: ackUtc, ack_ms: ackMs });
  while (performance.now()-startedAt < timeoutMs) {
    const receipt = await rpc('eth_getTransactionReceipt', [expectedHash]);
    if (receipt === null) { await sleep(pollMs); continue; }
    const received = now(), elapsed = performance.now()-startedAt;
    expect(receipt.transactionHash === expectedHash && receipt.blockHash && receipt.blockNumber &&
      getAddress(receipt.from) === signer.address && getAddress(receipt.to) === to &&
      receipt.effectiveGasPrice && receipt.gasUsed && receipt.status, 'Receipt is incomplete or inconsistent');
    const gas = BigInt(receipt.gasUsed), price = BigInt(receipt.effectiveGasPrice), fee = gas*price;
    fees += fee;
    const ok = receipt.status === '0x1';
    if (ok) valuePaid += value;
    previousBlock = BigInt(receipt.blockNumber);
    row('receipt', { ...fields, submit_utc: submitUtc, ack_utc: ackUtc, receipt_utc: received,
      elapsed_ms: elapsed, ack_ms: ackMs, block_number: Number(previousBlock), block_hash: receipt.blockHash,
      gas_used: Number(gas), effective_gas_price_wei: String(price), fee_wei: String(fee), receipt_status: receipt.status });
    expect(gas <= caps[op] && price <= maxFee && fees+valuePaid <= budget, 'Receipt is outside an approved cap');
    expect(ok, op+' reverted');
    return receipt;
  }
  throw new Error(op + ' receipt timeout; reconcile the known hash before any later action');
}

try {
  expect(submit !== Boolean(checkFile), 'Use --check with a new output file or explicitly select Sepolia submission');
  digest = createHash('sha256').update(readFileSync(new URL(import.meta.url))).digest('hex');
  if (submit) {
    mkdirSync(out);
    started = true;
  }
  const verified = await preflight();
  writeFileSync(submit ? out+'/manifest.json' : checkFile, JSON.stringify(verified,null,2)+'\n', {flag:'wx'});
  console.log(JSON.stringify({ preflight: 'ok', chain_id: verified.chain_id, head: verified.head,
    base_fee_wei: verified.base_fee_wei, test_eth_balances: verified.test_eth_balances,
    expected_test_eth: verified.estimate_test_eth_fees_and_payments, maximum_test_eth: verified.conservative_max_test_eth }));
  if (submit) {
    for (let window=1; window<=5; window++) {
      nextWindow = window;
      nextOperation = 'window preflight';
      if (window>1) {
        const nextAt=performance.now()+gapMs;
        while (performance.now()<nextAt) await sleep(Math.min(30000,Math.max(0,nextAt-performance.now())));
      }
      const head = await header();
      expect(BigInt(head.number)>previousBlock,'Sepolia head did not advance between windows');
      row('window_start', { window, head: Number(BigInt(head.number)), head_hash: head.hash });
      const fix = fixture(window);
      const receipt = await send(window,owner,registry,'registerImage',fix);
      const registered = receipt.logs.filter(l=>getAddress(l.address)===registry && l.topics[0]===abi.getEvent('ImageRegistered').topicHash);
      expect(registered.length===1,'Expected one ImageRegistered event');
      const [imageId, actualOwner, originalHash, actualCid] = abi.parseLog(registered[0]).args;
      expect(actualOwner===ownerAddress && originalHash===fix[1] && actualCid===fix[0] &&
        await call(registry,'ownerOf',[imageId])===ownerAddress,'Unexpected registered fixture');
      expect(!await call(payment,'hasAccess',[imageId,buyerAddress]) &&
        !await call(payment,'hasAccess',[imageId,recipient]),'Fixture already has access');
      await send(window,owner,payment,'setSale',[imageId,purchase,true]);
      await send(window,owner,payment,'grantAccess',[imageId,recipient]);
      const deadline = BigInt(Math.floor(Date.now()/1000)+3600);
      await send(window,buyer,payment,'buyAccess',[imageId,deadline],purchase);
      expect(await call(payment,'hasAccess',[imageId,buyerAddress]) &&
        await call(payment,'hasAccess',[imageId,recipient]),'Confirmed access state mismatch');
      row('window_end',{window, image_id:String(imageId)});
      console.log('Sepolia window '+window+'/5 verified');
    }
    writeFileSync(out+'/outcome.json',JSON.stringify({status:'complete',submissions,fee_wei:String(fees),
      payment_wei:String(valuePaid),topup_wei:'0'},null,2)+'\n',{flag:'wx'});
  }
} catch (error) {
  const safe = error?.message?.startsWith('EEXIST:') ? 'Existing run evidence; refusing replacement' :
    (error instanceof Error && !/https?:|0x[0-9a-f]{64,}|ENOTFOUND/i.test(error.message) ? error.message : 'See local preflight or receipt state');
  const failure = {status:'stopped',window:nextWindow,operation:nextOperation,attempts:submissions,
    fee_wei_confirmed:String(fees),payment_wei_confirmed:String(valuePaid),blocker:safe,utc:now()};
  if (started) {
    row('failure',failure);
    writeFileSync(out+'/outcome.json',JSON.stringify(failure,null,2)+'\n',{flag:'wx'});
  } else if(checkFile) {
    writeFileSync(checkFile,JSON.stringify(failure,null,2)+'\n',{flag:'wx'});
  }
  console.error(JSON.stringify(failure));
  process.exitCode = 1;
}
