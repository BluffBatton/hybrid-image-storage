import { validRecordId } from './config.js';
import { matchesDeployment, sameAddress } from './images.js';

export const features = ['lag1', 'lag2', 'lag7', 'mean7', 'weekday'];
export const modes = { live_runtime: 'Live runtime', synthetic_demo: 'Synthetic demo', adhoc_validation: 'Ad hoc validation' };
export const modelNames = {
  baseline_persistence: 'Persistence / lag1', poisson: 'Poisson Regression',
  random_forest: 'Random Forest', lightgbm: 'LightGBM',
};
export const demoRange = { min: '2026-10-05', max: '2026-10-11' };
const dayMs = 86_400_000;

export class MlInputError extends Error {}

export function amount(value, digits = 4) {
  if (!Number.isFinite(value)) return 'Unavailable';
  return value !== 0 && Math.abs(value) < 10 ** -digits ? value.toExponential(3) :
    new Intl.NumberFormat('en', { maximumFractionDigits: digits }).format(value);
}

export const utcToday = () => new Date().toISOString().slice(0, 10);

export function imageId(value) {
  const input = String(value).trim();
  if (!validRecordId(input)) throw new MlInputError('Enter a positive image ID within the uint256 range.');
  return input;
}

export function validDate(value) {
  return /^\d{4}-\d{2}-\d{2}$/.test(value) && Number.isFinite(Date.parse(value)) &&
    new Date(value).toISOString().slice(0, 10) === value;
}

export function utcPeriod(forecast) {
  if (!forecast.forecast_date || !forecast.period_start || !forecast.period_end) return null;
  const date = forecast.forecast_date;
  const start = Date.parse(forecast.period_start);
  const end = Date.parse(forecast.period_end);
  if (!validDate(date) || start !== Date.parse(date) || end !== start + dayMs) return null;
  return { start: new Date(start).toISOString().replace('.000Z', 'Z'), end: new Date(end).toISOString().replace('.000Z', 'Z') };
}

function validationFeatures(values) {
  const vector = {};
  for (const name of features) {
    const raw = String(values[name] ?? '').trim();
    const value = Number(raw);
    if (!raw || !Number.isFinite(value) || value < 0) throw new MlInputError(`${name} must be a non-negative finite number.`);
    if (name !== 'mean7' && !Number.isSafeInteger(value)) throw new MlInputError(`${name} must be a whole number within the safe integer range.`);
    if (name === 'weekday' && value > 6) throw new MlInputError('weekday must be a whole number from 0 (Monday) to 6 (Sunday).');
    vector[name] = value;
  }
  return vector;
}

export function forecastRequest(mode, values, today = utcToday()) {
  if (mode === 'adhoc_validation') return { features: validationFeatures(values) };
  if (!['live_runtime', 'synthetic_demo'].includes(mode)) throw new MlInputError('Choose a forecast mode.');
  const payload = { mode, image_id: imageId(values.image_id) };
  const date = values.forecast_date;
  if (date && !validDate(date)) throw new MlInputError('Enter a valid UTC forecast date.');
  if (mode === 'live_runtime' && date > today) throw new MlInputError('Live forecast dates must be today UTC or earlier.');
  if (mode === 'synthetic_demo') {
    if (!date || date < demoRange.min || date > demoRange.max) throw new MlInputError('Choose a synthetic forecast date in VAL_SELECT, October 5–11, 2026 UTC.');
    const dataset = String(values.dataset_image_id ?? '').trim();
    if (dataset) {
      if (!/^[1-9]\d{0,3}$/.test(dataset) || Number(dataset) > 1000) {
        throw new MlInputError('Enter the mapped Lab 1 dataset image ID from 1 to 1000.');
      }
      payload.dataset_image_id = Number(dataset);
    }
  }
  if (date) payload.forecast_date = date;
  return payload;
}

export function forecastInterval(forecast) {
  return `${amount(forecast.interval_low)} – ${amount(forecast.interval_high)}`;
}

export function nominalCoverage(forecast) {
  return amount(forecast.nominal_coverage * 100, 2) + '%';
}

export function cacheDecision(value) {
  return value === true ? 'Cache' : value === false ? 'No cache' : 'Not evaluated';
}

export function knownModels(response) {
  return Object.keys(modelNames).map((id) => response?.models?.find((model) => model.model_id === id)).filter(Boolean);
}

export function forecastMetrics(models, forecast) {
  return knownModels(models).find((model) => model.config_id === forecast.model_version &&
    sameAddress(model.model_sha256, forecast.model_sha256));
}

export function shapData(forecast) {
  const rows = features.map((name) => forecast.shap_contributions?.find((item) => item.feature === name));
  if (!Number.isFinite(forecast.base_value) || !Number.isFinite(forecast.raw_prediction) ||
      rows.some((item) => !Number.isFinite(item?.value) || !Number.isFinite(item?.shap_value))) return null;
  const sum = rows.reduce((total, row) => total + row.shap_value, 0);
  const reconstructed = forecast.base_value + sum;
  return { rows, sum, reconstructed, error: Math.abs(reconstructed - forecast.raw_prediction) };
}

export function ensureScope(response, context) {
  context.signal.throwIfAborted();
  if (!matchesDeployment(response, context.deployment)) throw new MlInputError('The active deployment changed. Refresh and try again.');
  return response;
}

export async function requireOperator(api, context) {
  if (!context.operator || !context.isAuthorized()) throw new MlInputError('An active Operator session is required.');
  const profile = ensureScope(await api('/api/auth/me', { authenticated: true, signal: context.signal }), context);
  if (!context.isAuthorized() || !sameAddress(profile.address, context.address) || !profile.roles.includes('operator')) {
    throw new MlInputError('The current wallet does not have Operator access.');
  }
}

export function mlError(error, fallback = 'The data could not be loaded.') {
  if (error instanceof MlInputError) return error.message;
  const messages = {
    400: 'The request is outside the supported mode, dates, or dataset mapping.',
    401: 'Sign in again to continue.', 403: 'The current wallet does not have Operator access.',
    404: 'The requested record is unavailable in this deployment.',
    409: 'The recorded decision conflicts with this request. Refresh the forecast.',
    422: 'The API rejected these inputs. Check the feature values and date.',
    502: 'The Oracle could not complete the publication. Check the job status.',
    503: 'The model or a required service is temporarily unavailable.',
  };
  return messages[error?.status] ?? fallback;
}
