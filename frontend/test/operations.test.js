import assert from 'node:assert/strict';
import test from 'node:test';
import { encodeBytes32String } from 'ethers';
import { analysisChain } from '../src/ml-chain.js';
import { auditReader, auditWindow, filterAudits, modelVersionLabel, reportHashResult, txHref, uniqueLogs } from '../src/audit.js';
import { notificationClient, notificationDetails, notificationPolling } from '../src/notifications.js';
import { cacheExport, cachePlanRequest, cacheTelemetry, planFields, strategyRows } from '../src/pages/cache.js';
import { matchRoute } from '../src/router.js';

test('indexed sale changes retain exact image IDs and describe the ABI boolean', () => {
  const image_id = (2n ** 200n).toString();
  for (const enabled of [true, false]) {
    const entry = notificationDetails({ event_name: 'SaleChanged', image_id, payload: { args: { enabled } } });
    assert.deepEqual(entry, { title: 'Sale settings changed', description: `Image #${image_id}: sale ${enabled ? 'enabled' : 'disabled'}.`,
      href: `#/images/${image_id}` });
  }
});

test('runtime ratios use separate RAM and delivery counters; zero RAM lookups are explicit', () => {
  const ram_cache = { hits: 1, misses: 3, hit_rate: 0.25, used_bytes: 60, capacity_bytes: 100,
    reserved_bytes: 10, available_bytes: 30, entry_count: 2, evictions: 1, capacity_violations: 0 };
  const metrics = Object.fromEntries(cacheTelemetry({ ram_cache }));
  assert.equal(metrics['Cache Hit Rate'], '25%');
  assert.equal(metrics['RAM Occupancy'], '60%');
  assert.equal(metrics['Reserved Bytes'], '10 B');
  assert.equal(cacheTelemetry({ ram_cache: { ...ram_cache, hits: 0, misses: 0 } })[0][1], 'No RAM lookups');
});

test('offline simulation displays byte ratios and modeled latency in the supplied units', () => {
  const [row] = strategyRows({ strategies: [{ display_name: 'LightGBM', hit_rate: .682363, avg_latency_ms: 39.1631,
    prefetch_bytes: 20000, prefetch_bytes_ratio: .046764, evictions: 7, capacity_violations: 0, latency_improvement_vs_lru_pct: 1.072 }] });
  assert.equal(row[1], '68.24%');
  assert.equal(row[2], '39.1631 ms');
  assert.equal(row[3], null);
  assert.equal(row[5], '4.68%');
  assert.equal(row.at(-1), '1.07%');
});

test('JSON and CSV exports preserve the exact Blob returned by the simulation API', async () => {
  for (const format of ['csv', 'json']) {
    const blob = new Blob([format]);
    assert.equal(await cacheExport(async (path, { binary }) => {
      assert.equal(path, `/api/cache/simulation?format=${format}`);
      assert.ok(binary);
      return { blob };
    }, format, new AbortController().signal), blob);
  }
});

test('plan modes respect UTC dates, the configured demonstration window and exact budgets', () => {
  const form = { mode: 'live_runtime', date: '', budget: '0', fullHistory: false };
  assert.deepEqual(cachePlanRequest(form, '2026-12-01'), { mode: 'live_runtime', forecast_date: null,
    explicit_prefetch_budget_bytes: 0, require_full_history: false });
  assert.throws(() => cachePlanRequest({ ...form, date: '2026-12-02' }, '2026-12-01'), /earlier UTC/);
  assert.throws(() => cachePlanRequest({ ...form, mode: 'synthetic_demo', date: '2026-10-12' }), /October/);
  assert.throws(() => cachePlanRequest({ ...form, budget: '4.2' }), /whole/);
  assert.throws(() => cachePlanRequest({ ...form, budget: '9007199254740993' }), /safe integer/);
});

test('planner fallback shows reason category and actual charged bytes without raw exception details', () => {
  const fields = Object.fromEntries(planFields({ fallback_mode: true, fallback_reason: 'ML inference or feature preparation failed: backend detail',
    actual_prefetch_bytes_charged: 15, actual_prefetch_bytes_cached: 3 }));
  assert.equal(fields['Fallback Mode'], 'Reactive LRU');
  assert.equal(fields['Fallback Reason'], 'ML inference or feature preparation failed.');
  assert.equal(fields.Charged, '15 B');
  assert.equal(fields.Cached, '3 B');
});

test('audit pagination, record filtering and deep links preserve full uint256 identifiers', () => {
  const count = 2n ** 200n;
  const first = auditWindow(count);
  assert.equal(first.length, 8);
  assert.equal(first[0], count);
  assert.equal(auditWindow(count, first.at(-1))[0], count - 8n);
  assert.equal(matchRoute(`#/audit?audit=${count}`).auditId, String(count));
  assert.ok(matchRoute(`#/audit?audit=${2n ** 256n}`).missing);
  const record = { auditId: String(count), imageId: count, modelVersion: encodeBytes32String('mock-v1.0') };
  assert.deepEqual(filterAudits([record], { image: `${count}`, model: 'mock-v1.0' }), [record]);
  assert.deepEqual(filterAudits([record], { image: '1', model: record.modelVersion }), []);
});

test('legacy model versions decode only when valid padded text; hashes keep the binary label', () => {
  assert.equal(modelVersionLabel(encodeBytes32String('mock-v1.0')), 'mock-v1.0');
  assert.equal(modelVersionLabel('0x' + 'ab'.repeat(32)), 'SHA-256 / binary model version');
  assert.equal(modelVersionLabel('0x' + '61'.repeat(32)), 'SHA-256 / binary model version');
});

test('event deduplication retains independent contract logs and uses a trusted Sepolia explorer', () => {
  const hash = '0x' + 'f1'.repeat(32);
  const log = { chain: '31337', address: 'image', blockHash: 'block', hash, block: 23, index: 1 };
  const distinct = { ...log, address: 'audit', index: 2 };
  assert.deepEqual(uniqueLogs([log, { ...log }, distinct]), [distinct, log]);
  assert.equal(txHref('31337', hash), null);
  assert.equal(txHref('11155111', 'javascript:alert(1)'), null);
  assert.equal(txHref('11155111', hash), `https://sepolia.etherscan.io/tx/${hash}`);
});

test('report verification hashes exact original bytes, a modified copy and handles unavailable RPC or IPFS', async () => {
  const signal = new AbortController().signal;
  const reportHash = '0x' + 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad';
  const readRecord = () => ({ reportHash });
  assert.equal((await reportHashResult(readRecord, () => new Blob(['abc']), signal)).match, true);
  assert.equal((await reportHashResult(readRecord, () => new Blob(['abd']), signal)).match, false);
  await assert.rejects(reportHashResult(readRecord, () => { throw new Error('IPFS unavailable'); }, signal), /IPFS/);
  await assert.rejects(reportHashResult(() => { throw new Error('RPC unavailable'); }, () => new Blob(), signal), /RPC/);
});

test('notifications use scoped authenticated list, read and read-all endpoints', async () => {
  const calls = [];
  const context = { deployment: { id: 'demo', chainId: '31337' }, signal: new AbortController().signal };
  const client = notificationClient(async (url, options) => {
    calls.push(url);
    assert.equal(options.authenticated, true);
    assert.equal(options.signal, context.signal);
    return { chain_id: 31337, deployment_id: 'demo', unread_count: 2 };
  }, context);
  assert.equal((await client.list(true, 8)).unread_count, 2);
  await client.mark('1');
  await client.mark();
  assert.deepEqual(calls, ['/api/notifications?unread_only=true&limit=8&offset=8', '/api/notifications/1/read', '/api/notifications/read-all']);
  assert.equal(notificationDetails({ event_name: 'AuditPublished', image_id: '9', audit_id: '17' }).href, '#/audit?audit=17');
  await assert.rejects(notificationClient(async () => ({ chain_id: 31337, deployment_id: 'other' }), context).list(false, 0));
});

test('notification requests do not overlap and logout discards the result of the old request', async () => {
  const pending = Promise.withResolvers();
  const scope = new AbortController();
  let calls = 0;
  let messages = 0;
  const poll = notificationPolling({ client: { list: () => { calls++; return pending.promise; } }, signal: scope.signal,
    query: () => ({ unread: false, offset: 0 }), onData: () => messages++, onError: () => messages++ });
  const first = poll.refresh();
  await poll.refresh();
  assert.equal(calls, 1);
  scope.abort();
  pending.resolve({ unread_count: 9 });
  await first;
  assert.equal(messages, 0);
});

test('audit and forecast reads reject a different RPC and honour cancellation before querying', async () => {
  const contracts = ['CacheAuditRegistry', 'ImageRegistry'].map((name) => ({
    name, abi: [], address: '0x' + '11'.repeat(20),
  }));
  const deployment = { chainId: '11155111', contracts };
  let calls = 0;
  const wallet = { provider: { async getNetwork() { calls++; return { chainId: 31337n }; } } };
  const audit = auditReader(deployment, wallet);
  const forecast = analysisChain(deployment, wallet);
  const controller = new AbortController();
  await assert.rejects(audit.summary(controller.signal), /Active RPC is unavailable/);
  await assert.rejects(forecast.registeredImages(controller.signal), /Wrong RPC network/);
  controller.abort();
  await assert.rejects(audit.summary(controller.signal), { name: 'AbortError' });
  await assert.rejects(forecast.registeredImages(controller.signal), { name: 'AbortError' });
  assert.equal(calls, 2);
});
