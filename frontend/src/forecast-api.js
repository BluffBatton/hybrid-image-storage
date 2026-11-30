import { ensureScope, MlInputError } from './ml.js';
import { sameForecast } from './ml-chain.js';

export const forecastPageSize = 8;
const pageLimit = 50;

export function forecastQuery(forecast, extra = {}) {
  return new URLSearchParams({
    mode: forecast.mode, image_id: forecast.image_id, forecast_date: forecast.forecast_date, ...extra,
  });
}

export async function exactForecast(api, forecast, context) {
  const options = { signal: context.signal };
  const date = new URLSearchParams({ mode: forecast.mode, forecast_date: forecast.forecast_date });
  const latest = await api(`/api/ml/predictions/${forecast.image_id}?${date}`, options);
  context.signal.throwIfAborted();
  if (latest.image_id !== forecast.image_id || latest.mode !== forecast.mode || latest.forecast_date !== forecast.forecast_date) {
    throw new MlInputError('The forecast detail does not match the selected image, mode, or date.');
  }
  // The detail response has no deployment fields. Reconcile it against a scoped list, including earlier rows for the same day.
  for (let offset = 0; ; offset += pageLimit) {
    const query = forecastQuery(forecast, { limit: String(pageLimit), offset: String(offset) });
    const page = ensureScope(await api(`/api/ml/predictions?${query}`, options), context);
    const row = page.items.find((item) => item.forecast_id === forecast.forecast_id);
    if (row && row.image_id === forecast.image_id && row.model_sha256 === forecast.model_sha256 &&
        row.mode === forecast.mode && row.forecast_date === forecast.forecast_date) return row;
    if (page.items.length < pageLimit) throw new MlInputError('The selected forecast is unavailable in this deployment.');
  }
}

export async function latestImageForecast(api, id, mode, context) {
  const filters = new URLSearchParams();
  if (mode) filters.set('mode', mode);
  const path = '/api/ml/predictions/' + id;
  const detail = await api(path + (mode ? '?' + filters : ''), { signal: context.signal });
  if (detail.image_id !== id || !detail.persisted || (mode && detail.mode !== mode)) {
    throw new MlInputError('No matching saved forecast was returned for this image.');
  }
  filters.set('image_id', id);
  filters.set('limit', '1');
  const scoped = ensureScope(await api('/api/ml/predictions?' + filters, { signal: context.signal }), context);
  const [latest] = scoped.items;
  if (!latest || latest.image_id !== id || latest.forecast_id !== detail.forecast_id ||
      latest.model_sha256 !== detail.model_sha256 || latest.mode !== detail.mode) {
    throw new MlInputError('The saved forecast changed. Refresh to load the current record.');
  }
  return latest;
}

export async function oracleJobs(api, forecasts, context) {
  const found = new Map();
  if (!context.operator || !forecasts.length) return found;
  const images = Map.groupBy(forecasts, (item) => item.image_id);
  await Promise.all([...images].map(async ([id, group]) => {
    const wanted = new Map(group.map((forecast) => [forecast.forecast_id, forecast]));
    for (let offset = 0; wanted.size; offset += pageLimit) {
      const query = new URLSearchParams({ image_id: id, limit: String(pageLimit), offset: String(offset) });
      const page = ensureScope(await api(`/api/oracle/jobs?${query}`, {
        authenticated: true, signal: context.signal,
      }), context);
      for (const job of page.items) {
        const forecast = wanted.get(job.forecast_id);
        if (forecast && sameForecast(job, forecast)) {
          found.set(forecast.forecast_id, job);
          wanted.delete(forecast.forecast_id);
        }
      }
      if (page.items.length < pageLimit) break;
    }
  }));
  return found;
}

export const oracleStatus = {
  pending: 'Pending', prepared: 'Prepared', submitted: 'Submitted', confirmed: 'Confirmed by Oracle',
  failed_permanent: 'Failed permanently', blocked_paused: 'Blocked: contract paused',
};

export function auditRequest(forecast) {
  if (!forecast.persisted || !forecast.forecast_id || !forecast.image_id ||
      !['live_runtime', 'synthetic_demo'].includes(forecast.mode) || typeof forecast.should_cache !== 'boolean') {
    throw new MlInputError('The selected saved forecast needs a recorded cache decision before publication.');
  }
  return {
    image_id: forecast.image_id, existing_forecast_id: forecast.forecast_id, mode: forecast.mode,
    forecast_date: forecast.forecast_date, should_cache: forecast.should_cache,
    ...(forecast.mode === 'synthetic_demo' ? { dataset_image_id: forecast.dataset_image_id } : {}),
    process_immediately: true,
  };
}
