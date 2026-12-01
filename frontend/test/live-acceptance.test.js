import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { connectBrowser, until } from './live-browser.js';

const apiRoot = process.env.LAB3_E2E_API_URL ?? 'http://127.0.0.1:8115';
const web = process.env.LAB3_E2E_WEB_URL ?? 'http://127.0.0.1:5185';
const rpcRoot = process.env.LAB3_E2E_RPC_URL ?? 'http://127.0.0.1:8557';
const deployment = process.env.LAB3_E2E_DEPLOYMENT ?? process.env.LAB3_10R_DEPLOYMENT ?? 'localhost-frontend-lab3-10r';
const repository = new URL('../../', import.meta.url);
const evidence = process.env.LAB3_E2E_EVIDENCE ?? fileURLToPath(new URL('runtime/frontend/lab3-10r/evidence/', repository));
const python = process.env.LAB3_PYTHON ?? (process.platform === 'win32'
  ? fileURLToPath(new URL('.venv/Scripts/python.exe', repository)) : 'python3');
const programFiles = process.env['ProgramFiles(x86)'];
const browserPath = process.env.LAB3_BROWSER_EXECUTABLE ?? (process.platform === 'win32'
  ? join(programFiles ?? 'C:/Program Files (x86)', 'Microsoft', 'Edge', 'Application', 'msedge.exe') : 'chromium');

async function rpc(method, params = []) {
  const response = await fetch(rpcRoot, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ jsonrpc: '2.0', method, params, id: 1 }) });
  const data = await response.json();
  assert.equal(data.error, undefined);
  return data.result;
}

async function api(path, { headers, body, method = body ? 'POST' : 'GET', status = 200 } = {}) {
  const response = await fetch(apiRoot + path, { method, headers: { ...headers, ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined });
  assert.equal(response.status, status, path);
  return response;
}

const json = async (path, options) => (await api(path, options)).json();

async function auth(address) {
  const { nonce, message } = await json(`/api/auth/nonce?address=${address}`);
  const signature = await rpc('personal_sign', ['0x' + Buffer.from(message).toString('hex'), address]);
  const credentials = await json('/api/auth/verify', { body: { address, nonce, signature } });
  return { Authorization: 'Bearer ' + credentials.access_token };
}

function adapter(rpcUrl) {
  const listeners = new Map();
  let account = 4;
  let wrong = false;
  let reject = false;
  async function rpc(method, params) {
    const response = await fetch(rpcUrl, { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', method, params, id: 1 }) });
    const { result, error } = await response.json();
    if (error) throw Object.assign(new Error(error.message), { code: error.code });
    return result;
  }
  const emit = (type, value) => listeners.get(type)?.forEach((fn) => fn(value));
  window.ethereum = {
    async request({ method, params }) {
      if (method === 'eth_accounts' || method === 'eth_requestAccounts') return [(await rpc('eth_accounts'))[account]];
      if (method === 'eth_chainId' && wrong) return '0x1';
      if (method === 'wallet_switchEthereumChain') { wrong = false; emit('chainChanged', '0x7a69'); return null; }
      if (method === 'eth_sendTransaction' && reject) { reject = false; throw Object.assign(new Error('User rejected'), { code: 4001 }); }
      return rpc(method, params);
    },
    on(event, fn) { if (!listeners.has(event)) listeners.set(event, new Set()); listeners.get(event).add(fn); },
    removeListener(event, fn) { listeners.get(event)?.delete(fn); },
  };
  window.testWallet = {
    async select(index) { account = index; emit('accountsChanged', [(await rpc('eth_accounts'))[account]]); },
    wrongNetwork() { wrong = true; emit('chainChanged', '0x1'); },
    rejectNext() { reject = true; },
  };
}

async function mapDemoImage(id) {
  const project = process.env.LAB3_COMPOSE_PROJECT;
  if (project) {
    const envFile = process.env.LAB3_COMPOSE_ENV_FILE;
    assert.ok(envFile, 'An explicit isolated Compose env file is required');
    await promisify(execFile)('docker', ['compose', '--env-file', envFile, '-p', project,
      '-f', 'docker-compose.yml', '-f', 'docker/compose.test.yml', 'exec', '-T', 'api',
      'python', '-m', 'scripts.bootstrap_lab3', 'map-e2e', id], { cwd: fileURLToPath(repository) });
  } else {
    await promisify(execFile)(python, ['-B', '-m', 'scripts.run_lab3_10d_fixture', 'map',
      '--port', new URL(apiRoot).port, '--image', id], { cwd: fileURLToPath(repository) });
  }
}

test('One deployment and selected image through the complete browser lifecycle', { timeout: 210_000 }, async (t) => {
  const health = await json('/api/health');
  assert.equal(health.deployment_id, deployment);
  assert.equal(health.status, 'healthy');
  assert.equal(await rpc('eth_chainId'), '0x7a69');
  assert.equal((await json('/api/images')).items.length, 0);
  const accounts = await rpc('eth_accounts');
  const [operator, owner, buyer] = await Promise.all([auth(accounts[3]), auth(accounts[4]), auth(accounts[5])]);
  await mkdir(evidence, { recursive: true });
  const directory = await mkdtemp(join(evidence, 'run-'));
  console.log('Browser evidence: ' + directory);
  const profile = await mkdtemp(join(tmpdir(), 'lab3-10r-browser-'));
  const browser = spawn(browserPath, ['--headless=new', '--disable-background-networking', '--no-first-run',
    '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1', '--user-data-dir=' + profile, 'about:blank'],
  { windowsHide: true, stdio: 'ignore' });
  const checks = {};
  const negative = {};
  let page;
  t.after(async () => {
    await writeFile(join(directory, 'evidence.json'), JSON.stringify({ deployment, chain: '31337',
      browser: 'Chromium, local Hardhat EIP-1193 test adapter', checks, negative }, null, 2));
    try { await page?.command('Browser.close'); } catch {}
    page?.close();
    if (browser.exitCode === null) browser.kill();
    if (dirname(resolve(profile)) === resolve(tmpdir()) && basename(profile).startsWith('lab3-10r-browser-')) {
      await rm(profile, { recursive: true, force: true, maxRetries: 7, retryDelay: 150 });
    }
  });
  const port = await until(async () => {
    try { return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]; } catch { return null; }
  }, 'browser DevTools');
  const targets = await fetch(`http://127.0.0.1:${port}/json/list`).then((response) => response.json());
  page = await connectBrowser(targets.find((target) => target.type === 'page').webSocketDebuggerUrl);
  const click = (label, selector = 'button') => page.click(selector, label);
  const go = (route) => page.evaluate(`location.hash = ${JSON.stringify('#' + route)}`);
  async function screen(name, selector) {
    for (const width of [1280, 1024]) {
      await page.command('Emulation.setDeviceMetricsOverride', { width, height: 960, deviceScaleFactor: 1, mobile: false });
      await page.evaluate(selector ? `document.querySelector(${JSON.stringify(selector)})?.scrollIntoView({ block: 'start' })` : 'scrollTo(0,0)');
      assert.ok(await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), `${name} overflows at ${width}`);
      const { data } = await page.command('Page.captureScreenshot', { format: 'png' });
      await writeFile(join(directory, `${name}-${width}.png`), Buffer.from(data, 'base64'));
    }
  }
  async function sign(index) {
    if (index !== undefined) await page.evaluate(`testWallet.select(${index})`);
    await page.click('#sign-in');
    await until(() => page.evaluate(`Boolean(document.querySelector('#profile-roles .role-tag'))`), 'signed wallet');
  }
  async function change(selector, value) {
    await page.fill(selector, value);
    await page.evaluate(`document.querySelector(${JSON.stringify(selector)}).dispatchEvent(new Event('change', { bubbles: true }))`);
  }
  async function tx(selector = '.tx-toast') {
    const hash = await until(() => page.evaluate(`document.querySelector(${JSON.stringify(selector)})?.innerText.match(/0x[0-9a-f]{64}/i)?.[0]`), 'visible transaction hash');
    assert.equal((await rpc('eth_getTransactionReceipt', [hash])).status, '0x1');
    return hash;
  }
  const notifications = async (headers) => (await json('/api/notifications?limit=50', { headers })).items;
  const event = (headers, name, hash) => until(async () => (await notifications(headers)).find((entry) =>
    entry.event_name === name && (!hash || entry.tx_hash === hash)), name, 22_000);
  const catalogMetric = () => page.evaluate(`Array.from(document.querySelectorAll('#page *')).find(el =>
    el.childElementCount === 0 && el.textContent === 'Total Downloads of My Images')?.nextElementSibling?.textContent`);

  await page.command('Page.enable');
  await page.command('DOM.enable');
  await page.command('Network.enable');
  await page.command('Runtime.enable');
  await page.command('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: directory });
  await page.command('Page.addScriptToEvaluateOnNewDocument', { source: `(${adapter.toString()})(${JSON.stringify(rpcRoot)})` });
  await page.command('Page.navigate', { url: web + '/#/my-images' });
  await sign();
  checks.ownerAuthenticated = true;
  await until(async () => await catalogMetric() === '0', 'owner delivery count before the upload');
  await click('Upload Image');
  const title = 'Acceptance PNG <svg onload=window.titleInjected=1>';
  const imagePath = join(directory, 'input.png');
  const encoded = await page.evaluate(`(() => { const canvas = document.createElement('canvas'); canvas.width=64; canvas.height=48;
    const draw=canvas.getContext('2d'); draw.fillStyle='#2484e0'; draw.fillRect(0,0,64,48); return canvas.toDataURL().split(',')[1]; })()`);
  const png = Buffer.from(encoded, 'base64');
  await writeFile(imagePath, png);
  await page.fill('#upload-title', title);
  await page.file('#upload-file', imagePath);
  await screen('upload');
  await page.evaluate('testWallet.rejectNext()');
  await click('Prepare Upload');
  await page.text('You declined the wallet transaction.');
  await screen('wallet-rejected');
  await click('Prepare Upload');
  await page.text('Image registration and upload confirmed');
  checks.registration = await tx('.upload-progress');
  await screen('registration');
  const path = (await page.evaluate(`document.querySelector('.image-dialog a').getAttribute('href')`)).slice(1);
  const id = path.split('/').at(-1);
  checks.imageId = id;
  await click('View Image', 'a');
  await page.text(title);
  assert.equal(await page.evaluate('window.titleInjected'), undefined);
  const meta = await json(`/api/images/${id}`);
  assert.ok(meta.in_ipfs && meta.in_cold_storage && !meta.in_ram_cache);
  checks.storageBefore = { ipfs: true, cold: true, ram: false };
  await go('/library');
  await page.text(title);
  await screen('image-library');
  await go('/my-images');
  await page.text(title);
  await until(async () => await catalogMetric() === '0', 'owner delivery count before purchase');
  await screen('my-images');
  checks.ownerDownloads = { before: '0' };

  await go(path + '?tab=access');
  await page.fill('#sale-price', '0.05');
  await page.click('#sale-enabled');
  await click('Set Sale');
  await page.text('Confirmed in block');
  checks.sale = await tx();
  const sale = await event(owner, 'SaleChanged', checks.sale);
  assert.ok(!(await notifications(buyer)).some((entry) => entry.tx_hash === sale.tx_hash));
  await page.click('.notification-bell');
  await page.text('Sale settings changed');
  await screen('sale-notification');
  await click('Close', 'dialog button');

  await sign(5);
  await go(path);
  await page.text('Protected image');
  assert.equal((await api(`/api/images/${id}/content`, { headers: buyer, status: 403 })).headers.get('x-original-sha256'), null);
  await screen('denied-before-purchase');
  assert.equal(page.requests.filter((req) => req.url.endsWith('/content')).length, 0);
  await click('Purchase Access');
  await click('Confirm Purchase');
  await page.text('Confirmed in block');
  checks.purchase = await tx();
  await screen('purchase');
  const [ownerPurchase, buyerPurchase] = await Promise.all([event(owner, 'AccessPurchased', checks.purchase), event(buyer, 'AccessPurchased', checks.purchase)]);
  assert.notEqual(ownerPurchase.notification_id, buyerPurchase.notification_id);
  checks.purchaseRecipients = ['buyer', 'owner'];
  await page.click('.notification-bell');
  await page.text('Access purchase');
  await screen('notifications-drawer');
  await click('Close', 'dialog button');

  await go('/predictions');
  await page.text('ML Predictions');
  assert.equal(await page.evaluate(`Array.from(document.querySelectorAll('button')).some(el => el.textContent === 'Run Forecast')`), false);
  for (const [route, body] of [['/api/ml/predict', { image_id: id }], ['/api/cache/plan/execute', {}], ['/api/oracle/publish', { image_id: id }]]) {
    await api(route, { headers: buyer, body, status: 403 });
  }
  negative.insufficientRole = [403, 403, 403];
  await screen('negative-role');

  await sign(3);
  await mapDemoImage(id);
  const beforeAnomaly = (await json('/api/ml/predictions')).items.length;
  const invalid = await json('/api/ml/predict', { headers: operator, body: { features: { lag1: -5, lag2: 0, lag7: 0, mean7: 0, weekday: 9 } }, status: 422 });
  assert.ok(invalid.code);
  await click('Run Forecast');
  await change('#page select[name=mode]', 'adhoc_validation');
  for (const feature of ['lag1', 'lag2', 'lag7', 'mean7', 'weekday']) await page.fill(`input[name=${feature}]`, feature === 'lag1' ? '-5' : '0');
  await click('Generate Forecast');
  await page.text('non-negative');
  await screen('negative-ml');
  await page.fill('input[name=lag1]', '0');
  await page.fill('input[name=weekday]', '9');
  await click('Generate Forecast');
  await page.text('weekday must be');
  await screen('negative-weekday');
  assert.equal((await json('/api/ml/predictions')).items.length, beforeAnomaly);
  negative.mlAnomaly = 422;
  await change('#page select[name=mode]', 'synthetic_demo');
  await page.fill('input[name=image_id]', id);
  await page.fill('input[name=forecast_date]', '2026-10-05');
  await click('Generate Forecast');
  await page.text('Individual TreeSHAP');
  const forecasts = await json(`/api/ml/predictions?image_id=${id}&mode=synthetic_demo`);
  const forecastId = forecasts.items[0].forecast_id;
  checks.forecast = { id: forecastId, mode: 'synthetic_demo', mappedDatasetImage: 783 };
  await page.text('Nominal interval');
  for (const feature of ['lag1', 'lag2', 'lag7', 'mean7', 'weekday']) await page.text(feature);
  await screen('ml-predictions');
  await screen('shap', '[aria-label="SHAP feature values"]');
  await go(path + '?tab=predictions');
  await page.text('Individual TreeSHAP');
  await screen('image-shap');

  await go('/cache');
  await change('#page form select', 'synthetic_demo');
  await page.fill('#page form input[type=date]', '2026-10-05');
  await page.fill('#page form input[inputmode=numeric]', '4096');
  await click('Execute Prefetch Plan');
  await page.text('prefetched');
  const analytics = await json('/api/cache/analytics');
  assert.ok(analytics.cached_image_ids_lru.includes(id) && analytics.ram_cache.used_bytes > 0);
  assert.equal(analytics.successful_user_requests, 0);
  assert.ok(analytics.latest_plan?.plan_id);
  checks.prefetch = { planId: analytics.latest_plan.plan_id, bytes: analytics.ram_cache.used_bytes, firstUserDeliveryPending: true };
  await screen('cache-analytics');
  await screen('cache-planner', 'table[aria-label="Prefetch plan items"]');
  await go('/predictions');
  await click(`View forecast #${forecastId}`);
  await click('Publish Audit');
  await page.text('Confirmed on-chain');
  const job = (await json('/api/oracle/jobs', { headers: operator })).items.find((entry) => entry.forecast_id === forecastId);
  assert.equal(job.status, 'confirmed');
  assert.equal(job.image_id, id);
  assert.equal(job.model_sha256, forecasts.items[0].model_sha256);
  assert.equal((await rpc('eth_getTransactionReceipt', [job.tx_hash])).status, '0x1');
  checks.audit = { id: job.audit_id, txHash: job.tx_hash, forecastId, modelSha256: job.model_sha256 };
  await screen('oracle-confirmed', '.ml-oracle-state');

  await sign(5);
  await go(path);
  await click('Download & Verify SHA-256');
  await page.text('Integrity Verified (MATCH)');
  await page.text('RAM Cache');
  const response = await json('/api/cache/analytics');
  assert.equal(response.delivery_sources.ram_cache.requests, 1);
  const firstDelivery = page.responses.find((reply) =>
    reply.url === `${apiRoot}/api/images/${id}/content` && reply.type !== 'Preflight' && reply.status === 200);
  assert.equal(firstDelivery?.storageSource, 'ram_cache');
  checks.download = { source: 'ram_cache', sha256: createHash('sha256').update(png).digest('hex') };
  await screen('image-details');
  await screen('image-match', '.image-download-status');
  const altered = Buffer.from(png); altered[altered.length - 15] ^= 1;
  const alteredFile = join(directory, 'modified.png');
  await writeFile(alteredFile, altered);
  await page.file('#verify-local-file', alteredFile);
  await page.text('Integrity Check Failed (SHA-256 MISMATCH)');
  negative.imageMismatch = true;
  await screen('image-mismatch', '.verify-local');
  await sign(4);
  await go('/my-images');
  await until(async () => await catalogMetric() === '1', 'owner delivery count after user download');
  checks.ownerDownloads.after = '1';
  await screen('owner-counter');

  await go(`/audit?audit=${job.audit_id}`);
  await page.text(job.tx_hash);
  await page.text('Registered on-chain');
  await screen('blockchain-audit');
  await click('Verify IPFS Report SHA-256');
  await page.text('MATCH');
  await screen('report-match', '#page section:has(input[type=file])');
  const report = Buffer.from(await (await api(`/api/audit/reports/${job.audit_id}?format=raw`)).arrayBuffer());
  checks.reportHash = '0x' + createHash('sha256').update(report).digest('hex');
  report[0] ^= 1;
  const modifiedReport = join(directory, 'modified-report.json');
  await writeFile(modifiedReport, report);
  await page.file('#page input[type=file]', modifiedReport);
  await click('Verify Local Report');
  await page.text('MISMATCH');
  negative.reportMismatch = true;
  await screen('report-mismatch', '#page section:has(input[type=file])');

  await go('/my-images');
  await click('Withdraw ETH');
  await page.text('Confirmed in block');
  checks.withdraw = await tx();
  await screen('withdraw-confirmed');
  await go(path + '?tab=access');
  await page.fill('#access-wallet', accounts[5]);
  await click('Revoke Access');
  await page.text('Confirmed in block');
  checks.revoke = await tx();
  await screen('revoke-confirmed');
  assert.ok((await json(`/api/images/${id}`)).in_ram_cache);
  await api(`/api/images/${id}/content`, { headers: buyer, status: 403 });
  assert.equal((await json(`/api/images/${id}`, { headers: buyer })).has_access, false);
  negative.revocation = { status: 403, ramStillResident: true };
  await event(buyer, 'AccessRevoked', checks.revoke);
  await sign(5);
  await go(path);
  await page.text('Download requires current on-chain access.');
  await screen('negative-revocation');
  await page.click('.notification-bell');
  await page.text('Access revoked');
  await screen('revoke-notification');
  await page.command('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
  await until(() => page.evaluate(`!document.querySelector('dialog[open]') && document.activeElement.classList.contains('notification-bell')`), 'drawer closed with focus restored');
  checks.notificationEscape = true;

  await go('/overview');
  await page.text('Daily user downloads');
  await screen('overview');
  await go('/models');
  await page.text('LightGBM');
  await screen('model-comparison');
  await page.evaluate('history.back()');
  await page.text('Daily user downloads');
  await page.evaluate('history.forward()');
  await page.text('Model Comparison');
  await page.evaluate('testWallet.wrongNetwork()');
  await until(() => page.evaluate(`!document.querySelector('#network-warning').hidden`), 'wrong network warning');
  await screen('wrong-network');
  await page.click('#switch-network');
  await until(() => page.evaluate(`document.querySelector('#network-warning').hidden`), 'network restored');
  checks.historyAndNetwork = true;
  assert.deepEqual(page.errors, []);
});
