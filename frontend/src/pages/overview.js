import { networkName } from '../config.js';
import { element, icon, pageHeading, statusBadge } from '../ui.js';
import { overviewMetrics } from './overview-metrics.js';

const services = [
  ['api', 'API', 'server'],
  ['postgresql', 'PostgreSQL', 'database'],
  ['ipfs', 'IPFS', 'box'],
  ['ethereum_rpc', 'Ethereum RPC', 'network'],
  ['ml_model', 'ML Model', 'cpu'],
  ['oracle', 'Oracle', 'radio'],
];
const knownStates = { healthy: 'Healthy', degraded: 'Degraded', unavailable: 'Unavailable', loading: 'Checking', unknown: 'Unknown' };

function summary(phase, report) {
  if (phase === 'healthy') return 'All services online';
  if (phase === 'degraded') return 'Some services are degraded';
  if (phase === 'unavailable') return report ? 'A core service is unavailable' : 'Unable to reach the API';
  return 'Checking services';
}

function describeService(key, component, deployment) {
  if (!component || component.status === 'unavailable') return '';
  if (key === 'api' && Number.isInteger(component.workers)) return `${component.workers} worker${component.workers === 1 ? '' : 's'}`;
  if (key === 'ipfs' && component.version) return `Kubo ${component.version}`;
  if (key === 'ethereum_rpc' && deployment) return networkName(deployment.chainId);
  if (key === 'ml_model' && component.algorithm) return component.algorithm;
  if (key === 'oracle') return component.contract_paused ? 'Contract paused' : component.signer_ready ? 'Signer ready' : '';
  if (key === 'postgresql' && Number.isFinite(component.latency_ms)) return `${component.latency_ms} ms`;
  return '';
}

function serviceTile([key, label, symbol], health, deployment) {
  const component = health.report?.components?.[key];
  const value = component?.status;
  const state = Object.hasOwn(knownStates, value) ? value : health.phase === 'loading' ? 'loading' :
    key === 'api' && health.phase === 'unavailable' ? 'unavailable' : 'unknown';
  const tile = element('li', 'service-tile');
  const symbolBox = element('span', 'service-icon');
  symbolBox.append(icon(symbol));
  const text = element('div', 'service-text');
  text.append(element('h3', '', label));
  const detail = describeService(key, component, deployment);
  if (detail) text.append(element('span', 'service-detail', detail));
  tile.append(symbolBox, text, statusBadge(state, knownStates[state]));
  return tile;
}

function deploymentDetails(deployment) {
  if (!deployment) return element('p', 'deployment-empty', 'Deployment details are unavailable.');
  const info = element('dl', 'deployment-info');
  for (const [label, value] of [
    ['Network', networkName(deployment.chainId)], ['Chain ID', deployment.chainId], ['Deployment ID', deployment.id],
  ]) {
    const field = element('div');
    field.append(element('dt', '', label), element('dd', label === 'Network' ? '' : 'mono', value));
    info.append(field);
  }
  const contracts = element('dl', 'contract-list');
  for (const entry of deployment.contracts) {
    const row = element('div');
    row.append(element('dt', '', entry.label), element('dd', 'mono', entry.address));
    contracts.append(row);
  }
  const content = document.createDocumentFragment();
  content.append(info, contracts);
  return content;
}

export function mountOverview(container, onRefresh, view) {
  const heading = pageHeading('Overview', 'Monitor service health and inspect the active deployment.');
  const refresh = element('button', 'button secondary refresh-button');
  refresh.type = 'button';
  refresh.append(icon('refresh-cw'), element('span', '', 'Refresh'));
  refresh.addEventListener('click', () => {
    if (refresh.getAttribute('aria-disabled') !== 'true') onRefresh();
  });
  const head = element('div', 'view-header');
  head.append(heading, refresh);

  const state = element('section', 'health-panel');
  state.setAttribute('aria-labelledby', 'health-heading');
  const stateHead = element('div', 'panel-heading');
  const stateTitle = element('div', 'panel-title');
  stateTitle.append(icon('activity'), element('h2', '', 'System status'));
  stateTitle.querySelector('h2').id = 'health-heading';
  const checked = element('time', 'checked-at');
  stateHead.append(stateTitle, checked);
  const overall = element('p', 'overall-health');
  overall.setAttribute('role', 'status');
  const list = element('ul', 'service-grid');
  list.setAttribute('aria-label', 'Subsystem health');
  state.append(stateHead, overall, list);

  const deployment = element('section', 'deployment-panel');
  deployment.setAttribute('aria-labelledby', 'deployment-heading');
  const deploymentHead = element('div', 'panel-heading');
  const title = element('div', 'panel-title');
  title.append(icon('network'), element('h2', '', 'Active deployment'));
  title.querySelector('h2').id = 'deployment-heading';
  deploymentHead.append(title);
  const details = element('div', 'deployment-details');
  deployment.append(deploymentHead, details);
  container.replaceChildren(head, state, deployment);
  const renderMetrics = overviewMetrics(container, view);

  return function renderHealth(health, activeDeployment) {
    refresh.setAttribute('aria-disabled', String(health.refreshing));
    refresh.querySelector('span').textContent = health.refreshing ? 'Checking…' : 'Refresh';
    const description = summary(health.phase, health.report);
    if (overall.textContent !== description) overall.replaceChildren(statusBadge(health.phase, description));
    const stamp = health.report?.checked_at;
    const time = Date.parse(stamp);
    if (Number.isFinite(time)) {
      checked.dateTime = stamp;
      checked.textContent = `Checked ${new Intl.DateTimeFormat(undefined, { timeStyle: 'medium' }).format(time)}`;
    } else {
      checked.removeAttribute('datetime');
      checked.textContent = '';
    }
    list.replaceChildren(...services.map((service) => serviceTile(service, health, activeDeployment)));
    details.replaceChildren(deploymentDetails(activeDeployment));
    renderMetrics(health);
  };
}
