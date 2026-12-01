import { exactForecast, forecastPageSize, latestImageForecast, oracleJobs, oracleStatus } from '../forecast-api.js';
import { cacheDecision, amount, demoRange, ensureScope, features, forecastRequest, imageId, mlError,
  modes, requireOperator, utcToday, validDate } from '../ml.js';
import { forecastPanel, mlTable, panel, shapPanel } from '../ml-ui.js';
import { mountPublication } from '../oracle-ui.js';
import { actionButton, element, field, imageNotice, pageHeading, statusBadge } from '../ui.js';

function selectModes(values) {
  const select = element('select');
  for (const mode of values) {
    const option = element('option', '', modes[mode] ?? 'All saved modes');
    option.value = mode;
    select.append(option);
  }
  return select;
}

function input(type, name) {
  const node = element('input');
  node.type = type;
  node.name = name;
  if (name === 'image_id') node.inputMode = 'numeric';
  return node;
}

function button(text) {
  const submit = actionButton(text, 'primary');
  submit.type = 'submit';
  return submit;
}

function forecastForm({ api, context }, onResult) {
  const view = panel('Run Forecast');
  const form = element('form', 'form-stack');
  form.noValidate = true;
  const mode = selectModes(Object.keys(modes));
  mode.name = 'mode';
  const inputs = element('div', 'ml-form-fields');
  const scope = element('p', 'muted');
  const submit = button('Generate Forecast');
  const result = element('div');
  result.setAttribute('role', 'status');
  form.append(field('Forecast mode', mode), scope, inputs, submit, result);
  view.append(form);

  function renderMode() {
    result.replaceChildren();
    const adhoc = mode.value === 'adhoc_validation';
    const synthetic = mode.value === 'synthetic_demo';
    if (adhoc) {
      scope.textContent = 'Provide the five explicit features for validation. This result belongs to no registered image.';
      inputs.replaceChildren(...features.map((name) => {
        const control = input('number', name);
        control.min = '0';
        control.step = name === 'mean7' ? 'any' : '1';
        if (name === 'weekday') control.max = '6';
        return field(name, control);
      }));
      return;
    }
    const date = input('date', 'forecast_date');
    if (synthetic) {
      date.min = demoRange.min;
      date.max = demoRange.max;
      scope.textContent = 'Synthetic demo uses the Lab 1 dataset for October 5–11, 2026 UTC (VAL_SELECT). Use a demo image with a catalog mapping. Leave the dataset ID blank to use that mapping.';
    } else {
      date.max = utcToday();
      scope.textContent = 'Live runtime uses completed days of actual activity. Leave the date blank for the current UTC day.';
    }
    inputs.replaceChildren(field('Registered image ID', input('text', 'image_id')), field('UTC forecast date', date));
    if (synthetic) inputs.append(field('Dataset image ID', input('number', 'dataset_image_id')));
  }

  let running = false;
  mode.addEventListener('change', renderMode, { signal: context.signal });
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (running || context.signal.aborted) return;
    const values = Object.fromEntries(new FormData(form));
    try {
      const payload = forecastRequest(mode.value, values);
      running = true;
      submit.disabled = mode.disabled = true;
      result.replaceChildren(imageNotice('Running verified forecast…'));
      await requireOperator(api, context);
      const forecast = await api('/api/ml/predict', { method: 'POST', authenticated: true, json: payload, signal: context.signal });
      context.signal.throwIfAborted();
      const correct = payload.features ?
        forecast.mode === 'adhoc_validation' && !forecast.persisted && !forecast.image_id && !forecast.forecast_id :
        forecast.persisted && forecast.forecast_id && forecast.image_id === payload.image_id && forecast.mode === payload.mode &&
          (!payload.forecast_date || forecast.forecast_date === payload.forecast_date);
      if (!correct) throw new Error('Forecast response does not match the requested mode');
      result.replaceChildren(imageNotice(forecast.persisted ? `Saved forecast #${forecast.forecast_id}.` : 'Ad hoc validation complete.'));
      onResult(forecast);
    } catch (error) {
      if (!context.signal.aborted) result.replaceChildren(imageNotice(mlError(error, 'The forecast could not be generated.'), 'failed'));
    } finally {
      running = submit.disabled = mode.disabled = false;
    }
  }, { signal: context.signal });
  renderMode();
  return view;
}

function drawForecast(target, forecast, models, view, title) {
  const grid = element('div', 'ml-two ml-forecast-details');
  function draw(next) {
    grid.replaceChildren(forecastPanel(next, models, { title }), shapPanel(next));
  }
  draw(forecast);
  target.replaceChildren(grid);
  if (forecast.persisted) mountPublication(target, forecast, { ...view, onForecastUpdate: (next) => {
    draw(next);
    view.onForecastUpdate?.(next);
  } });
}

export function mountPredictions(container, view) {
  const { api, context } = view;
  const { signal } = context;
  const header = element('header', 'view-header');
  header.append(pageHeading('ML Predictions', 'Demand forecasts cover a single UTC calendar day. Compare live history and synthetic demos.'));
  const workspace = element('div', 'ml-workspace');
  container.replaceChildren(header, workspace);
  if (!context.deployment) {
    workspace.append(imageNotice('Waiting for the active deployment.'));
    return;
  }

  const list = panel('Saved forecasts');
  const filter = element('form', 'ml-filter ml-form-fields');
  filter.noValidate = true;
  const mode = selectModes(['', 'live_runtime', 'synthetic_demo']);
  const id = input('text', 'image_id');
  const date = input('date', 'forecast_date');
  filter.append(field('Saved mode', mode), field('Image ID', id), field('Forecast date (UTC)', date), button('Apply filters'));
  const body = element('div');
  const pager = element('div', 'image-pager');
  const previous = actionButton('Previous');
  const next = actionButton('Next');
  const pageLabel = element('span', 'muted');
  pager.append(previous, pageLabel, next);
  pager.hidden = true;
  list.append(filter, body, pager);
  const detail = element('div', 'ml-workspace');
  detail.setAttribute('aria-label', 'Selected forecast');
  let page = 0;
  let criteria = {};
  let loading;
  let selection;
  let form;
  const names = new Map();
  const rowStates = new Map();
  const statuses = new Map();
  const models = api('/api/ml/models', { signal }).catch(() => null);
  workspace.append(list, detail);

  if (context.operator) {
    const run = actionButton('Run Forecast', 'primary');
    run.setAttribute('aria-expanded', 'false');
    form = forecastForm(view, (forecast) => {
      void selectForecast(forecast, false);
      if (forecast.persisted) {
        criteria = {};
        page = 0;
        filter.reset();
        void load();
      }
    });
    form.hidden = true;
    run.addEventListener('click', () => {
      form.hidden = !form.hidden;
      run.setAttribute('aria-expanded', String(!form.hidden));
    }, { signal });
    header.append(run);
    workspace.prepend(form);
  }

  async function nameFor(id, requestSignal) {
    if (names.has(id)) return names.get(id);
    try {
      const item = await api(`/api/images/${id}`, { signal: requestSignal });
      if (item.image_id === id && typeof item.title === 'string') names.set(id, item.title);
    } catch {
      // The forecast remains usable when image metadata is unavailable.
    }
    return names.get(id);
  }

  async function selectForecast(forecast, refresh = true) {
    selection?.abort();
    selection = new AbortController();
    const requestSignal = AbortSignal.any([signal, selection.signal]);
    const selected = { ...context, signal: requestSignal };
    detail.replaceChildren(imageNotice('Loading forecast details…'));
    try {
      const [fresh, comparison, title] = await Promise.all([
        refresh ? exactForecast(api, forecast, selected) : forecast,
        models, forecast.image_id ? nameFor(forecast.image_id, requestSignal) : null,
      ]);
      requestSignal.throwIfAborted();
      drawForecast(detail, fresh, comparison, {
        ...view, context: selected,
        onJobChange(id, status) {
          statuses.set(id, status);
          const row = rowStates.get(id);
          if (row) row.publication.textContent = status;
        },
        onForecastUpdate(next) {
          const row = rowStates.get(next.forecast_id);
          if (row) row.decision.textContent = cacheDecision(next.should_cache);
        },
      }, title);
    } catch (error) {
      if (!requestSignal.aborted) detail.replaceChildren(imageNotice(mlError(error), 'failed'));
    }
  }

  async function load() {
    loading?.abort();
    loading = new AbortController();
    const requestSignal = AbortSignal.any([signal, loading.signal]);
    rowStates.clear();
    pager.hidden = true;
    body.replaceChildren(imageNotice('Loading saved forecasts…'));
    const query = new URLSearchParams({ ...criteria, limit: String(forecastPageSize + 1), offset: String(page * forecastPageSize) });
    try {
      const response = ensureScope(await api(`/api/ml/predictions?${query}`, { signal: requestSignal }), { ...context, signal: requestSignal });
      if (!response.items.length) {
        body.replaceChildren(imageNotice('No saved forecasts match these filters.'));
        pager.hidden = page === 0;
        next.disabled = true;
        previous.disabled = false;
        pageLabel.textContent = `Page ${page + 1}`;
        return;
      }
      const items = response.items.slice(0, forecastPageSize);
      const localContext = { ...context, signal: requestSignal };
      const [jobs] = await Promise.all([
        oracleJobs(api, items, localContext).catch(() => null),
        Promise.all([...new Set(items.map((item) => item.image_id))].map((key) => nameFor(key, requestSignal))),
      ]);
      requestSignal.throwIfAborted();
      body.replaceChildren(mlTable(
        ['Image', 'UTC date', 'Mode', 'Forecast', 'Nominal interval', 'Cache decision', 'Publication', 'Details'],
        items.map((forecast) => {
          const open = actionButton(`View forecast #${forecast.forecast_id}`);
          open.addEventListener('click', () => void selectForecast(forecast), { signal });
          const job = jobs?.get(forecast.forecast_id);
          const status = context.operator ? statuses.get(forecast.forecast_id) ??
            (jobs ? oracleStatus[job?.status] ?? 'Not published' : 'Unavailable') : 'Operator only';
          const decision = element('span', '', cacheDecision(forecast.should_cache));
          const publication = element('span', '', status);
          rowStates.set(forecast.forecast_id, { decision, publication });
          return [`#${forecast.image_id}${names.has(forecast.image_id) ? ' · ' + names.get(forecast.image_id) : ''}`,
            forecast.forecast_date, statusBadge('', modes[forecast.mode]), amount(forecast.predicted_count),
            `${amount(forecast.interval_low)} – ${amount(forecast.interval_high)} · ${amount(forecast.nominal_coverage * 100, 2)}%`,
            decision, publication, open];
        }), 'Saved forecasts'));
      pager.hidden = false;
      pageLabel.textContent = `Page ${page + 1}`;
      previous.disabled = page === 0;
      next.disabled = response.items.length <= forecastPageSize;
    } catch (error) {
      if (requestSignal.aborted) return;
      const retry = actionButton('Retry forecasts');
      retry.addEventListener('click', load, { once: true, signal });
      body.replaceChildren(imageNotice(mlError(error), 'failed'), retry);
    }
  }

  filter.addEventListener('submit', (event) => {
    event.preventDefault();
    try {
      const filters = {};
      if (mode.value) filters.mode = mode.value;
      if (id.value.trim()) filters.image_id = imageId(id.value);
      if (date.value) {
        if (!validDate(date.value)) throw new Error();
        filters.forecast_date = date.value;
      }
      loading?.abort();
      selection?.abort();
      detail.replaceChildren();
      criteria = filters;
      page = 0;
      void load();
    } catch (error) {
      loading?.abort();
      body.replaceChildren(imageNotice(mlError(error, 'Enter a valid UTC forecast date.'), 'failed'));
      pager.hidden = true;
    }
  }, { signal });
  previous.addEventListener('click', () => { page -= 1; void load(); }, { signal });
  next.addEventListener('click', () => { page += 1; void load(); }, { signal });
  void load();
}

export function mountImageForecast(container, id, view) {
  const { api, context } = view;
  const { signal } = context;
  const mode = selectModes(['', 'live_runtime', 'synthetic_demo']);
  const header = panel('Image forecasts');
  header.append(field('Saved mode', mode));
  const body = element('div', 'ml-workspace');
  container.replaceChildren(header, body);
  let selection;
  const models = api('/api/ml/models', { signal }).catch(() => null);
  async function load() {
    selection?.abort();
    selection = new AbortController();
    const requestSignal = AbortSignal.any([signal, selection.signal]);
    body.replaceChildren(imageNotice('Loading image forecast…'));
    try {
      const scoped = { ...context, signal: requestSignal };
      const [forecast, comparison] = await Promise.all([
        latestImageForecast(api, id, mode.value, scoped), models,
      ]);
      requestSignal.throwIfAborted();
      drawForecast(body, forecast, comparison, { ...view, context: scoped });
    } catch (error) {
      if (!requestSignal.aborted) body.replaceChildren(imageNotice(
        error?.status === 404 ? 'No saved forecast for this image and mode.' : mlError(error)));
    }
  }
  mode.addEventListener('change', load, { signal });
  void load();
  return load;
}
