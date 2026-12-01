import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { Interface } from 'ethers';
import { amount } from '../src/ml.js';
import { connectBrowser, until } from './live-browser.js';

const API = 'http://127.0.0.1:8111';
const WEB = 'http://127.0.0.1:5181';
const RPC = 'http://127.0.0.1:8556';
const DEPLOYMENT = process.env.LAB3_10C_DEPLOYMENT ?? 'localhost-frontend-lab3-10c';
const programFiles = process.env['ProgramFiles(x86)'];
const browserPath = process.env.LAB3_BROWSER_EXECUTABLE ??
  (programFiles ? join(programFiles, 'Microsoft', 'Edge', 'Application', 'msedge.exe') : 'msedge');
const repository = new URL('../../', import.meta.url);
const evidenceRoot = fileURLToPath(new URL('runtime/frontend/lab3-10c/evidence/', repository));

async function rpc(method, params = []) {
  const response = await fetch(RPC, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ jsonrpc: '2.0', method, params, id: 1 }),
  });
  const data = await response.json();
  assert.equal(data.error, undefined);
  return data.result;
}

async function json(path, base = API) {
  const response = await fetch(base + path);
  assert.equal(response.status, 200, path);
  return response.json();
}

async function token(address, base = API) {
  const n = await json('/api/auth/nonce?address=' + address, base);
  const signature = await rpc('personal_sign', ['0x' + Buffer.from(n.message).toString('hex'), address]);
  const response = await fetch(base + '/api/auth/verify', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ address, nonce: n.nonce, signature }),
  });
  assert.equal(response.status, 200);
  return (await response.json()).access_token;
}

function post(path, credential, payload, base = API) {
  return fetch(base + path, { method: 'POST', headers: {
    Authorization: 'Bearer ' + credential, 'Content-Type': 'application/json',
  }, body: JSON.stringify(payload) });
}

function adapter() {
  let index = 3;
  let id = 0;
  const listeners = new Map();
  async function rpc(method, params = []) {
    const response = await fetch('http://127.0.0.1:8556', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', method, params, id: ++id }),
    });
    const { result, error } = await response.json();
    if (error) throw Object.assign(new Error(error.message), { code: error.code });
    return result;
  }
  window.ethereum = {
    async request({ method, params }) {
      if (method === 'eth_accounts' || method === 'eth_requestAccounts') return [(await rpc('eth_accounts'))[index]];
      if (method === 'eth_sendTransaction' || method === 'eth_sendRawTransaction') throw new Error('Oracle must sign server-side');
      return rpc(method, params);
    },
    on(event, fn) {
      if (!listeners.has(event)) listeners.set(event, new Set());
      listeners.get(event).add(fn);
    },
    removeListener(event, fn) { listeners.get(event)?.delete(fn); },
  };
  window.testWallet = {
    async select(value) {
      index = value;
      const selected = [(await rpc('eth_accounts'))[index]];
      for (const fn of listeners.get('accountsChanged') ?? []) fn(selected);
    },
  };
}

test('LAB3-10C real browser forecasts, TreeSHAP, exact Oracle publication and model comparison', { timeout: 160_000 }, async (t) => {
  const health = await json('/api/health');
  assert.equal(health.deployment_id, DEPLOYMENT);
  assert.equal(health.status, 'healthy');
  assert.equal(await rpc('eth_chainId'), '0x7a69');
  const accounts = await rpc('eth_accounts');
  const models = await json('/api/ml/models');
  const images = await json('/api/images?limit=25');
  assert.ok(images.items.length >= 2, 'isolated seeded images required');
  const image = images.items.find((item) => item.image_id === '1' && item.title === 'Demo Ocean');
  assert.ok(image, 'mapped synthetic fixture on image #1 is required');
  const operator = await token(accounts[3]);
  const ordinary = await token(accounts[5]);

  await mkdir(evidenceRoot, { recursive: true });
  const output = await mkdtemp(join(evidenceRoot, 'run-'));
  const profile = await mkdtemp(join(tmpdir(), 'hybrid-ml-browser-'));
  const browser = spawn(browserPath, [
    '--headless=new', '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
    '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1', '--window-size=1280,960',
    '--user-data-dir=' + profile, 'about:blank',
  ], { windowsHide: true, stdio: 'ignore' });
  let page;
  t.after(async () => {
    try { await page?.command('Browser.close'); } catch {}
    page?.close();
    if (browser.exitCode === null) browser.kill();
    if (dirname(resolve(profile)) === resolve(tmpdir()) && basename(profile).startsWith('hybrid-ml-browser-')) {
      await rm(profile, { recursive: true, force: true, maxRetries: 7, retryDelay: 150 });
    }
  });
  const port = await until(async () => {
    try { return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]; }
    catch { return null; }
  }, 'browser DevTools');
  const targets = await fetch(`http://127.0.0.1:${port}/json/list`).then((response) => response.json());
  page = await connectBrowser(targets.find((target) => target.type === 'page').webSocketDebuggerUrl);
  const steps = [];
  t.after(async () => {
    await writeFile(join(output, 'evidence.json'), JSON.stringify({
      deployment: DEPLOYMENT, chainId: '31337', browser: 'Chromium headless / live Hardhat EIP-1193 adapter',
      passed: steps.length, steps, imageContentRequests: page.requests.filter((request) => request.url.endsWith('/content')).length,
    }, null, 2));
  });
  console.log('Browser evidence: ' + output);
  const record = (name, data = {}) => steps.push({ name, ...data });
  const go = (path) => page.evaluate(`window.location.hash = '#' + ${JSON.stringify(path)}`);
  async function picture(name, selector) {
    for (const width of [1280, 1024]) {
      await page.command('Emulation.setDeviceMetricsOverride', { width, height: 960, mobile: false, deviceScaleFactor: 1 });
      await page.evaluate(selector ? `document.querySelector(${JSON.stringify(selector)})?.scrollIntoView({ block: 'start' })` : 'window.scrollTo(0,0)');
      const dimensions = await page.evaluate('({ width: innerWidth, content: document.documentElement.scrollWidth })');
      assert.ok(dimensions.content <= dimensions.width, name + ' overflows at ' + width + ': ' + JSON.stringify(dimensions));
      const { data } = await page.command('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
      await writeFile(join(output, `${name}-${width}.png`), Buffer.from(data, 'base64'));
    }
  }
  async function sign(role) {
    await page.click('#sign-in');
    await until(() => page.evaluate(`Array.from(document.querySelectorAll('#profile-roles .role-tag')).some(x => x.textContent === '${role}')`),
      'signed role ' + role);
  }
  async function change(selector, value) {
    await page.fill(selector, value);
    await page.evaluate(`document.querySelector(${JSON.stringify(selector)}).dispatchEvent(new Event('change', { bubbles: true }))`);
  }
  async function assertShap(forecast) {
    const expected = ['lag1', 'lag2', 'lag7', 'mean7', 'weekday'].map((feature) => {
      const row = forecast.shap_contributions.find((item) => item.feature === feature);
      assert.equal(row.value, forecast.features[feature]);
      return [feature, amount(row.value, 6), (row.shap_value > 0 ? '+' : '') + amount(row.shap_value, 6)];
    });
    const actual = await page.evaluate(`Array.from(document.querySelectorAll('table[aria-label="SHAP feature values"] tbody tr'),
      row => Array.from(row.cells, cell => cell.textContent))`);
    assert.deepEqual(actual, expected);
    assert.ok(Math.abs(forecast.base_value + forecast.shap_contributions.reduce((sum, item) => sum + item.shap_value, 0) -
      forecast.raw_prediction) < 0.00001);
  }

  await page.command('Page.enable');
  await page.command('Runtime.enable');
  await page.command('Network.enable');
  await page.command('Page.addScriptToEvaluateOnNewDocument', { source: '(' + adapter.toString() + ')()' });
  await page.command('Page.navigate', { url: WEB + '/#/overview' });
  await page.text('Total Registered Images');
  await page.text('Download Source Breakdown');
  const cache = await json('/api/cache/analytics');
  await page.text('Daily user downloads');
  if (cache.daily_user_downloads?.length) await until(() => page.evaluate(
    `Boolean(document.querySelector('[aria-label="Successful deliveries by UTC day"]'))`), 'UTC daily downloads chart');
  const kpi = (label) => page.evaluate(`Array.from(document.querySelectorAll('dt')).find(el => el.textContent === ${JSON.stringify(label)})?.nextElementSibling.textContent`);
  assert.equal(await kpi('Total Registered Images'), String(images.items.length));
  assert.equal(await kpi('Total User Downloads'), amount(cache.successful_user_requests));
  assert.equal(await kpi('Images in RAM Cache'), amount(cache.ram_cache.entry_count));
  await picture('overview');
  await picture('overview-runtime', '#page > .ml-workspace');
  record('real_runtime_overview', { images: images.items.length, successfulDownloads: cache.successful_user_requests });

  await go('/models');
  for (const name of ['Persistence / lag1', 'Poisson Regression', 'Random Forest', 'LightGBM']) await page.text(name);
  const rows = await page.evaluate('document.querySelectorAll(\'table[aria-label="TEST model metrics and latency"] tbody tr\').length');
  assert.equal(rows, models.models.length);
  const production = models.models.find((row) => row.is_selected_production);
  assert.equal(production.config_id, 'lgbm_11');
  await page.text(amount(production.test_mae));
  await page.text('95% CI');
  await picture('model-comparison');
  record('four_verified_models', { count: rows, testMae: production.test_mae, testMaeImprovement: production.test_mae_improvement_vs_baseline_pct });

  await sign('Operator');
  await go('/predictions');
  await page.click('button', 'Run Forecast');
  await page.fill('form.form-stack input[name="image_id"]', image.image_id);
  await page.click('button', 'Generate Forecast');
  await page.text('Saved forecast #');
  await page.text('Individual TreeSHAP');
  const live = await json('/api/ml/predictions/' + image.image_id + '?mode=live_runtime');
  await page.text('Forecast #' + live.forecast_id);
  record('operator_saved_live_forecast', { forecastId: live.forecast_id, imageId: live.image_id });
  assert.deepEqual(Object.keys(live.features).sort(), ['lag1','lag2','lag7','mean7','weekday'].sort());
  record('five_actual_features', { features: live.features, source: live.feature_source });
  assert.equal(live.nominal_coverage, 0.8);
  assert.equal(Date.parse(live.period_end) - Date.parse(live.period_start), 86_400_000);
  await page.text('Nominal interval coverage');
  await page.text('80%');
  await page.text('UTC starts (inclusive)');
  record('nominal_interval_and_utc_day', { start: live.period_start, end: live.period_end, coverage: live.nominal_coverage });
  await assertShap(live);
  await picture('predictions-shap', '.ml-forecast-details');
  record('individual_shap_matches_api');

  await go('/images/' + image.image_id + '?tab=predictions');
  await page.text('Image forecasts');
  await page.text('Individual TreeSHAP');
  await assertShap(live);
  await picture('image-predictions', '.ml-forecast-details');
  record('same_shap_in_image_details');

  await go('/predictions');
  await page.click('button', 'Run Forecast');
  await change('form.form-stack select[name="mode"]', 'synthetic_demo');
  await page.fill('form.form-stack input[name="image_id"]', image.image_id);
  await page.fill('form.form-stack input[name="forecast_date"]', '2026-10-05');
  await page.fill('form.form-stack input[name="dataset_image_id"]', '783');
  await page.click('button', 'Generate Forecast');
  await page.text('2026-10-05T00:00:00Z');
  const synthetic = await json('/api/ml/predictions/' + image.image_id + '?mode=synthetic_demo&forecast_date=2026-10-05');
  assert.notEqual(synthetic.forecast_id, live.forecast_id);
  assert.equal(synthetic.dataset_image_id, 783);
  assert.equal(synthetic.forecast_date, '2026-10-05');
  await assertShap(synthetic);
  await picture('synthetic-demo', '.ml-forecast-details');
  record('synthetic_demo_isolated', { forecastId: synthetic.forecast_id, date: synthetic.forecast_date, datasetImageId: synthetic.dataset_image_id });

  await change('form.form-stack select[name="mode"]', 'adhoc_validation');
  const valid = { lag1: 2, lag2: 4, lag7: 8, mean7: 4.5, weekday: 2 };
  for (const [name, value] of Object.entries(valid)) await page.fill('form.form-stack input[name="' + name + '"]', String(value));
  for (const [name, value, message] of [['lag1', '-1', 'lag1 must be'], ['weekday', '9', 'weekday must be']]) {
    await page.fill('form.form-stack input[name="' + name + '"]', value);
    await page.click('button', 'Generate Forecast');
    await page.text(message);
    assert.equal((await post('/api/ml/predict', operator, { features: { ...valid, [name]: Number(value) } })).status, 422);
    await page.fill('form.form-stack input[name="' + name + '"]', String(valid[name]));
  }
  await page.click('button', 'Generate Forecast');
  await page.text('Validation only. This result has no image, UTC period, or audit.');
  assert.equal(await page.evaluate('Boolean(document.querySelector(".ml-oracle-state"))'), false);
  record('invalid_feature_vectors_and_ad_hoc_isolation', { rejectedStatuses: [422, 422] });

  await page.evaluate('window.testWallet.select(5)');
  await sign('User');
  assert.equal(await page.evaluate('Array.from(document.querySelectorAll("button")).some(x => x.textContent === "Run Forecast")'), false);
  const noRole = await post('/api/ml/predict', ordinary, { image_id: image.image_id, mode: 'live_runtime' });
  assert.equal(noRole.status, 403);
  record('user_blocked', { predictStatus: noRole.status });

  await page.evaluate('window.testWallet.select(3)');
  await sign('Operator');
  await page.click('button', 'View forecast #' + live.forecast_id);
  await page.text('Oracle publication');
  const shouldPlan = await page.evaluate('Array.from(document.querySelectorAll("button")).some(x => x.textContent === "Run Cache Planner" && !x.hidden)');
  if (shouldPlan) {
    await page.click('.ml-oracle-state + label input');
    await page.click('button', 'Run Cache Planner');
    await page.text('This decision was recorded by Cache Planner.');
  }
  const decided = await json('/api/ml/predictions/' + image.image_id + '?mode=live_runtime');
  assert.equal(decided.forecast_id, live.forecast_id);
  assert.equal(typeof decided.should_cache, 'boolean');
  const publication = await until(() => page.evaluate(`(() => {
    if (document.querySelector(".ml-oracle-state")?.innerText.includes("Confirmed on-chain")) return "confirmed";
    const button = Array.from(document.querySelectorAll("button")).find(node => node.textContent === "Publish Audit");
    return button && !button.disabled ? "ready" : null;
  })()`), 'confirmed or ready Oracle publication');
  if (publication === 'ready') await page.click('button', 'Publish Audit');
  await page.text('Confirmed on-chain');
  const jobs = await fetch(API + '/api/oracle/jobs?image_id=' + image.image_id, {
    headers: { Authorization: 'Bearer ' + operator },
  });
  assert.equal(jobs.status, 200);
  const job = (await jobs.json()).items.find((item) => item.forecast_id === live.forecast_id);
  assert.equal(job.status, 'confirmed');
  record('oracle_published_exact_forecast', { forecastId: job.forecast_id, jobId: job.job_id,
    decision: decided.should_cache, publicationRequested: publication === 'ready' });

  const contract = health.components.ethereum_rpc.contracts.CacheAuditRegistry;
  const artifact = new URL('contracts/artifacts/contracts/CacheAuditRegistry.sol/CacheAuditRegistry.json', repository);
  const iface = new Interface(JSON.parse(await readFile(artifact, 'utf8')).abi);
  const rawAudit = await rpc('eth_call', [{ to: contract, data: iface.encodeFunctionData('getAudit', [job.audit_id]) }, 'latest']);
  const [recorded] = iface.decodeFunctionResult('getAudit', rawAudit);
  assert.equal(recorded.imageId.toString(), live.image_id);
  assert.equal(recorded.modelVersion, '0x' + live.model_sha256);
  assert.equal(recorded.shouldCache, decided.should_cache);
  const receipt = await rpc('eth_getTransactionReceipt', [job.tx_hash]);
  assert.equal(receipt.status, '0x1');
  assert.ok(receipt.logs.filter((log) => log.address.toLowerCase() === contract.toLowerCase()).some((log) => {
    const event = iface.parseLog(log);
    return event?.name === 'AuditPublished' && event.args.auditId.toString() === job.audit_id;
  }));
  await page.text(job.tx_hash);
  await picture('oracle-confirmation', '.ml-oracle-state');
  record('audit_record_and_receipt_verified', { auditId: job.audit_id, txHash: job.tx_hash });
  await go('/models');
  await page.text('Registered on-chain');
  await go('/predictions');
  await page.click('button', 'View forecast #' + live.forecast_id);
  await page.text('Confirmed on-chain');
  await page.text(job.tx_hash);
  record('publication_survives_reopening');

  const degradedApi = 'http://127.0.0.1:8112';
  assert.equal((await fetch(degradedApi + '/api/ml/models')).status, 503);
  await page.command('Page.navigate', { url: 'http://127.0.0.1:5182/#/models' });
  await page.text('The model or a required service is temporarily unavailable.');
  await picture('unavailable-model');
  assert.equal(page.requests.filter((request) => request.url.endsWith('/content')).length, 0);
  assert.deepEqual(page.errors, []);
  record('actual_model_unavailability', { status: 503, contentRequests: 0 });
  assert.equal(steps.length, 14);
});
