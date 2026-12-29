import { STORAGE_SOURCES } from '../integrity.js';
import { amount, demoRange, ensureScope, mlError, requireOperator, utcToday, validDate } from '../ml.js';
import { barChart, dataGrid, mlTable, panel } from '../ml-ui.js';
import { actionButton, element, field, imageNotice, modal, pageHeading } from '../ui.js';

const inBytes = (value) => Number.isFinite(value) ? `${amount(value, 0)} B` : null;
const inPercent = (fraction) => Number.isFinite(fraction) ? `${amount(fraction * 100, 2)}%` : null;
const latency = (value) => Number.isFinite(value) ? `${amount(value, 4)} ms` : null;
const SIMULATION = '/api/cache/simulation';
const LATENCY_TARGET = 15;

export function cachePlanRequest({ mode, date, budget, fullHistory }, today = utcToday()) {
  if (!['live_runtime', 'synthetic_demo'].includes(mode)) throw new Error('Select a supported plan mode.');
  if (date && !validDate(date)) throw new Error('Enter a valid UTC forecast date.');
  if (mode === 'synthetic_demo' && (!date || date < demoRange.min || date > demoRange.max)) {
    throw new Error('Select a synthetic forecast date from October 5–11, 2026 UTC.');
  }
  if (mode === 'live_runtime' && date > today) throw new Error('Choose today or an earlier UTC date.');
  if (budget && (!/^\d+$/.test(budget) || !Number.isSafeInteger(Number(budget)))) {
    throw new Error('Enter a whole, non-negative byte budget within the safe integer range.');
  }
  return { mode, forecast_date: date || null, explicit_prefetch_budget_bytes: budget ? Number(budget) : null,
    require_full_history: fullHistory };
}

export async function cacheExport(api, format, signal) {
  if (!['csv', 'json'].includes(format)) throw new Error('Unsupported simulation export');
  const { blob } = await api(`${SIMULATION}?format=${format}`, { binary: true, signal });
  return blob;
}

export function cacheTelemetry(data) {
  const ram = data.ram_cache;
  return [
    ['Cache Hit Rate', ram.hits + ram.misses > 0 ? inPercent(ram.hit_rate) : 'No RAM lookups'],
    ['RAM Occupancy', ram.capacity_bytes ? inPercent(ram.used_bytes / ram.capacity_bytes) : null],
    ['Used Bytes', inBytes(ram.used_bytes)], ['Reserved Bytes', inBytes(ram.reserved_bytes)],
    ['Available Bytes', inBytes(ram.available_bytes)], ['Capacity', inBytes(ram.capacity_bytes)],
    ['Cached Images Count', amount(ram.entry_count, 0)], ['Evictions Count', amount(ram.evictions, 0)],
    ['Capacity Violations', amount(ram.capacity_violations, 0)],
  ];
}

function drawRuntime(data) {
  const ram = panel('RAM cache telemetry', 'Counters and encrypted bytes from the running FastAPI process. Occupancy is used bytes ÷ capacity.');
  ram.append(dataGrid(cacheTelemetry(data)));
  if (data.ram_cache.capacity_bytes > 0) {
    const progress = element('progress', 'cache-occupancy');
    progress.max = data.ram_cache.capacity_bytes;
    progress.value = data.ram_cache.used_bytes;
    progress.setAttribute('aria-label', 'RAM bytes occupied');
    ram.append(progress);
  }
  const access = panel('Delivery telemetry', 'PostgreSQL access log for this deployment. Prefetch traffic ratio compares transferred prefetch bytes with successful user delivery bytes.');
  access.append(dataGrid([
    ['Successful User Downloads', amount(data.successful_user_requests, 0)],
    ['Denied Requests', amount(data.denied_user_requests, 0)], ['Errors', amount(data.error_user_requests, 0)],
    ['User Delivery Bytes', inBytes(data.user_served_bytes)], ['Prefetch Requests', amount(data.prefetch_requests, 0)],
    ['Prefetch Bytes', inBytes(data.prefetch_bytes_served)],
    ['Prefetch Traffic Ratio', data.user_served_bytes > 0 ? inPercent(data.actual_prefetch_ratio) : 'No user delivery bytes'],
  ]));
  const sources = panel('Successful deliveries by source');
  const sourceRows = Object.entries(STORAGE_SOURCES).map(([key, name]) => ({ name, value: data.delivery_sources[key]?.requests }));
  sources.append(data.successful_user_requests ? barChart(sourceRows, 'Successful user deliveries by source') : imageNotice('No successful deliveries recorded.'));
  const resident = panel('Cached images', 'Least recently used first. This snapshot contains ready entries for the active deployment.');
  if (data.cached_image_ids_lru?.length) {
    const list = element('ol', 'cache-lru');
    for (const id of data.cached_image_ids_lru) {
      const li = element('li');
      const link = element('a', '', `Image #${id}`);
      link.href = `#/images/${id}`;
      li.append(link);
      list.append(li);
    }
    resident.append(list);
  } else resident.append(imageNotice(Array.isArray(data.cached_image_ids_lru) ? 'No ready entries in RAM.' : 'LRU snapshot is unavailable.'));
  const pair = element('div', 'ml-two');
  pair.append(sources, resident);
  return [ram, access, pair];
}

export function strategyRows(simulation) {
  return (simulation.strategies ?? []).map((entry) => [entry.display_name, inPercent(entry.hit_rate),
    latency(entry.avg_latency_ms), latency(entry.p95_latency_ms), inBytes(entry.prefetch_bytes), inPercent(entry.prefetch_bytes_ratio),
    amount(entry.evictions, 0), amount(entry.capacity_violations, 0), `${amount(entry.latency_improvement_vs_lru_pct, 2)}%`]);
}

function drawSimulation(data) {
  const result = [];
  const chosen = data.strategies.find((item) => item.strategy_id === 'lightgbm');
  if (chosen) result.push(imageNotice(`LightGBM latency improvement: ${amount(chosen.latency_improvement_vs_lru_pct, 2)}%. Target: ${LATENCY_TARGET}%. ${chosen.nfr03_latency_pass ? 'Target met.' : 'Target missed.'}`));
  const graphs = element('div', 'ml-two');
  for (const [title, read] of [['Hit rate (%)', (item) => item.hit_rate * 100], ['Mean modeled latency (ms)', (item) => item.avg_latency_ms]]) {
    const chart = panel(title);
    chart.append(barChart(data.strategies.map((item) => ({ name: item.display_name, value: read(item), selected: item === chosen })), title));
    graphs.append(chart);
  }
  return [...result, graphs, mlTable(['Strategy', 'Hit Rate', 'Mean Latency', 'p95 Latency', 'Prefetch Bytes', 'Prefetch Ratio', 'Evictions',
    'Capacity Violations', 'Latency Gain'], strategyRows(data), 'Offline strategies')];
}

export function planFields(result) {
  const reason = result.fallback_reason?.startsWith('ML inference or feature preparation failed:') ?
    'ML inference or feature preparation failed.' : 'Verified model unavailable or invalid.';
  return [['Plan ID', result.plan_id], ['Status', result.status], ['Forecast UTC Date', result.forecast_date], ['Model SHA-256', result.model_sha256],
    ['Mode', result.mode], ['Fallback Mode', result.fallback_mode ? 'Reactive LRU' : 'Predictive prefetch'],
    ['Fallback Reason', result.fallback_mode ? reason : 'No fallback'],
    ['Capacity', inBytes(result.capacity_bytes)], ['Daily Budget', inBytes(result.daily_budget_cap_bytes)],
    ['Previously Consumed', inBytes(result.daily_budget_previously_consumed_bytes)], ['Planned Prefetch', inBytes(result.planned_prefetch_budget_bytes)],
    ['Transferred', inBytes(result.actual_prefetch_bytes_transferred)], ['Cached', inBytes(result.actual_prefetch_bytes_cached)],
    ['Charged', inBytes(result.actual_prefetch_bytes_charged)], ['Budget Source', result.budget_source]];
}

export function mountCache(container, { api, context }) {
  const { signal } = context;
  const heading = pageHeading('Cache Analytics', 'Inspect encrypted RAM entries, live deliveries and offline cache strategy results.');
  const refresh = actionButton('Refresh telemetry');
  const runtime = element('div', 'ml-workspace');
  const simulation = panel('Offline Simulation', 'Frozen synthetic TEST traffic and modeled latencies. Prefetch ratio uses encrypted bytes.');
  const controls = element('div', 'image-toolbar');
  const output = element('div', 'ml-workspace');
  const workspace = element('div', 'ml-workspace');
  simulation.append(controls, output);
  container.replaceChildren(heading, refresh, workspace);
  workspace.append(runtime, simulation);
  let runtimeRequest;
  let simulationRequest;
  for (const format of ['csv', 'json']) {
    const download = actionButton(`Download ${format.toUpperCase()}`);
    controls.append(download);
    download.addEventListener('click', async () => {
      download.disabled = true;
      try {
        const blob = await cacheExport(api, format, signal);
        const url = URL.createObjectURL(blob);
        const anchor = element('a');
        anchor.href = url;
        anchor.download = `cache-simulation.${format}`;
        anchor.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (error) {
        if (!signal.aborted) output.prepend(imageNotice(mlError(error, 'The export could not be downloaded.'), 'error'));
      } finally { download.disabled = false; }
    }, { signal });
  }
  async function loadRuntime() {
    runtimeRequest?.abort();
    runtimeRequest = new AbortController();
    const request = AbortSignal.any([signal, runtimeRequest.signal]);
    refresh.disabled = true;
    runtime.replaceChildren(imageNotice('Loading live telemetry…'));
    try {
      const data = ensureScope(await api('/api/cache/analytics', { signal: request }), context);
      if (!request.aborted) runtime.replaceChildren(...drawRuntime(data));
    } catch (error) {
      if (!request.aborted) runtime.replaceChildren(imageNotice(mlError(error, 'Runtime telemetry is unavailable.'), 'error'));
    } finally { if (!request.aborted) refresh.disabled = false; }
  }
  async function loadSimulation() {
    simulationRequest?.abort();
    simulationRequest = new AbortController();
    const request = AbortSignal.any([signal, simulationRequest.signal]);
    output.replaceChildren(imageNotice('Loading offline simulation…'));
    try {
      const data = await api(`${SIMULATION}?format=json`, { signal: request });
      if (!request.aborted) output.replaceChildren(...(data.strategies?.length ? drawSimulation(data) : [imageNotice('No simulation results available.')]));
    } catch (error) {
      if (!request.aborted) output.replaceChildren(imageNotice(mlError(error, 'Offline simulation is unavailable.'), 'error'));
    }
  }
  const retry = actionButton('Refresh simulation');
  controls.append(retry);
  retry.addEventListener('click', () => void loadSimulation(), { signal });
  refresh.addEventListener('click', () => void loadRuntime(), { signal });
  if (context.deployment) void loadRuntime();
  else { runtime.append(imageNotice('Runtime telemetry requires an active deployment.')); refresh.disabled = true; }
  void loadSimulation();
  if (context.operator) workspace.insertBefore(operatorTools(api, context, loadRuntime), simulation);
}

function operatorTools(api, context, refresh) {
  const { signal } = context;
  const tools = panel('Cache operations');
  const form = element('form', 'ml-form-fields');
  const mode = element('select');
  for (const [value, label] of [['live_runtime', 'Live runtime'], ['synthetic_demo', 'Synthetic demo']]) {
    const option = element('option', '', label);
    option.value = value;
    mode.append(option);
  }
  const date = element('input'); date.type = 'date';
  const budget = element('input'); budget.inputMode = 'numeric';
  const history = element('input'); history.type = 'checkbox'; history.checked = true;
  const execute = actionButton('Execute Prefetch Plan', 'primary'); execute.type = 'submit';
  const clear = actionButton('Clear RAM Cache');
  const status = element('div', 'ml-workspace'); status.setAttribute('aria-live', 'polite');
  form.append(field('Mode', mode), field('UTC Forecast Date', date), field('Explicit Budget (B)', budget),
    field('Require Full Live History', history), execute, clear);
  tools.append(form, status);
  mode.addEventListener('change', () => {
    date.value = '';
    date.min = mode.value === 'synthetic_demo' ? demoRange.min : '';
    date.max = mode.value === 'synthetic_demo' ? demoRange.max : utcToday();
    date.required = mode.value === 'synthetic_demo';
    history.disabled = mode.value === 'synthetic_demo';
  }, { signal });
  async function operate(path, method, json, done) {
    if (execute.disabled) return;
    execute.disabled = clear.disabled = true;
    status.replaceChildren(imageNotice('Waiting for the operator operation…'));
    try {
      await requireOperator(api, context);
      const result = await api(path, { method, json, signal, authenticated: true });
      if (!signal.aborted) status.replaceChildren(...done(result));
    } catch (error) {
      if (!signal.aborted) status.replaceChildren(imageNotice(error.status === 0 ?
        'The outcome is unknown. Check current telemetry before trying again.' : mlError(error, 'The operation could not be completed.'), 'error'));
    } finally {
      if (!signal.aborted) { execute.disabled = clear.disabled = false; await refresh(); }
    }
  }
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    try {
      const request = cachePlanRequest({ mode: mode.value, date: date.value, budget: budget.value, fullHistory: history.checked });
      void operate('/api/cache/plan/execute', 'POST', request, (result) => [dataGrid(planFields(result)),
        result.items.length ? mlTable(['Image', 'Plan Action', 'Transfer Result', 'In RAM After', 'Detail'], result.items.map((item) => [
          `#${item.image_id}`, item.action, item.transfer_status, item.in_ram_cache_after == null ? null : item.in_ram_cache_after ? 'Yes' : 'No',
          item.error ?? item.reason ?? '—',
        ]), 'Prefetch plan items') : imageNotice('No per-image prefetch items.')]);
    } catch (error) { status.replaceChildren(imageNotice(error.message, 'error')); }
  }, { signal });
  clear.addEventListener('click', () => {
    const { dialog, body } = modal('Clear RAM Cache');
    const confirm = actionButton('Confirm Clear RAM Cache', 'primary');
    body.append(element('p', '', 'This removes ready encrypted RAM entries. IPFS, cold storage, encryption keys, PostgreSQL, contracts, operation history and consumed daily budget are kept.'), confirm);
    const close = () => dialog.close();
    signal.addEventListener('abort', close, { once: true });
    dialog.addEventListener('close', () => { signal.removeEventListener('abort', close); dialog.remove(); }, { once: true });
    confirm.addEventListener('click', () => {
      dialog.close();
      void operate('/api/cache/clear', 'DELETE', undefined, (result) => [imageNotice(`Cleared RAM entries: ${result.cleared_entries}.`)]);
    }, { once: true });
  }, { signal });
  return tools;
}
