import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import test from 'node:test';
import { connectBrowser, until } from './live-browser.js';

const repository = fileURLToPath(new URL('../../', import.meta.url));
const root = process.env.LAB3_E2E_EVIDENCE ?? fileURLToPath(new URL('../../runtime/frontend/lab3-10r/evidence/', import.meta.url));
const platform = process.env['ProgramFiles(x86)'];
const executable = process.env.LAB3_BROWSER_EXECUTABLE ?? (process.platform === 'win32'
  ? join(platform ?? 'C:/Program Files (x86)', 'Microsoft', 'Edge', 'Application', 'msedge.exe') : 'chromium');
const healthy = process.env.LAB3_E2E_WEB_URL ?? 'http://127.0.0.1:5185';
const api = process.env.LAB3_E2E_API_URL;
const rpc = process.env.LAB3_E2E_RPC_URL ?? 'http://127.0.0.1:8557';
const auditRoute = '/#/audit?audit=1';

test('isolated service outages and browser recovery', { timeout: 110_000 }, async (t) => {
  const scope = process.env.LAB3_E2E_DEPLOYMENT ?? process.env.LAB3_10R_DEPLOYMENT ?? 'localhost-frontend-lab3-10r';
  const project = process.env.LAB3_COMPOSE_PROJECT;
  const withCompose = Boolean(project);
  const dbUrl = withCompose ? api : 'http://127.0.0.1:8116';
  const ipfsUrl = withCompose ? api : 'http://127.0.0.1:8117';
  const health = async (url) => (await fetch(url + '/api/health')).json();
  const compose = (...args) => promisify(execFile)('docker', [
    'compose', '--env-file', process.env.LAB3_COMPOSE_ENV_FILE, '-p', project,
    '-f', 'docker-compose.yml', '-f', 'docker/compose.test.yml', ...args,
  ], { cwd: repository });
  let stopped;
  if (withCompose) {
    assert.ok(api && process.env.LAB3_COMPOSE_ENV_FILE, 'An isolated Compose environment is required');
    assert.equal((await health(api)).deployment_id, scope);
    const check = await compose('exec', '-T', 'api', 'printenv', 'LAB3_DEMO_SEED');
    assert.equal(check.stdout.trim(), '0', 'Outage tests are restricted to the unseeded acceptance stack');
    t.after(async () => { if (stopped) await compose('start', stopped); });
  }

  async function outage(service, component, url, path) {
    if (withCompose) {
      stopped = service;
      await compose('stop', service);
    }
    const snapshot = await health(url);
    assert.equal(snapshot.deployment_id, scope);
    assert.notEqual(snapshot.components[component].status, 'healthy');
    if (component === 'ipfs') assert.equal(snapshot.components.postgresql.status, 'healthy');
    assert.equal((await fetch(url + path)).status, 503);
  }
  async function recover() {
    if (stopped) {
      await compose('start', stopped);
      await until(async () => {
        try { return (await health(api)).status === 'healthy'; } catch { return false; }
      }, `${stopped} readiness`, 30_000);
      stopped = undefined;
    }
  }

  await mkdir(root, { recursive: true });
  const output = await mkdtemp(join(root, 'resilience-'));
  console.log('Browser evidence: ' + output);
  const profile = await mkdtemp(join(tmpdir(), 'lab3-10r-resilience-'));
  const browser = spawn(executable, ['--headless=new', '--no-first-run', '--disable-background-networking', '--remote-debugging-port=0',
    '--remote-debugging-address=127.0.0.1', '--user-data-dir=' + profile, 'about:blank'], { windowsHide: true, stdio: 'ignore' });
  const checks = {};
  let page;
  t.after(async () => {
    await writeFile(join(output, 'evidence.json'), JSON.stringify({ scope, checks }, null, 2));
    try { await page?.command('Browser.close'); } catch {}
    page?.close();
    if (browser.exitCode === null) browser.kill();
    if (dirname(resolve(profile)) === resolve(tmpdir()) && basename(profile).startsWith('lab3-10r-resilience-')) {
      await rm(profile, { recursive: true, force: true, maxRetries: 7, retryDelay: 150 });
    }
  });
  const port = await until(async () => {
    try { return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]; } catch { return null; }
  }, 'browser DevTools');
  const targets = await fetch(`http://127.0.0.1:${port}/json/list`).then((response) => response.json());
  page = await connectBrowser(targets.find((item) => item.type === 'page').webSocketDebuggerUrl);
  const navigate = (url) => page.command('Page.navigate', { url });
  async function capture(name) {
    for (const width of [1280, 1024]) {
      await page.command('Emulation.setDeviceMetricsOverride', { width, height: 960, deviceScaleFactor: 1, mobile: false });
      assert.ok(await page.evaluate('document.documentElement.scrollWidth <= innerWidth'));
      const { data } = await page.command('Page.captureScreenshot', { format: 'png' });
      await writeFile(join(output, `${name}-${width}.png`), Buffer.from(data, 'base64'));
    }
  }
  await page.command('Page.enable');
  await page.command('Network.enable');
  await page.command('Runtime.enable');
  await outage('postgres', 'postgresql', dbUrl, '/api/images');
  await navigate((withCompose ? healthy : 'http://127.0.0.1:5186') + '/#/library');
  await page.text('The service is temporarily unavailable.');
  await capture('postgresql-unavailable');
  checks.postgresql = { status: 503, catalogUnavailable: true };
  await recover();
  await outage('ipfs', 'ipfs', ipfsUrl, '/api/audit/reports/1?format=raw');
  await navigate((withCompose ? healthy : 'http://127.0.0.1:5187') + auditRoute);
  await page.click('button', 'Verify IPFS Report SHA-256');
  await page.text('Report verification is unavailable. Check RPC and IPFS connectivity.');
  await capture('ipfs-unavailable');
  checks.ipfs = { status: 503, reportUnavailable: true };
  await recover();
  await page.command('Network.setBlockedURLs', { urls: [rpc + '/*'] });
  if (withCompose) {
    await page.command('Page.reload', { ignoreCache: true });
  } else {
    await navigate(healthy + auditRoute);
  }
  await page.text('On-chain audit is unavailable from the active RPC.');
  await capture('browser-rpc-unreachable');
  checks.rpc = { browserTransportBlocked: true, ledgerUnavailable: true };
  await page.command('Network.setBlockedURLs', { urls: [] });
  await page.command('Page.reload', { ignoreCache: true });
  await page.text('Registered on-chain');
  await page.click('button', 'Verify IPFS Report SHA-256');
  await page.text('MATCH');
  assert.equal(await page.evaluate('typeof window.ethereum'), 'undefined');
  await page.click('#connect-wallet');
  await until(() => page.evaluate(`!document.querySelector('#wallet-message').hidden`), 'no wallet message');
  await capture('restored-no-wallet');
  checks.recovery = { rpc: true, ipfsReport: 'MATCH', walletExtensionAbsent: true };
  assert.deepEqual(page.errors, []);
});
