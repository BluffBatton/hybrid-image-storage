import { amount, knownModels, mlError, modelNames } from '../ml.js';
import { barChart, dataGrid, mlTable, panel } from '../ml-ui.js';
import { actionButton, copyButton, element, imageNotice, pageHeading } from '../ui.js';

const metrics = [
  ['test_mae', 'MAE'], ['test_rmse', 'RMSE'], ['test_wape', 'WAPE'],
];

function withInterval(model, key) {
  const interval = [model[`${key}_ci95_low`], model[`${key}_ci95_high`]];
  const suffix = key === 'test_wape' ? '%' : '';
  const value = element('span', 'mono', Number.isFinite(model[key]) ? amount(model[key]) + suffix : 'Unavailable');
  const cell = element('div', 'ml-metric-cell');
  cell.append(value);
  if (interval.every(Number.isFinite)) cell.append(element('span', 'muted', `95% CI ${amount(interval[0])}–${amount(interval[1])}${suffix}`));
  return cell;
}

function modelCard() {
  const details = element('details', 'image-panel ml-panel ml-model-card');
  details.append(element('summary', '', 'Production model card'),
    element('p', '', 'The demand forecaster estimates successful user requests for one UTC calendar day. The active LightGBM configuration uses lag1, lag2, lag7, mean7, and weekday. Runtime inference uses only completed days before the forecast date.'),
    element('p', '', 'Chronological VAL_SELECT chose the production configuration. VAL_CAL calibrated the interval. The held-out TEST split measured performance with day-block bootstrap intervals.'),
    element('p', '', 'The training data are synthetic. Sparse activity, cold starts, and shifts in demand can reduce accuracy. The nominal interval is a group-level calibration target. Explanations describe contributions to this model’s prediction.'),
    element('p', '', 'Production artifacts are checked against a trusted SHA-256 manifest before loading. The Cache Planner records the cache decision separately under RAM capacity and prefetch budget constraints.'));
  const source = element('a', 'image-link', 'Read the original model card');
  source.href = 'https://github.com/BluffBatton/hybrid-image-storage/blob/feature/lab3-ml/ml/MODEL_CARD.md';
  source.target = '_blank';
  source.rel = 'noopener noreferrer';
  details.append(source);
  return details;
}

export function mountModels(container, { api, analysis, context }) {
  const body = element('div', 'ml-workspace');
  container.replaceChildren(pageHeading('Model Comparison', 'Compare the four evaluated methods and their held-out TEST performance.'), body);
  if (!context.deployment) {
    body.append(imageNotice('Waiting for the active deployment.'));
    return;
  }
  const { signal } = context;

  async function load() {
    body.replaceChildren(imageNotice('Loading verified model metrics…'));
    try {
      const response = await api('/api/ml/models', { signal });
      signal.throwIfAborted();
      draw(response);
    } catch (error) {
      if (signal.aborted) return;
      const retry = actionButton('Refresh models');
      retry.addEventListener('click', load, { once: true });
      body.replaceChildren(imageNotice(mlError(error, 'Model metrics could not be loaded.'), 'failed'), retry);
    }
  }

  function draw(response) {
    const rows = knownModels(response);
    if (!rows.length) {
      body.replaceChildren(imageNotice('No evaluated models are available.'));
      return;
    }
    const active = panel('Active production model');
    const registration = element('span', '', 'Checking on-chain registration…');
    const hash = element('div', 'ml-hash');
    if (response.selected_model_sha256) hash.append(element('code', '', response.selected_model_sha256),
      copyButton('model SHA-256', response.selected_model_sha256));
    active.append(dataGrid([
      ['Model', modelNames[response.selected_model_id]], ['Configuration', response.selected_config_id],
      ['Model SHA-256', hash.childElementCount ? hash : null], ['Contract registration', registration],
    ]), element('p', 'muted', 'The active configuration is set by the verified deployment manifest.'));
    void analysis.modelRegistered(response.selected_model_sha256, signal).then((registered) => {
      if (!signal.aborted) registration.textContent = registered ? 'Registered on-chain' : 'No registration on this deployment';
    }).catch(() => {
      if (!signal.aborted) registration.textContent = 'On-chain registration unavailable';
    });

    const chart = panel('TEST performance', 'Whiskers show the 95% day-block bootstrap confidence intervals.');
    const controls = element('div', 'image-segment');
    const plot = element('div');
    const buttons = metrics.map(([key, title]) => {
      const button = actionButton(title);
      button.addEventListener('click', () => display(key, title));
      controls.append(button);
      return button;
    });
    function display(key, title) {
      buttons.forEach((button) => button.setAttribute('aria-pressed', String(button.textContent === title)));
      plot.replaceChildren(barChart(rows.map((model) => ({
        name: modelNames[model.model_id], value: model[key], selected: model.is_selected_production,
        interval: [model[`${key}_ci95_low`], model[`${key}_ci95_high`]],
      })), `TEST ${title} by model with 95% confidence intervals`));
    }
    chart.append(controls, plot);
    display(...metrics[0]);

    const evaluation = panel('Evaluation and timing');
    evaluation.append(mlTable(
      ['Model', 'TEST MAE', 'TEST RMSE', 'TEST WAPE', 'TEST PICP', 'TEST MPIW', 'MAE gain', 'Training', 'Single inference', '1,000 images', 'File size'],
      rows.map((model) => {
        const baseline = model.model_id === 'baseline_persistence';
        return [
          modelNames[model.model_id] + (model.is_selected_production ? ' · Production' : ''),
          ...metrics.map(([key]) => withInterval(model, key)),
          Number.isFinite(model.test_picp_pct) ? amount(model.test_picp_pct, 3) + '%' : 'Unavailable',
          amount(model.test_mpiw), baseline ? 'Reference' : amount(model.test_mae_improvement_vs_baseline_pct, 2) + '%',
          baseline && model.train_time_sec === 0 ? 'Rule-based' : unit(model.train_time_sec, 's'),
          unit(model.single_inference_mean_ms, 'ms'), unit(model.batch_1000_inference_mean_sec, 's'),
          unit(model.artifact_size_bytes, 'B'),
        ];
      }), 'TEST model metrics and latency'));
    const provenance = panel('Evaluation protocol');
    const method = response.selection_methodology ?? {};
    provenance.append(dataGrid([
      ['Selection', method.selection_split], ['Calibration', method.calibration_split], ['Final evaluation', method.final_evaluation_split],
    ]), mlTable(['Model', 'VAL_SELECT MAE', 'VAL_CAL MAE', 'Model SHA-256'], rows.map((model) => [
      modelNames[model.model_id], amount(model.val_select_mae), amount(model.val_cal_mae),
      model.model_sha256 ? element('code', 'ml-break', model.model_sha256) : 'No file',
    ]), 'Selection, calibration and artifact hashes'));
    body.replaceChildren(active, chart, evaluation, provenance, modelCard());
  }
  void load();
}

function unit(value, suffix) {
  return Number.isFinite(value) ? amount(value, 6) + ' ' + suffix : 'Unavailable';
}
