import assert from 'node:assert/strict';
import test from 'node:test';
import { amount, cacheDecision, ensureScope, forecastMetrics, forecastRequest, imageId, knownModels, requireOperator, shapData, utcPeriod } from '../src/ml.js';
import { matchesAudit, sameForecast } from '../src/ml-chain.js';
import { auditRequest, exactForecast, latestImageForecast, oracleJobs, oracleStatus } from '../src/forecast-api.js';
import { storagePresence } from '../src/pages/overview-metrics.js';

const large = ((1n << 256n) - 1n).toString();
const hash = '1b'.repeat(32);
const inputHash = '2a'.repeat(32);
const reportHash = 'de'.repeat(32);
const address = '0x' + '12'.repeat(20);
const deployment = { id: 'test-scope', chainId: '31337' };
const context = (options = {}) => ({ address, operator: true, deployment, isAuthorized: () => true,
  signal: new AbortController().signal, ...options });
const scoped = { deployment_id: deployment.id, chain_id: 31337 };
const forecast = { image_id: large, forecast_id: '9007199254740993', should_cache: false, persisted: true,
  model_version: 'lgbm_11', model_sha256: hash, mode: 'live_runtime', forecast_date: '2026-11-30',
  period_start: '2026-11-30T00:00:00Z', period_end: '2026-12-01T00:00:00Z', predicted_count: 1.005 };
const job = { ...scoped, forecast_id: forecast.forecast_id, image_id: large, model_sha256: hash, input_data_hash: inputHash,
  report_hash: reportHash, report_uri: 'ipfs://report', status: 'confirmed', audit_id: large };

test('model comparison uses evaluated methods, binds TEST metrics by version and hash, and preserves missing values', () => {
  const production = { model_id: 'lightgbm', model_sha256: hash, config_id: forecast.model_version, test_picp_pct: 93.621429 };
  const models = { models: [{ model_id: 'custom' }, production, { model_id: 'baseline_persistence', artifact_size_bytes: null },
    { model_id: 'random_forest' }, { model_id: 'poisson' }] };
  assert.deepEqual(knownModels(models).map((model) => model.model_id), ['baseline_persistence', 'poisson', 'random_forest', 'lightgbm']);
  assert.equal(forecastMetrics(models, forecast), production);
  assert.equal(forecastMetrics(models, { ...forecast, model_sha256: reportHash }), undefined);
  assert.equal(amount(null), 'Unavailable');
  assert.equal(amount(0), '0');
  assert.equal(amount(0.000000003, 6), '3.000e-9');
});

test('forecast intervals use UTC midnight boundaries and cache decisions distinguish null and false', () => {
  assert.deepEqual(utcPeriod({ ...forecast, period_start: '2026-11-30T02:00:00+02:00' }),
    { start: '2026-11-30T00:00:00Z', end: '2026-12-01T00:00:00Z' });
  assert.equal(utcPeriod({ ...forecast, period_end: '2026-12-01T03:00:00Z' }), null);
  assert.equal(utcPeriod({ ...forecast, forecast_date: '2026-02-30' }), null);
  assert.equal(utcPeriod({ ...forecast, forecast_date: null }), null);
  assert.equal(cacheDecision(null), 'Not evaluated');
  assert.equal(cacheDecision(false), 'No cache');
  assert.equal(cacheDecision(true), 'Cache');
});

test('saved forecast requests preserve uint256 and separate date and mapping rules by mode', () => {
  assert.equal(imageId(large), large);
  assert.throws(() => imageId(BigInt(large) + 1n), /uint256/);
  assert.deepEqual(forecastRequest('live_runtime', { image_id: large, dataset_image_id: '45' }),
    { mode: 'live_runtime', image_id: large });
  assert.throws(() => forecastRequest('live_runtime', { image_id: '1', forecast_date: '2026-12-01' }, '2026-11-30'), /earlier/);
  for (const date of ['2026-10-05', '2026-10-11']) {
    assert.deepEqual(forecastRequest('synthetic_demo', { image_id: large, dataset_image_id: 783, forecast_date: date }),
      { image_id: large, mode: 'synthetic_demo', dataset_image_id: 783, forecast_date: date });
  }
  assert.equal(forecastRequest('synthetic_demo', { image_id: '1', forecast_date: '2026-10-05' }).dataset_image_id, undefined);
  assert.throws(() => forecastRequest('synthetic_demo', { image_id: '1', forecast_date: '2026-10-12' }), /VAL_SELECT/);
  assert.throws(() => forecastRequest('synthetic_demo', { image_id: '1', dataset_image_id: 1001, forecast_date: '2026-10-05' }), /1 to 1000/);
});

test('ad hoc accepts the exact five features and rejects invalid lags, weekday and non-finite values', () => {
  const vector = { lag1: '2', lag2: '0', lag7: 14, mean7: 3.4, weekday: '6', image_id: large };
  assert.deepEqual(forecastRequest('adhoc_validation', vector), { features: { lag1: 2, lag2: 0, lag7: 14, mean7: 3.4, weekday: 6 } });
  for (const [key, bad] of [['lag1', -1], ['lag2', 0.5], ['weekday', 9], ['mean7', Infinity], ['lag7', '']]) {
    assert.throws(() => forecastRequest('adhoc_validation', { ...vector, [key]: bad }), new RegExp(key));
  }
});

test('SHAP keeps tiny, zero and signed values and reconstructs the negative raw estimate before clipping', () => {
  const shap_contributions = ['lag1', 'lag2', 'lag7', 'mean7', 'weekday']
    .map((feature, i) => ({ feature, value: i, shap_value: [0.4, -0.8, 0, 0.000000003, -0.2][i] }));
  const result = shapData({ base_value: 0.3, raw_prediction: -0.299999997, clipped_to_zero: true, predicted_count: 0, shap_contributions });
  assert.deepEqual(result.rows.map((row) => row.shap_value), shap_contributions.map((row) => row.shap_value));
  assert.ok(result.error < 1e-12 && result.reconstructed < 0);
  assert.equal(shapData({ base_value: 0.3, raw_prediction: 0, shap_contributions: [] }), null);
});

test('operator actions require a current Operator profile matching account and network', async () => {
  let calls = 0;
  const api = async () => { calls += 1; return { ...scoped, address, roles: ['user', 'operator'] }; };
  await assert.rejects(requireOperator(api, context({ operator: false })), /Operator/);
  assert.equal(calls, 0);
  await requireOperator(api, context());
  await assert.rejects(requireOperator(async () => ({ ...scoped, address, roles: ['user'] }), context()), /Operator access/);
  await assert.rejects(requireOperator(async () => ({ ...scoped, address, roles: ['operator'], chain_id: 1 }), context()), /deployment changed/);
  assert.throws(() => ensureScope({ ...scoped, deployment_id: 'other' }, context()), /deployment changed/);
});

test('latest detail for the same image cannot replace an earlier selected forecast', async () => {
  const requests = [];
  const other = { ...forecast, forecast_id: '14' };
  const selected = await exactForecast(async (path) => {
    requests.push(path);
    return path.includes('/predictions?') ? { ...scoped, items: [other, forecast] } : other;
  }, forecast, context());
  assert.equal(selected.forecast_id, forecast.forecast_id);
  assert.equal(requests.length, 2);
  assert.ok(requests[0].includes(large));
});

test('image forecast detail cannot be displayed without the matching scoped list row', async () => {
  const read = (page) => (path) => path.includes('/predictions?') ? page : forecast;
  assert.equal(await latestImageForecast(read({ ...scoped, items: [forecast] }), large, 'live_runtime', context()), forecast);
  await assert.rejects(latestImageForecast(read({ ...scoped, chain_id: 1, items: [forecast] }), large, '', context()), /deployment changed/);
  await assert.rejects(latestImageForecast(read({ ...scoped, items: [{ ...forecast, forecast_id: '14' }] }), large, '', context()),
    /saved forecast changed/);
});

test('Oracle distinguishes lifecycle states and joins only the exact scoped forecast, image and model', async () => {
  for (const status of ['pending', 'prepared', 'submitted', 'confirmed', 'failed_permanent', 'blocked_paused']) {
    const rows = await oracleJobs(async (url, options) => {
      assert.ok(url.includes('image_id=' + large));
      assert.ok(options.authenticated);
      return { ...scoped, items: [{ ...job, forecast_id: '14', status: 'confirmed' }, { ...job, status }] };
    }, [forecast], context());
    assert.equal(rows.get(forecast.forecast_id).status, status);
    assert.ok(oracleStatus[status]);
  }
  assert.equal(sameForecast({ ...job, model_sha256: reportHash }, forecast), false);
});

test('Oracle publication binds the original forecast ID and requires a recorded decision', () => {
  assert.deepEqual(auditRequest(forecast), { image_id: large, existing_forecast_id: forecast.forecast_id,
    mode: 'live_runtime', should_cache: false, forecast_date: forecast.forecast_date, process_immediately: true });
  assert.throws(() => auditRequest({ ...forecast, should_cache: null }), /recorded cache decision/);
  assert.throws(() => auditRequest({ ...forecast, persisted: false, mode: 'adhoc_validation' }), /saved forecast/);
});

test('an on-chain record confirms job, model, report, dates, decision and scaled prediction together', () => {
  const period = utcPeriod(forecast);
  const record = { imageId: BigInt(large), modelVersion: '0x' + hash, reportHash: '0x' + reportHash,
    inputDataHash: '0x' + inputHash, reportURI: job.report_uri, shouldCache: false,
    periodStart: BigInt(Date.parse(period.start) / 1000), periodEnd: BigInt(Date.parse(period.end) / 1000), predictedRequestsScaled: 101n };
  assert.equal(matchesAudit(record, job, forecast), true);
  assert.equal(matchesAudit(record, { ...job, forecast_id: '14' }, forecast), false);
  assert.equal(matchesAudit(record, { ...job, status: 'submitted' }, forecast), false);
  for (const [field, value] of [['modelVersion', reportHash], ['shouldCache', true], ['predictedRequestsScaled', 104n], ['periodEnd', 12n]]) {
    assert.equal(matchesAudit({ ...record, [field]: value }, job, forecast), false);
  }
});

test('wallet or network changes discard a pending Oracle polling response', async () => {
  const controller = new AbortController();
  const reply = Promise.withResolvers();
  const pending = oracleJobs(() => reply.promise, [forecast], context({ signal: controller.signal }));
  controller.abort();
  reply.resolve({ ...scoped, items: [job] });
  await assert.rejects(pending, { name: 'AbortError' });
});

test('Storage Layer Presence counts overlapping membership and unknown states separately', () => {
  const layers = storagePresence([
    { in_ipfs: true, in_cold_storage: true, in_ram_cache: true },
    { in_ipfs: null, in_cold_storage: true, in_ram_cache: false },
  ]);
  assert.deepEqual(layers.map(({ confirmed, unknown }) => [confirmed, unknown]), [[1, 1], [2, 0], [1, 0]]);
});
