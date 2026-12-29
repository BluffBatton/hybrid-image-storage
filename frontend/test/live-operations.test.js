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

const API = 'http://127.0.0.1:8113';
const WEB = 'http://127.0.0.1:5183';
const RPC = 'http://127.0.0.1:8556';
const DEPLOYMENT = process.env.LAB3_10D_DEPLOYMENT ?? 'localhost-frontend-lab3-10d';
const stand = fileURLToPath(new URL('../../runtime/frontend/lab3-10d/', import.meta.url));
const python = fileURLToPath(new URL('../../.venv/Scripts/python.exe', import.meta.url));
const programFiles = process.env['ProgramFiles(x86)'];
const browserPath = process.env.LAB3_BROWSER_EXECUTABLE ??
  (programFiles ? join(programFiles, 'Microsoft', 'Edge', 'Application', 'msedge.exe') : 'msedge');

async function rpc(method, params = []) {
  const response = await fetch(RPC, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ jsonrpc: '2.0', method, params, id: 1 }) });
  const { result, error } = await response.json();
  assert.equal(error, undefined);
  return result;
}

async function api(path, { base = API, headers, method = 'GET', body, status = 200 } = {}) {
  const response = await fetch(base + path, { method, headers: { ...headers, ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined });
  assert.equal(response.status, status, path);
  return response;
}

async function token(address, base = API) {
  const nonce = await (await api(`/api/auth/nonce?address=${address}`, { base })).json();
  const signature = await rpc('personal_sign', ['0x' + Buffer.from(nonce.message).toString('hex'), address]);
  const response = await api('/api/auth/verify', { base, method: 'POST', body: { address, nonce: nonce.nonce, signature } });
  return { Authorization: 'Bearer ' + (await response.json()).access_token };
}

function adapter() {
  let account = 3;
  const listeners = new Map();
  async function request(method, params = []) {
    const response = await fetch('http://127.0.0.1:8556', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', method, params, id: 1 }) });
    const { result, error } = await response.json();
    if (error) throw Object.assign(new Error(error.message), { code: error.code });
    return result;
  }
  window.ethereum = {
    async request(args) {
      if (args.method === 'eth_accounts' || args.method === 'eth_requestAccounts') return [(await request('eth_accounts'))[account]];
      return request(args.method, args.params);
    },
    on(event, fn) {
      if (!listeners.has(event)) listeners.set(event, new Set());
      listeners.get(event).add(fn);
    },
    removeListener(event, fn) { listeners.get(event)?.delete(fn); },
  };
  window.testWallet = { async select(index) {
    account = index;
    const next = [(await request('eth_accounts'))[account]];
    for (const fn of listeners.get('accountsChanged') ?? []) fn(next);
  } };
}

test('LAB3-10D browser cache, direct audit, raw report and notification lifecycle', { timeout: 210_000 }, async (t) => {
  const health = await (await api('/api/health')).json();
  assert.equal(health.deployment_id, DEPLOYMENT);
  assert.equal(health.status, 'healthy');
  const accounts = await rpc('eth_accounts');
  assert.equal(await rpc('eth_chainId'), '0x7a69');
  const [op, owner, buyer] = await Promise.all([token(accounts[3]), token(accounts[4]), token(accounts[5])]);
  const withoutModel = 'http://127.0.0.1:8114';
  assert.equal((await (await api('/api/health', { base: withoutModel })).json()).deployment_id, DEPLOYMENT);
  await api('/api/ml/models', { base: withoutModel, status: 503 });
  const image = await (await api('/api/images/1')).json();
  assert.equal(image.title, 'Demo Ocean');

  const runs = join(stand, 'evidence');
  await mkdir(runs, { recursive: true });
  const path = await mkdtemp(join(runs, 'run-'));
  const temp = resolve(tmpdir());
  const profile = await mkdtemp(join(temp, 'lab3-10d-browser-'));
  const evidence = [];
  const record = (name, data = {}) => evidence.push({ name, ...data });
  const browser = spawn(browserPath, ['--headless=new', '--no-first-run', '--disable-background-networking', '--remote-debugging-port=0',
    '--remote-debugging-address=127.0.0.1', '--user-data-dir=' + profile, 'about:blank'], { windowsHide: true, stdio: 'ignore' });
  let page;
  t.after(async () => {
    await writeFile(join(path, 'evidence.json'), JSON.stringify({ deployment: DEPLOYMENT, chain: '31337',
      browser: 'Chromium headless with Hardhat EIP-1193 adapter', passed: evidence.length, steps: evidence }, null, 2));
    try { await page?.command('Browser.close'); } catch {}
    page?.close();
    if (browser.exitCode === null) browser.kill();
    if (dirname(resolve(profile)) === temp && basename(profile).startsWith('lab3-10d-browser-')) {
      await rm(profile, { recursive: true, force: true, maxRetries: 7, retryDelay: 150 });
    }
  });
  console.log('Browser evidence: ' + path);
  const port = await until(async () => {
    try { return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]; } catch { return null; }
  }, 'browser DevTools');
  const targets = await fetch(`http://127.0.0.1:${port}/json/list`).then((response) => response.json());
  page = await connectBrowser(targets.find((target) => target.type === 'page').webSocketDebuggerUrl);
  const go = (route) => page.evaluate(`window.location.hash = ${JSON.stringify('#' + route)}`);
  const download = (name) => until(async () => { try { return await readFile(join(path, name)); } catch { return null; } }, name);
  const click = (label, selector = 'button') => page.click(selector, label);
  const rows = (name) => page.evaluate(`Array.from(document.querySelectorAll('table[aria-label="${name}"] tbody tr'), row => row.innerText)`);
  const kpi = (label) => page.evaluate(`Array.from(document.querySelectorAll('dt')).find(el => el.textContent === ${JSON.stringify(label)})?.nextElementSibling.textContent`);
  async function screenshot(name, selector) {
    for (const width of [1280, 1024]) {
      await page.command('Emulation.setDeviceMetricsOverride', { width, height: 960, mobile: false, deviceScaleFactor: 1 });
      await page.evaluate(selector ? `document.querySelector(${JSON.stringify(selector)})?.scrollIntoView({ block: 'start' })` : 'window.scrollTo(0,0)');
      assert.ok(await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), `${name} overflows at ${width}`);
      const { data } = await page.command('Page.captureScreenshot', { format: 'png' });
      await writeFile(join(path, `${name}-${width}.png`), Buffer.from(data, 'base64'));
    }
  }
  async function sign(role, index) {
    if (index !== undefined) await page.evaluate(`testWallet.select(${index})`);
    await page.click('#sign-in');
    await until(() => page.evaluate(`Array.from(document.querySelectorAll('#profile-roles .role-tag')).some(el => el.textContent === ${JSON.stringify(role)})`), `signed ${role}`);
  }
  async function choose(selector, value) {
    await page.fill(selector, value);
    await page.evaluate(`document.querySelector(${JSON.stringify(selector)}).dispatchEvent(new Event('change', { bubbles: true }))`);
  }
  const notifications = async (headers) => (await (await api('/api/notifications?limit=50', { headers })).json());
  const notifyEvent = async (headers, name) => until(async () => (await notifications(headers)).items.find((event) => event.event_name === name), name + ' indexed', 22_000);
  const openNotifications = () => page.click('.notification-bell');
  const closeNotifications = () => click('Close', 'dialog[aria-label="Notifications"] button');

  await page.command('Page.enable');
  await page.command('Runtime.enable');
  await page.command('Network.enable');
  await page.command('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: path });
  await page.command('Page.addScriptToEvaluateOnNewDocument', { source: `(${adapter.toString()})()` });
  await page.command('Page.navigate', { url: WEB + '/#/cache' });
  await page.text('RAM cache telemetry');
  let data = await (await api('/api/cache/analytics')).json();
  assert.equal(await kpi('Capacity'), `${data.ram_cache.capacity_bytes.toLocaleString('en-US')} B`);
  assert.equal(data.daily_user_downloads.length, 14);
  await screenshot('cache-runtime');
  await go('/overview');
  await until(() => page.evaluate(`Boolean(document.querySelector('[aria-label="Successful deliveries by UTC day"]'))`), 'UTC daily delivery series');
  await go('/cache');
  record('live_cache_telemetry', { capacity: data.ram_cache.capacity_bytes, days: data.daily_user_downloads.length });

  const simulation = await (await api('/api/cache/simulation?format=json')).json();
  await page.text('Target missed.');
  assert.equal((await rows('Offline strategies')).length, 5);
  for (const item of simulation.strategies) await page.text(item.display_name);
  await screenshot('offline-simulation', '#page section:has([aria-label="Offline strategies"])');
  record('five_offline_strategies', { strategies: simulation.strategies.map((item) => item.strategy_id) });
  for (const format of ['csv', 'json']) {
    await click(`Download ${format.toUpperCase()}`);
    const expected = Buffer.from(await (await api(`/api/cache/simulation?format=${format}`)).arrayBuffer());
    assert.deepEqual(await download('cache-simulation.' + format), expected);
  }
  record('json_csv_exports_match_api');

  await sign('Operator');
  await page.text('Execute Prefetch Plan');
  assert.ok(!data.cached_image_ids_lru.includes('1'));
  await choose('#page form select', 'synthetic_demo');
  await page.fill('#page form input[type=date]', '2026-10-05');
  await page.fill('#page form input[inputmode=numeric]', '4096');
  await click('Execute Prefetch Plan');
  await page.text('Predictive prefetch');
  await page.text('prefetched');
  const planId = await kpi('Plan ID');
  assert.ok(planId);
  record('operator_executed_synthetic_prefetch', { planId });
  data = await (await api('/api/cache/analytics')).json();
  assert.ok(data.cached_image_ids_lru.includes('1'));
  assert.ok(data.ram_cache.used_bytes > 0);
  assert.equal(data.successful_user_requests, 0);
  assert.equal(page.requests.filter((entry) => entry.url.endsWith('/content')).length, 0);
  await screenshot('prefetched');
  record('encrypted_image_cached_before_first_download', { lru: data.cached_image_ids_lru, bytes: data.ram_cache.used_bytes });

  await page.command('Page.navigate', { url: 'http://127.0.0.1:5184/#/cache' });
  await sign('Operator');
  await click('Execute Prefetch Plan');
  await page.text('fallback_lru');
  assert.equal(await kpi('Fallback Mode'), 'Reactive LRU');
  record('missing_model_reactive_lru_fallback');
  await page.command('Page.navigate', { url: WEB + '/#/cache' });
  await sign('Operator');
  await click('Clear RAM Cache');
  await page.text('consumed daily budget are kept');
  await click('Confirm Clear RAM Cache');
  await page.text('Cleared RAM entries: 1.');
  const imageAfter = await (await api('/api/images/1')).json();
  assert.ok(imageAfter.in_ipfs && imageAfter.in_cold_storage && !imageAfter.in_ram_cache);
  record('clear_ram_preserves_durable_storage', { clearedEntries: 1 });

  await sign('User', 5);
  assert.equal(await page.evaluate(`Array.from(document.querySelectorAll('button')).some(el => el.textContent === 'Execute Prefetch Plan')`), false);
  await api('/api/cache/plan/execute', { headers: buyer, method: 'POST', body: {}, status: 403 });
  await api('/api/cache/clear', { headers: buyer, method: 'DELETE', status: 403 });
  record('user_cannot_mutate_cache');

  await sign('Operator', 3);
  const list = await (await api('/api/ml/predictions?mode=synthetic_demo&image_id=1&forecast_date=2026-10-05')).json();
  const expectedForecast = list.items.find((item) => item.image_id === '1');
  assert.ok(expectedForecast);
  await go('/predictions');
  await click(`View forecast #${expectedForecast.forecast_id}`);
  await click('Publish Audit');
  await page.text('Confirmed on-chain');
  const jobList = await (await api('/api/oracle/jobs', { headers: op })).json();
  const job = jobList.items.find((item) => item.forecast_id === expectedForecast.forecast_id);
  assert.equal(job.status, 'confirmed');
  assert.equal((await rpc('eth_getTransactionReceipt', [job.tx_hash])).status, '0x1');
  record('operator_published_actual_audit', { forecastId: job.forecast_id, auditId: job.audit_id, txHash: job.tx_hash });

  await go(`/audit?audit=${job.audit_id}`);
  await page.text('Registered on-chain');
  await page.text(job.tx_hash);
  assert.equal(await kpi('Report Hash'), job.report_hash.startsWith('0x') ? job.report_hash : '0x' + job.report_hash);
  assert.ok(page.requests.some((entry) => entry.url === RPC + '/'));
  assert.equal(page.requests.filter((entry) => entry.url.includes('/api/audit/reports/')).length, 0);
  await screenshot('direct-audit', '#page [aria-label="On-chain audit records"]');
  record('audit_direct_rpc_registry');

  const raw = Buffer.from(await (await api(`/api/audit/reports/${job.audit_id}?format=raw`)).arrayBuffer());
  const expectedHash = '0x' + createHash('sha256').update(raw).digest('hex');
  await click('Verify IPFS Report SHA-256');
  await until(async () => await kpi('Computed SHA-256') === expectedHash, 'original report Web Crypto match');
  assert.match(await page.evaluate(`document.querySelector('#page').innerText`), /\bMATCH\b/);
  await screenshot('report-match', '#page section:has(input[type=file])');
  record('original_ipfs_report_sha256_match', { sha256: expectedHash });
  const altered = Buffer.from(raw);
  altered[0] ^= 1;
  const alteredPath = join(path, 'modified-report.json');
  await writeFile(alteredPath, altered);
  await page.file('#page input[type=file]', alteredPath);
  await click('Verify Local Report');
  await page.text('MISMATCH');
  await screenshot('report-mismatch', '#page section:has(input[type=file])');
  record('modified_local_report_sha256_mismatch');

  await sign('User', 5);
  await go('/images/1');
  await click('Purchase Access');
  await click('Confirm Purchase');
  await until(() => page.evaluate(`Array.from(document.querySelectorAll('button')).some(el => el.textContent === 'Download & Verify SHA-256' && !el.disabled)`), 'purchased access confirmed');
  const buyerPurchase = await notifyEvent(buyer, 'AccessPurchased');
  record('purchase_generates_real_notification', { txHash: buyerPurchase.tx_hash });
  await openNotifications();
  await page.text('Access purchase');
  await screenshot('buyer-notifications');
  await closeNotifications();
  await sign('Owner', 4);
  const ownerPurchase = await notifyEvent(owner, 'AccessPurchased');
  assert.equal(buyerPurchase.tx_hash, ownerPurchase.tx_hash);
  assert.notEqual(buyerPurchase.notification_id, ownerPurchase.notification_id);
  await openNotifications();
  await page.text('Access purchase');
  await closeNotifications();
  record('owner_and_buyer_receive_scoped_purchase');
  await go('/images/1?tab=access');
  await page.fill('#access-wallet', accounts[5]);
  await click('Revoke Access');
  const revoked = await notifyEvent(buyer, 'AccessRevoked');
  const audited = await notifyEvent(op, 'AuditPublished');
  assert.equal(audited.tx_hash, job.tx_hash);
  assert.ok(!(await notifications(buyer)).items.some((event) => event.event_name === 'AuditPublished'));
  record('revoke_and_audit_reach_correct_recipients', { revokeTx: revoked.tx_hash, auditId: audited.audit_id });

  await sign('User', 5);
  await openNotifications();
  await page.text('Access revoked');
  const before = (await notifications(buyer)).unread_count;
  assert.ok(before >= 2);
  await click('Mark as read', `[data-notification-id="${revoked.notification_id}"] button`);
  await until(async () => (await notifications(buyer)).unread_count === before - 1, 'mark as read');
  await until(() => page.evaluate(`document.querySelector('.notification-bell').getAttribute('aria-label') === 'Notifications, ${before - 1} unread'`), 'updated unread badge');
  await click('Mark all as read');
  await until(async () => (await notifications(buyer)).unread_count === 0, 'mark all as read');
  await until(() => page.evaluate(`document.querySelector('.notification-bell').getAttribute('aria-label') === 'Notifications, 0 unread'`), 'zero unread badge');
  record('notification_read_and_read_all_refresh_unread_count');
  await page.evaluate('testWallet.select(4)');
  assert.equal(await page.evaluate('Boolean(document.querySelector("dialog[open]"))'), false);
  await sign('Owner');
  await openNotifications();
  await page.text('Access purchase');
  assert.equal(await page.evaluate(`document.querySelector('[aria-label="Notifications"]').innerText.includes('Access revoked')`), false);
  await page.command('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
  await until(() => page.evaluate('!document.querySelector("dialog[open]")'), 'drawer closed by Escape');
  record('account_change_clears_previous_notifications');

  await go('/audit');
  await click('Contract Events');
  const logs = await until(async () => { const values = await rows('Contract event logs'); return values.length ? values : null; }, 'contract log table');
  for (const name of ['ImageRegistry', 'AccessPayment', 'CacheAuditRegistry']) assert.ok(logs.some((row) => row.includes(name)), name);
  await screenshot('contract-events');
  record('three_contracts_emit_real_logs', { logCount: logs.length });
  await go('/images/1?tab=audit');
  await page.text('Related Audit Records');
  await click(`View audit #${job.audit_id}`);
  await page.text(job.tx_hash);
  await screenshot('image-audit');
  record('image_details_related_audit');

  const beforeRescan = (await Promise.all([buyer, owner, op].map(notifications))).map((group) => group.items.map((item) => item.notification_id));
  const runFixture = promisify(execFile);
  const fixture = ['-B', '-m', 'scripts.run_lab3_10d_fixture'];
  await runFixture(python, [...fixture, 'rescan']);
  await until(async () => (await runFixture(python, [...fixture, 'checkpoint'])).stdout.trim() === '3', 'live event rescan checkpoints');
  assert.deepEqual((await Promise.all([buyer, owner, op].map(notifications))).map((group) => group.items.map((item) => item.notification_id)), beforeRescan);
  record('event_rescan_does_not_duplicate_notifications');

  await go(`/audit?audit=${job.audit_id}`);
  await page.text(job.tx_hash);
  const pid = Number((await readFile(join(stand, 'api.pid'), 'utf8')).trim());
  assert.ok(Number.isInteger(pid) && pid > 1 && pid !== process.pid);
  const { stdout: ports } = await runFixture('netstat.exe', ['-ano', '-p', 'TCP']);
  const listener = ports.match(/^\s*TCP\s+127\.0\.0\.1:8113\s+\S+\s+LISTENING\s+(\d+)\s*$/m);
  assert.equal(Number(listener?.[1]), pid, 'PID must be the isolated 8113 listener');
  process.kill(pid);
  await until(async () => { try { await fetch(API + '/api/health'); return false; } catch { return true; } }, 'isolated FastAPI stops', 20_000);
  await until(() => page.evaluate(`document.body.innerText.includes('FastAPI is unavailable')`), 'frontend detects API outage', 45_000);
  await page.text(job.tx_hash);
  await openNotifications();
  await page.text('Notifications are temporarily unavailable.');
  await closeNotifications();
  await screenshot('audit-fastapi-offline');
  await page.command('Page.reload', { ignoreCache: true });
  await page.text('On-chain audit requires a verified deployment.');
  record('verified_deployment_keeps_direct_audit_with_fastapi_stopped');
  assert.equal(evidence.length, 21);
  assert.deepEqual(page.errors, []);
});
