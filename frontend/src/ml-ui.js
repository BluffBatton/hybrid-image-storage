import { amount, cacheDecision, forecastMetrics, modes, shapData, utcPeriod } from './ml.js';
import { copyButton, element, imageNotice } from './ui.js';

export function panel(title, summary) {
  const section = element('section', 'image-panel ml-panel');
  section.append(element('h2', '', title));
  if (summary) section.append(element('p', 'muted', summary));
  return section;
}

export function dataGrid(values) {
  const grid = element('dl', 'ml-data');
  for (const [label, value] of values) {
    const item = element('div');
    const result = element('dd');
    result.append(value ?? 'Unavailable');
    item.append(element('dt', '', label), result);
    grid.append(item);
  }
  return grid;
}

export function mlTable(headers, rows, name) {
  const wrapper = element('div', 'image-table-wrap ml-table-wrap');
  wrapper.tabIndex = 0;
  wrapper.setAttribute('role', 'region');
  wrapper.setAttribute('aria-label', name);
  const table = element('table', 'image-table ml-table');
  table.setAttribute('aria-label', name);
  const head = element('tr');
  for (const name of headers) {
    const th = element('th', '', name);
    th.scope = 'col';
    head.append(th);
  }
  const thead = element('thead');
  thead.append(head);
  const body = element('tbody');
  for (const row of rows) {
    const tr = element('tr');
    for (const value of row) {
      const cell = element('td');
      cell.append(value ?? 'Unavailable');
      tr.append(cell);
    }
    body.append(tr);
  }
  table.append(thead, body);
  wrapper.append(table);
  return wrapper;
}

const svgNS = 'http://www.w3.org/2000/svg';

function svgNode(tag, attributes, text) {
  const node = document.createElementNS(svgNS, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

export function barChart(rows, label, { signed = false } = {}) {
  const width = 560;
  const height = 30 + rows.length * 35;
  const start = 160;
  const end = 445;
  const zero = signed ? (start + end) / 2 : start;
  const range = end - zero;
  const scale = Math.max(1e-15, ...rows.map(({ value, interval }) => Math.max(
    Number.isFinite(value) ? Math.abs(value) : 0, interval?.[1] ?? 0,
  )));
  const chart = svgNode('svg', { viewBox: `0 0 ${width} ${height}`, class: 'ml-chart', role: 'img', 'aria-label': label });
  chart.append(svgNode('line', { x1: zero, x2: zero, y1: 10, y2: height - 12, class: 'ml-chart-axis' }));
  rows.forEach(({ name, value, interval, selected }, index) => {
    const y = 19 + index * 35;
    chart.append(svgNode('text', { x: 3, y: y + 12, class: 'ml-chart-label' }, name));
    const bar = Number.isFinite(value) ? value / scale * range : 0;
    if (bar !== 0) chart.append(svgNode('rect', {
      x: bar < 0 ? zero - Math.max(1, Math.abs(bar)) : zero, y, width: Math.max(1, Math.abs(bar)), height: 15, rx: 3,
      class: bar < 0 ? 'ml-chart-negative' : signed || selected ? 'ml-chart-positive' : 'ml-chart-bar',
    }));
    if (interval?.every(Number.isFinite)) {
      const [low, high] = interval.map((n) => zero + n / scale * range);
      chart.append(svgNode('path', {
        d: `M ${low} ${y + 7.5} H ${high} M ${low} ${y + 3} V ${y + 12} M ${high} ${y + 3} V ${y + 12}`,
        class: 'ml-chart-interval',
      }));
    }
    chart.append(svgNode('text', { x: end + 8, y: y + 12, class: 'ml-chart-value' }, signed ? signedValue(value) : amount(value)));
  });
  if (signed) chart.append(svgNode('text', { x: zero, y: height - 1, 'text-anchor': 'middle', class: 'ml-chart-value' }, '0'));
  return chart;
}

function signedValue(value) {
  return (value > 0 ? '+' : '') + amount(value, 6);
}

export function shapPanel(forecast) {
  const view = panel('Individual TreeSHAP', 'Positive contributions raise the raw estimate. Negative contributions lower it.');
  const shap = shapData(forecast);
  if (!shap) {
    view.append(imageNotice('SHAP values are unavailable for this forecast.'));
    return view;
  }
  const rows = shap.rows.map(({ feature, shap_value }) => ({ name: feature, value: shap_value }));
  view.append(barChart(rows, 'Signed TreeSHAP contributions around zero', { signed: true }));
  view.append(mlTable(['Feature', 'Observed value', 'Signed contribution'], shap.rows.map((row) =>
    [row.feature, amount(row.value, 6), signedValue(row.shap_value)]), 'SHAP feature values'));
  const strongest = shap.rows.filter((item) => item.shap_value !== 0)
    .toSorted((a, b) => Math.abs(b.shap_value) - Math.abs(a.shap_value)).slice(0, 2);
  view.append(element('p', 'ml-explanation', strongest.length ? strongest.map((row) =>
    `${row.feature} ${row.shap_value > 0 ? 'raises' : 'lowers'} the raw estimate by ${amount(Math.abs(row.shap_value), 6)}`).join('. ') + '.' :
    'All five feature contributions are zero for this prediction.'));
  view.append(dataGrid([
    ['Base value', amount(forecast.base_value, 6)], ['Sum of contributions', signedValue(shap.sum)],
    ['Raw prediction', amount(forecast.raw_prediction, 6)], ['Additivity error', amount(forecast.shap_additivity_error, 6)],
  ]));
  view.append(element('p', 'muted', `Base value + Σ contributions ≈ raw prediction (reconstructed: ${amount(shap.reconstructed, 6)}).`));
  if (forecast.clipped_to_zero) view.append(imageNotice(
    `Clipped to zero: raw prediction ${amount(forecast.raw_prediction, 6)} → published estimate ${amount(forecast.predicted_count, 6)}.`));
  return view;
}

export function forecastPanel(forecast, models, { title } = {}) {
  const view = panel(forecast.persisted ? `Forecast #${forecast.forecast_id}` : 'Ad hoc result',
    forecast.persisted ? title ?? `Image #${forecast.image_id}` : 'Validation only. This result has no image, UTC period, or audit.');
  const stats = forecastMetrics(models, forecast);
  const period = utcPeriod(forecast);
  const hash = element('div', 'ml-hash');
  hash.append(element('code', '', forecast.model_sha256), copyButton('model SHA-256', forecast.model_sha256));
  const coverage = amount(forecast.nominal_coverage * 100, 2);
  view.append(dataGrid([
    ['Prediction', amount(forecast.predicted_count)], ['Prediction interval', `${amount(forecast.interval_low)} – ${amount(forecast.interval_high)}`],
    ['Nominal interval coverage', coverage + '%'], ['TEST PICP', stats ? amount(stats.test_picp_pct, 3) + '%' : null],
    ['TEST MPIW', stats ? amount(stats.test_mpiw) : null], ['Cache decision', cacheDecision(forecast.should_cache)],
    ['Mode', modes[forecast.mode]], ['Feature source', forecast.feature_source], ['Model version', forecast.model_version],
    ...(forecast.dataset_image_id == null ? [] : [['Dataset image ID', String(forecast.dataset_image_id)]]),
    ...(forecast.persisted ? [['UTC date', forecast.forecast_date], ['UTC starts (inclusive)', period?.start],
      ['UTC ends (exclusive)', period?.end]] : []),
    ['Model SHA-256', hash],
  ]));
  view.append(element('p', 'muted', 'Nominal coverage is an interval calibration target. TEST PICP measures observed coverage and TEST MPIW measures mean interval width.'));
  return view;
}
