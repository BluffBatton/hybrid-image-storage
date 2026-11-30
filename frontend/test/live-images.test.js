import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { access, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { getAddress } from 'ethers';

const WEB = 'http://127.0.0.1:5180';
const API = 'http://127.0.0.1:8110';
const RPC = 'http://127.0.0.1:8555';
const DEPLOYMENT = 'localhost-frontend-lab3-10b';
const programFiles = process.env['ProgramFiles(x86)'];
const browserPath = process.env.LAB3_BROWSER_EXECUTABLE ??
  (programFiles ? join(programFiles, 'Microsoft', 'Edge', 'Application', 'msedge.exe') : 'msedge');
const evidenceRoot = fileURLToPath(new URL('../../runtime/frontend/lab3-10b/evidence/', import.meta.url));
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAGAAAABACAIAAABqVuVZAAACHklEQVR4nO2ZO07EMBBAs6M9AZLL7ZBSuAgthQ+AoKekRXSIu3AHejgBBXVKarYKl0AgEPuJ7bE9tpPJvGKlVZKx5mU8jpPV6dlFI9gBxzFBBPmRCvIggjyIIA/rhjX9Y7f7t7vrQyOsuC7z/b6aaE2wNDuN7yh/QT0if7wjhoJo4SaoR5cG8kxugsgRQR5E0DIEqavrTJGBjR3184t/CESeyUFQVoDT5FLoIsIXGjBrPQrhKGgvNuPNqrI35s/nJ6rdPPPXHV24ESZTTDnXdcJVf5aCFCJ/KkfEgvTtQ5MZfOYkjoDcjs7vqCRkgvSOl3yOQosivYhoBOkjIzkcxWWb6Gg2TVol5JlyLYEgbSkWHs0oVZB2WqBylN5KoiMkCdKI/NMdUT3RxMWJF6TRmac4on0TFhFtdXJzHzGSOb8MveT17SVioHYT8JEPw/tHz2cVa6ntRMSEMuXThF+Vw05EZChjJ/TafHZC40MxO1QRCgPlczO+OLnLJ2gUqHLnjT1aGTv4saa1irUF7SBHhFqNw8ykGUHFTMx+5PLlgxkX6t5n8xe/lh3v6K6thik1C4bttpkAo7sQmHuPyE39VWyYRvnYJtq4oKVNLoejEUGLtTPq6FCQtJ4DoJadYZLlc1xE/4LEzqijCqvYMOHaOXb0K0haj41vQTK5bLSbDsSOm3Xc15jlUH+rMXFEkAcR5EEEeRBBHkSQBxHUuPkCcayF1qdpDCEAAAAASUVORK5CYII=', 'base64');
const txPattern = /0x[0-9a-f]{64}/i;

async function rpc(method, params = []) {
  const response = await fetch(RPC, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ jsonrpc: '2.0', method, params, id: 1 }),
  });
  const data = await response.json();
  assert.equal(data.error, undefined, 'Hardhat RPC returned an error');
  return data.result;
}

async function assertDenied(address, id) {
  const nonce = await fetch(`${API}/api/auth/nonce?address=${address}`).then((response) => response.json());
  const signature = await rpc('personal_sign', ['0x' + Buffer.from(nonce.message).toString('hex'), address]);
  const auth = await fetch(API + '/api/auth/verify', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ address, nonce: nonce.nonce, signature }),
  });
  assert.equal(auth.status, 200);
  const session = await auth.json();
  const response = await fetch(`${API}/api/images/${id}/content`, { headers: { Authorization: 'Bearer ' + session.access_token } });
  assert.equal(response.status, 403);
  assert.equal(response.headers.get('X-Original-SHA256'), null);
}

async function until(probe, label, timeout = 12_000) {
  const deadline = Date.now() + timeout;
  do {
    const result = await probe();
    if (result) return result;
    await delay(75);
  } while (Date.now() < deadline);
  throw new Error('Timed out waiting for ' + label);
}

async function connectBrowser(url) {
  const socket = new WebSocket(url);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true });
    socket.addEventListener('error', reject, { once: true });
  });
  let next = 0;
  const calls = new Map();
  const requests = [];
  const errors = [];
  socket.addEventListener('message', ({ data }) => {
    const message = JSON.parse(data);
    if (message.method === 'Network.requestWillBeSent') {
      requests.push({ method: message.params.request.method, url: message.params.request.url });
    }
    if (message.method === 'Runtime.exceptionThrown') errors.push(message.params.exceptionDetails.text);
    const pending = calls.get(message.id);
    if (pending) {
      if (message.error) pending.reject(new Error(message.error.message));
      else pending.resolve(message.result ?? {});
    }
  });
  async function command(method, params = {}) {
    const id = ++next;
    const pending = Promise.withResolvers();
    const timeout = setTimeout(() => pending.reject(new Error('DevTools timeout: ' + method)), 12_000);
    calls.set(id, pending);
    try {
      socket.send(JSON.stringify({ id, method, params }));
      return await pending.promise;
    } finally {
      clearTimeout(timeout);
      calls.delete(id);
    }
  }

  async function evaluate(expression) {
    const result = await command('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.exception?.description?.split('\n')[0] ?? result.exceptionDetails.text);
    }
    return result.result.value;
  }

  const visible = `(node) => Boolean(node?.getClientRects().length && !node.disabled)`;
  return {
    command, evaluate, requests, errors,
    close() { socket.close(); },
    async text(value) { await until(() => evaluate(`document.body?.innerText.includes(${JSON.stringify(value)})`), value); },
    async click(selector, label) {
      const find = `Array.from(document.querySelectorAll(${JSON.stringify(selector)})).find(
        (node) => (${visible})(node) && (!${JSON.stringify(label ?? '')} || node.textContent.trim() === ${JSON.stringify(label ?? '')})
      )`;
      await until(() => evaluate(`Boolean(${find})`), label ?? selector);
      await evaluate(`(${find}).click()`);
    },
    async file(selector, filename) {
      const { root } = await command('DOM.getDocument');
      const { nodeId } = await command('DOM.querySelector', { nodeId: root.nodeId, selector });
      assert.ok(nodeId, selector + ' was not found');
      await command('DOM.setFileInputFiles', { nodeId, files: [filename] });
    },
    async fill(selector, value) {
      await until(() => evaluate('Boolean(document.querySelector(' + JSON.stringify(selector) + '))'), selector);
      await evaluate(`(() => {
        const field = document.querySelector(${JSON.stringify(selector)});
        if (!field) throw new Error('Input not found');
        field.value = ${JSON.stringify(value)};
        field.dispatchEvent(new Event('input', { bubbles: true }));
      })()`);
    },
  };
}

function browserAdapter() {
  let index = 4;
  let sequence = 0;
  let rejectNext = false;
  let failConfirm = false;
  let sent = 0;
  const listeners = new Map();
  const fetchLive = window.fetch.bind(window);
  const rpcUrl = 'http://127.0.0.1:8555';
  async function request(method, params = []) {
    const response = await fetchLive(rpcUrl, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', method, params, id: ++sequence }),
    });
    const { result, error } = await response.json();
    if (error) throw Object.assign(new Error(error.message), { code: error.code, data: error.data });
    return result;
  }
  window.fetch = async (input, options) => {
    if (failConfirm && String(input) === 'http://127.0.0.1:8110/api/images/confirm') {
      failConfirm = false;
      throw new TypeError('Simulated one-shot network failure');
    }
    return fetchLive(input, options);
  };
  window.ethereum = {
    async request({ method, params }) {
      if (method === 'eth_accounts' || method === 'eth_requestAccounts') return [(await request('eth_accounts'))[index]];
      if (method === 'eth_sendTransaction') {
        if (rejectNext) {
          rejectNext = false;
          throw Object.assign(new Error('Rejected by the test wallet'), { code: 4001 });
        }
        if (await request('eth_chainId') !== '0x7a69') throw new Error('Hardhat 31337 is required');
        const result = await request(method, params);
        sent += 1;
        return result;
      }
      return request(method, params);
    },
    on(event, callback) {
      if (!listeners.has(event)) listeners.set(event, new Set());
      listeners.get(event).add(callback);
    },
    removeListener(event, callback) { listeners.get(event)?.delete(callback); },
  };
  window.testWallet = {
    async change(next) {
      index = next;
      for (const callback of listeners.get('accountsChanged') ?? []) callback([(await request('eth_accounts'))[index]]);
    },
    refuse() { rejectNext = true; },
    interruptConfirmation() { failConfirm = true; },
    sent() { return sent; },
  };
}

test('LAB3-10B browser image lifecycle uses live FastAPI, Kubo, PostgreSQL and Hardhat', { timeout: 180_000 }, async (t) => {
  const health = await fetch(API + '/api/health').then((response) => response.json());
  assert.equal(health.deployment_id, DEPLOYMENT, 'Only the isolated LAB3-10B deployment may be used');
  assert.equal(health.status, 'healthy');
  assert.equal(await rpc('eth_chainId'), '0x7a69');
  const accounts = (await rpc('eth_accounts')).map(getAddress);
  await mkdir(evidenceRoot, { recursive: true });
  const output = await mkdtemp(join(evidenceRoot, 'run-'));
  const samples = join(output, 'test-input.png');
  const changed = join(output, 'modified-input.png');
  const downloads = join(output, 'downloads');
  const damaged = Buffer.from(png);
  damaged[damaged.length - 15] ^= 1;
  await writeFile(samples, png);
  await writeFile(changed, damaged);
  await mkdir(downloads);
  const title = 'E2E Image ' + Date.now().toString(36);
  const profile = await mkdtemp(join(tmpdir(), 'hybrid-images-browser-'));
  const browser = spawn(browserPath, [
    '--headless=new', '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
    '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1', '--window-size=1280,900',
    '--user-data-dir=' + profile, 'about:blank',
  ], { windowsHide: true, stdio: 'ignore' });
  let page;
  t.after(async () => {
    try { await page?.command('Browser.close'); } catch {}
    page?.close();
    if (browser.exitCode === null) browser.kill();
    if (dirname(resolve(profile)) === resolve(tmpdir()) && basename(profile).startsWith('hybrid-images-browser-')) {
      await rm(profile, { recursive: true, force: true, maxRetries: 7, retryDelay: 150 });
    }
  });
  const port = await until(async () => {
    try { return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]; }
    catch { return null; }
  }, 'Edge DevTools');
  const targets = await fetch(`http://127.0.0.1:${port}/json/list`).then((r) => r.json());
  page = await connectBrowser(targets.find((target) => target.type === 'page').webSocketDebuggerUrl);
  const steps = [];
  const record = (name, details = {}) => steps.push({ name, ...details });
  const contentCount = () => page.requests.filter(({ method, url }) =>
    method === 'GET' && url.startsWith(API + '/api/images/') && url.endsWith('/content')).length;
  const evidence = () => writeFile(join(output, 'evidence.json'), JSON.stringify({
    deployment: DEPLOYMENT, chainId: '31337', browser: 'Chromium headless / EIP-1193 adapter',
    passed: steps.length, steps, frontendContentRequests: contentCount(),
  }, null, 2));
  t.after(async () => { await evidence(); });
  console.log('Browser evidence: ' + output);

  const navigate = async (path) => { await page.evaluate(`window.location.hash = '#${path}'`); };
  const view = async (name, width = 1280) => {
    await page.command('Emulation.setDeviceMetricsOverride', { width, height: 960, deviceScaleFactor: 1, mobile: false });
    assert.ok(await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Document overflows at ' + width);
    const { data } = await page.command('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
    await writeFile(join(output, `${name}-${width}.png`), Buffer.from(data, 'base64'));
  };
  const txHash = async (selector = '.tx-toast') => {
    const line = await page.evaluate(`document.querySelector(${JSON.stringify(selector)})?.innerText`);
    const hash = txPattern.exec(line ?? '')?.[0];
    assert.ok(hash, 'Confirmed transaction has no visible hash');
    assert.equal((await rpc('eth_getTransactionReceipt', [hash])).status, '0x1');
    return hash;
  };
  const signIn = async () => {
    await page.click('#sign-in');
    await until(() => page.evaluate("Boolean(document.querySelector('#profile-roles .role-tag'))"), 'verified wallet session');
  };
  const switchUser = async (index) => {
    await page.evaluate(`window.testWallet.change(${index})`);
    await signIn();
  };

  await page.command('Page.enable');
  await page.command('Runtime.enable');
  await page.command('Network.enable');
  await page.command('DOM.enable');
  await page.command('Page.setDownloadBehavior', { behavior: 'allow', downloadPath: downloads });
  await page.command('Page.addScriptToEvaluateOnNewDocument', { source: '(' + browserAdapter.toString() + ')()' });
  await page.command('Page.navigate', { url: WEB + '/#/my-images' });
  await signIn();
  await page.text('Withdrawable Balance');
  record('signed_in_owner', { wallet: accounts[4] });

  await page.click('button', 'Upload Image');
  await page.fill('#upload-title', title);
  await page.file('#upload-file', samples);
  await page.evaluate('window.testWallet.refuse()');
  await page.click('button', 'Prepare Upload');
  await page.text('You declined the wallet transaction.');
  assert.equal(await page.evaluate('window.testWallet.sent()'), 0);
  record('upload_wallet_rejection', { actualTransactionCount: 0 });

  await page.evaluate('window.testWallet.interruptConfirmation()');
  await page.click('button', 'Prepare Upload');
  await page.text('Use Retry Confirmation to resume');
  const registered = await page.evaluate('window.testWallet.sent()');
  assert.equal(registered, 1);
  record('png_prepared_and_registered', { sha256: createHash('sha256').update(png).digest('hex') });
  await page.click('button', 'Retry Confirmation');
  await page.text('Image registration and upload confirmed');
  assert.equal(await page.evaluate('window.testWallet.sent()'), registered);
  const registration = await txHash('.upload-progress');
  record('confirmed_after_transport_failure', { txHash: registration, registrationTransactions: registered });
  await view('upload-confirmed');
  const path = (await page.evaluate("document.querySelector('.image-dialog a').getAttribute('href')")).slice(1);
  const id = path.split('/').at(-1);
  await page.click('a', 'View Image');
  await page.text(title);
  await navigate('/library');
  await page.text(title);
  assert.equal(contentCount(), 0);
  await view('library');
  await view('library', 1024);
  await page.fill('input[type="search"]', 'not-a-match');
  await page.text('No images match');
  await page.fill('input[type="search"]', title);
  await page.text(title);
  await page.click('button', 'Table');
  await page.text('On-chain status');
  await navigate('/my-images');
  await page.text(title);
  await view('my-images');
  await view('my-images', 1024);
  record('library_and_owner_catalog', { imageId: id, automaticContentRequests: 0 });

  await navigate(path + '?tab=access');
  await page.fill('#sale-price', '0.05');
  await page.click('#sale-enabled');
  await page.click('button', 'Set Sale');
  await page.text('Confirmed in block');
  const sale = await txHash();
  await view('sale-confirmed');
  record('sale_set', { txHash: sale, priceWei: '50000000000000000' });

  await switchUser(5);
  await page.text('Only the current on-chain owner');
  assert.equal(await page.evaluate("Boolean(document.querySelector('#sale-price'))"), false);
  await navigate('/library');
  await page.text('Protected image');
  await page.text('Locked');
  assert.equal(await page.evaluate("document.querySelectorAll('.image-card img').length"), 0);
  assert.equal(contentCount(), 0);
  await view('buyer-locked-library');
  record('signed_in_buyer_and_locked_placeholder', { wallet: accounts[5] });

  await navigate(path);
  await page.text('Download requires current on-chain access.');
  assert.equal(await page.evaluate("Array.from(document.querySelectorAll('button')).find(x => x.textContent === 'Download & Verify SHA-256').disabled"), true);
  await assertDenied(accounts[5], id);
  assert.equal(contentCount(), 0);
  record('download_denied_before_purchase', { apiStatus: 403, automaticContentRequests: 0 });

  await page.click('button', 'Purchase Access');
  await page.text('0.05 ETH');
  await page.text('Hardhat Local (31337)');
  await page.click('button', 'Confirm Purchase');
  await page.text('Confirmed in block');
  const purchase = await txHash();
  await page.text('Accessible');
  await view('purchase-confirmed');
  await page.click('button', 'Dismiss');
  record('purchased_and_has_access_refreshed', { txHash: purchase });

  await page.click('button', 'Download & Verify SHA-256');
  await page.text('Integrity Verified (MATCH)');
  assert.equal(await page.evaluate("document.querySelector('.verified-image').hidden"), false);
  const saved = await until(async () => {
    try { return await readFile(join(downloads, title + '.png')); } catch { return null; }
  }, 'downloaded PNG');
  assert.deepEqual(saved, png);
  await view('image-details');
  await view('image-details', 1024);
  record('download_and_sha256_match', { bytes: saved.length, contentRequests: contentCount() });

  await page.file('#verify-local-file', samples);
  await until(() => page.evaluate("document.querySelector('.verify-local').innerText.includes('Integrity Verified (MATCH)')"), 'local original SHA-256 match');
  await page.file('#verify-local-file', changed);
  await page.text('Integrity Check Failed (SHA-256 MISMATCH)');
  assert.equal(contentCount(), 1);
  await page.evaluate("document.querySelector('.verify-local').scrollIntoView({ block: 'end' })");
  await view('local-file-mismatch');
  record('independent_local_file_verification', { original: 'MATCH', oneChangedByte: 'MISMATCH', additionalContentRequests: 0 });

  await page.evaluate('window.testWallet.change(4)');
  await until(() => page.evaluate("!document.querySelector('.verified-image') || document.querySelector('.verified-image').hidden"), 'protected preview removed on account change');
  await signIn();
  record('returned_to_owner_and_cleared_preview');

  await navigate('/my-images');
  await page.text(title);
  await page.click('button', 'Access Rights');
  await page.text(accounts[5]);
  await page.text('Purchased');
  const rightRow = '(Array.from(document.querySelectorAll(".image-table tbody tr")).find(row => ' +
    'row.innerText.includes(' + JSON.stringify(title) + ') && row.innerText.includes(' + JSON.stringify(accounts[5]) + ')))';
  await until(() => page.evaluate('Boolean(' + rightRow + ')'), 'purchased right for this image');
  await page.evaluate(rightRow + '.querySelector("button").click()');
  await page.text('Confirmed in block');
  const revoke = await txHash();
  await until(() => page.evaluate('!(' + rightRow + ')'), 'revoked right removed');
  await view('revoke-confirmed');
  record('purchased_access_revoked_from_live_rights', { txHash: revoke });

  await switchUser(5);
  await navigate(path);
  await page.text('Download requires current on-chain access.');
  await assertDenied(accounts[5], id);
  assert.equal(contentCount(), 1);
  record('download_denied_after_revoke', { apiStatus: 403, additionalContentRequests: 0 });

  await switchUser(4);
  await navigate('/my-images');
  await page.text(title);
  await page.click('button', 'Withdraw ETH');
  await page.text('Confirmed in block');
  const withdrawal = await txHash();
  await page.text('0.0 ETH');
  await view('withdraw-confirmed');
  record('withdrawn_and_balance_refreshed', { txHash: withdrawal });

  await navigate(path + '?tab=access');
  await page.fill('#access-wallet', accounts[6]);
  await page.click('button', 'Grant Access');
  await page.text('Confirmed in block');
  record('owner_granted_access', { txHash: await txHash() });
  await navigate('/my-images');
  const imageRow = '(Array.from(document.querySelectorAll(".image-table tbody tr")).find(row => ' +
    'row.innerText.includes(' + JSON.stringify(title) + ')))';
  await until(() => page.evaluate('Boolean(' + imageRow + ')'), 'owned image for suspension');
  await page.evaluate(imageRow + '.querySelector("button").click()');
  await until(() => page.evaluate(imageRow + '?.querySelector("button")?.textContent === "Activate Image"'), 'suspended catalog row');
  const suspended = await txHash();
  await view('suspend-confirmed');
  await navigate(path + '?tab=access');
  await page.text('Manage image access');
  await page.click('button', 'Activate Image');
  await page.text('Suspend Image');
  const activated = await txHash();
  assert.notEqual(suspended, activated);
  await view('activate-confirmed');
  record('suspended_and_activated', { suspendTxHash: suspended, activateTxHash: activated });
  assert.deepEqual(page.errors, []);
  await access(join(output, 'image-details-1024.png'));
});

