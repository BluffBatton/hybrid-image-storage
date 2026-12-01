import { auditRequest, exactForecast, oracleJobs, oracleStatus } from './forecast-api.js';
import { sameForecast, txHashPattern } from './ml-chain.js';
import { cacheDecision, mlError, MlInputError, modes, requireOperator } from './ml.js';
import { dataGrid, panel } from './ml-ui.js';
import { actionButton, copyButton, element, field, imageNotice } from './ui.js';

const pollable = new Set(['pending', 'prepared', 'submitted', 'blocked_paused']);

export function mountPublication(container, initial, { api, analysis, context, onForecastUpdate, onJobChange }) {
  const { signal, deployment, operator } = context;
  const view = panel('Oracle publication');
  container.append(view);
  if (!initial.persisted || !initial.forecast_id || !initial.image_id) {
    view.append(imageNotice('Only saved image forecasts can be published.'));
    return;
  }
  if (!operator) {
    view.append(imageNotice('Sign in as an Operator to check publication status or publish this forecast.'));
    return;
  }
  let forecast = initial;
  let job;
  let verified = null;
  let message = '';
  let checking = false;
  let busy = false;
  let timer;
  let plannedHere = false;
  const allowCold = element('input');
  allowCold.type = 'checkbox';
  const coldField = field('Include cold-start images', allowCold);
  const plan = actionButton('Run Cache Planner');
  const publish = actionButton('Publish Audit', 'primary');
  const refresh = actionButton('Refresh publication');
  const state = element('div', 'ml-oracle-state');
  state.setAttribute('role', 'status');
  const controls = element('div', 'image-actions');
  controls.append(plan, publish, refresh);
  view.append(element('p', 'muted', 'A saved forecast needs a recorded cache decision. The Oracle signs with its configured account.'),
    state, coldField, controls);

  function draw() {
    if (signal.aborted) return;
    plan.hidden = coldField.hidden = typeof forecast.should_cache === 'boolean';
    publish.disabled = busy || checking || typeof forecast.should_cache !== 'boolean' ||
      job?.status === 'confirmed' || job?.status === 'failed_permanent';
    plan.disabled = refresh.disabled = busy || checking;
    allowCold.disabled = plan.disabled;
    const status = job?.status === 'confirmed' ?
      verified === true ? 'Confirmed on-chain' : verified === false ? 'Confirmation not verified' : 'Verifying on-chain confirmation…' :
      oracleStatus[job?.status] ?? (checking ? 'Checking publication…' : job === null ? 'Not published' : 'Status unavailable');
    onJobChange?.(forecast.forecast_id, status);
    state.replaceChildren(dataGrid([
      ['Forecast ID', forecast.forecast_id], ['Cache decision', cacheDecision(forecast.should_cache)],
      ['Publication status', status],
      ...(job?.job_id ? [['Oracle job ID', job.job_id]] : []),
      ...(job?.audit_id ? [['Audit ID', job.audit_id]] : []),
    ]));
    if (txHashPattern.test(job?.tx_hash ?? '')) {
      const transaction = element('p', 'ml-hash');
      transaction.append(element('code', '', job.tx_hash), copyButton('transaction hash', job.tx_hash));
      if (deployment.chainId === '11155111') {
        const link = element('a', 'image-link', 'View on Etherscan');
        link.href = `https://sepolia.etherscan.io/tx/${job.tx_hash}`;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        transaction.append(link);
      }
      state.append(transaction);
    }
    if (!plan.hidden) state.append(element('p', 'muted',
      `The planner will evaluate ${modes[forecast.mode]} images for ${forecast.forecast_date} UTC in this deployment and may prefetch eligible files.`));
    if (plannedHere) state.append(element('p', 'muted', 'This decision was recorded by Cache Planner.'));
    if (message) state.append(imageNotice(message));
  }

  async function verify() {
    verified = null;
    if (job?.status !== 'confirmed') return;
    draw();
    try { verified = await analysis.verify(job, forecast, signal); }
    catch { verified = false; }
  }

  function schedule() {
    clearTimeout(timer);
    if (!signal.aborted && pollable.has(job?.status)) timer = setTimeout(() => void check(), 4_000);
  }

  async function check() {
    if (checking || busy || signal.aborted) return;
    checking = true;
    message = '';
    draw();
    try {
      job = (await oracleJobs(api, [forecast], context)).get(forecast.forecast_id) ?? null;
      await verify();
    } catch (error) {
      job = undefined;
      verified = null;
      message = mlError(error, 'Publication status could not be read. Refresh to retry.');
    } finally {
      checking = false;
      draw();
      schedule();
    }
  }

  async function execute(action) {
    if (busy || checking || signal.aborted) return;
    clearTimeout(timer);
    busy = true;
    message = '';
    draw();
    try {
      await requireOperator(api, context);
      await action();
    } catch (error) {
      message = mlError(error, 'The action could not be completed. Refresh the forecast and try again.');
      if (!signal.aborted && [409, 502, 503, 0].includes(error?.status)) {
        try {
          job = (await oracleJobs(api, [forecast], context)).get(forecast.forecast_id) ?? null;
          await verify();
        } catch { job = undefined; }
      }
    } finally {
      busy = false;
      draw();
      schedule();
    }
  }

  plan.addEventListener('click', () => void execute(async () => {
    const result = await api('/api/cache/plan/execute', {
      method: 'POST', authenticated: true, signal,
      json: { mode: forecast.mode, forecast_date: forecast.forecast_date, require_full_history: !allowCold.checked },
    });
    signal.throwIfAborted();
    const exact = result.items?.some((item) => item.forecast_id === forecast.forecast_id && item.image_id === forecast.image_id);
    if (result.fallback_mode || !exact || result.mode !== forecast.mode || result.forecast_date !== forecast.forecast_date ||
        result.model_sha256 !== forecast.model_sha256) {
      throw new MlInputError('Cache Planner did not record a decision for this exact forecast. Check history eligibility or select the new saved forecast.');
    }
    const latest = await exactForecast(api, forecast, context);
    if (typeof latest.should_cache !== 'boolean') throw new MlInputError('No decision was recorded for this exact forecast.');
    forecast = latest;
    plannedHere = true;
    onForecastUpdate?.(forecast);
  }));

  publish.addEventListener('click', () => void execute(async () => {
    const json = auditRequest(forecast);
    if (plannedHere) json.decision_source = 'cache_planner';
    const response = await api('/api/oracle/publish', { method: 'POST', authenticated: true, signal, json });
    signal.throwIfAborted();
    if (!sameForecast(response.job, forecast)) throw new MlInputError('The Oracle returned a job for a different forecast.');
    job = response.job;
    await verify();
  }));
  refresh.addEventListener('click', () => void check());
  signal.addEventListener('abort', () => clearTimeout(timer), { once: true });
  void check();
}
