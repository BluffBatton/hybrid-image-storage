import './styles.css';
import './ml.css';
import './operations.css';
import { createApiClient } from './api.js';
import { auditReader } from './audit.js';
import { API_BASE_URL, networkName } from './config.js';
import { deploymentFromHealth } from './deployment.js';
import { createHealthMonitor } from './health.js';
import { imageChain } from './image-contracts.js';
import { analysisChain } from './ml-chain.js';
import { mountNotifications } from './notifications.js';
import { mountAudit } from './pages/audit.js';
import { mountCache } from './pages/cache.js';
import { mountCatalog } from './pages/catalog.js';
import { mountImageDetails } from './pages/image-details.js';
import { mountModels } from './pages/models.js';
import { mountOverview } from './pages/overview.js';
import { mountPlaceholder } from './pages/placeholder.js';
import { mountPredictions } from './pages/predictions.js';
import { routes, startRouter } from './router.js';
import { createSession } from './session.js';
import { element, icon } from './ui.js';
import { createWallet } from './wallet.js';

const byId = (id) => document.getElementById(id);
const page = byId('page');
const profile = byId('profile');
const connect = byId('connect-wallet');
const signIn = byId('sign-in');
const switchNetwork = byId('switch-network');
const roles = { user: 'User', owner: 'Owner', operator: 'Operator' };
let health = { phase: 'loading', report: null, refreshing: false };
let deployment = null;
let verifiedDeployment = null;
let notificationScope;
let notificationKey;
let unavailableAccount;
let renderOverview;
let imageRoute;
let imageScope;
let imageScopeKey;
let imageSessionSignal;

for (const slot of document.querySelectorAll('[data-icon]')) slot.append(icon(slot.dataset.icon));

const nav = byId('navigation');
const navLinks = new Map();
for (const [caption, items] of [['Workspace', routes.slice(0, -1)], ['System', routes.slice(-1)]]) {
  const group = element('div', 'nav-group');
  group.append(element('p', 'nav-caption', caption));
  const list = element('ul', 'nav-list');
  for (const route of items) {
    const item = element('li');
    const link = element('a', 'nav-link');
    link.href = `#${route.path}`;
    link.append(icon(route.icon), element('span', '', route.label));
    item.append(link);
    list.append(item);
    navLinks.set(route.path, link);
  }
  group.append(list);
  nav.append(group);
}

const api = createApiClient(API_BASE_URL, {
  getSession: () => session.credentials(),
  onUnauthorized: (credentials) => session.unauthorized(credentials),
});
const wallet = createWallet(window.ethereum);
const session = createSession({ wallet, api, onChange: renderSession });
const monitor = createHealthMonitor(api, (current) => {
  health = current;
  deployment = deploymentFromHealth(current.report);
  if (current.report) {
    verifiedDeployment = deployment;
    unavailableAccount = null;
  } else if (current.phase === 'unavailable' && session.credentials()) {
    unavailableAccount = session.snapshot().account?.address;
  }
  session.setDeployment(deployment);
  const summary = {
    loading: 'Checking services…', healthy: 'All services online', degraded: 'Some services degraded',
    unavailable: current.report ? 'Core service unavailable' : 'API unavailable',
  };
  byId('sidebar-dot').dataset.state = current.phase;
  byId('sidebar-health').textContent = summary[current.phase];
  renderSession(session.snapshot());
  renderOverview?.(health, deployment);
  if (!current.refreshing && current.report) void session.refreshProfile();
});

function renderSession(state) {
  const { account, profile: activeProfile, wrongNetwork, busy, message } = state;
  const expected = state.deployment?.chainId;
  byId('network-label').textContent = networkName(expected);
  byId('network-dot').dataset.state = wrongNetwork ? 'degraded' :
    health.report?.components?.ethereum_rpc?.status ?? (health.phase === 'loading' ? 'loading' : 'unknown');
  byId('network').title = expected ? `Backend network · Chain ID ${expected}` : 'Waiting for backend deployment information';

  connect.hidden = Boolean(account);
  connect.disabled = Boolean(busy);
  byId('connect-label').textContent = busy === 'Connecting' ? 'Connecting…' : 'Connect Wallet';
  profile.hidden = !account;
  if (account) {
    byId('profile-short').textContent = `${account.address.slice(0, 6)}…${account.address.slice(-4)}`;
    byId('profile-address').textContent = account.address;
    const tags = byId('profile-roles');
    tags.replaceChildren(...(activeProfile?.roles?.length ? activeProfile.roles.map((role) =>
      element('span', 'role-tag', roles[role])) : [element('span', 'profile-caption', 'Sign in to verify roles')]));
  } else {
    profile.open = false;
    byId('profile-short').textContent = '';
    byId('profile-address').textContent = '';
    byId('profile-roles').replaceChildren();
  }
  signIn.hidden = !account || Boolean(activeProfile) || wrongNetwork;
  signIn.disabled = Boolean(busy) || !expected;
  signIn.title = expected ? '' : 'The backend deployment must be available before sign-in';
  byId('sign-in-label').textContent = busy === 'Signing in' ? 'Signing in…' : 'Sign In with Wallet';

  byId('network-warning').hidden = !wrongNetwork;
  if (wrongNetwork) {
    byId('network-warning-text').textContent =
      `Your wallet is on ${networkName(account.chainId)} (chain ID ${account.chainId ?? 'unknown'}). Switch to ${networkName(expected)} (${expected}) to sign in.`;
  }
  switchNetwork.disabled = Boolean(busy);
  switchNetwork.textContent = busy === 'Switching network' ? 'Switching…' : 'Switch Network';
  byId('wallet-message').hidden = !message;
  byId('wallet-message-text').textContent = message ?? '';
  renderImagePage(state);
  renderNotificationScope(state);
}

function renderNotificationScope(state) {
  const credentials = session.credentials();
  const active = state.deployment;
  const unavailable = Boolean(!active && health.phase === 'unavailable' && unavailableAccount &&
    state.account?.address === unavailableAccount && state.account?.chainId === verifiedDeployment?.chainId);
  const key = credentials && active && !state.wrongNetwork ? credentials.signal : unavailable ? 'unavailable' : null;
  if (key === notificationKey) return;
  notificationScope?.abort();
  notificationKey = key;
  if (!key) { unavailableAccount = null; return; }
  notificationScope = new AbortController();
  const signal = credentials ? AbortSignal.any([credentials.signal, notificationScope.signal]) : notificationScope.signal;
  mountNotifications(byId('notifications'), { api, context: { signal, deployment: active }, unavailable,
    ledger: active ? auditReader(active, wallet) : null });
}

function disposeImagePage() {
  imageScope?.abort();
  imageScope = null;
  imageScopeKey = null;
  imageSessionSignal = null;
  renderOverview = null;
}

function renderImagePage(state) {
  if (!imageRoute) return;
  const credentials = session.credentials();
  const isAudit = imageRoute.path.startsWith('/audit') || imageRoute.tab === 'audit';
  const auditOffline = isAudit && !state.deployment && !health.report && health.phase === 'unavailable';
  const active = auditOffline ? verifiedDeployment : state.deployment;
  const address = credentials && !state.wrongNetwork ? state.profile?.address : null;
  const operator = Boolean(address && state.profile?.roles.includes('operator'));
  const key = JSON.stringify([imageRoute.path, active?.id, active?.chainId, state.account?.address, state.account?.chainId,
    operator, auditOffline, ...(active?.contracts.map((item) => item.address) ?? [])]);
  if (imageScopeKey === key && imageSessionSignal === credentials?.signal) return;
  disposeImagePage();
  imageScope = new AbortController();
  imageScopeKey = key;
  imageSessionSignal = credentials?.signal;
  const signal = credentials ? AbortSignal.any([imageScope.signal, credentials.signal]) : imageScope.signal;
  const context = {
    address, operator, deployment: active, signal,
    isAuthorized: () => Boolean(address && session.credentials()?.signal === credentials.signal && !signal.aborted),
  };
  const view = { api, chain: active ? imageChain(active, wallet, context) : null,
    analysis: active ? analysisChain(active, wallet) : null, context, session, auditOffline,
    ledger: isAudit && active ? auditReader(active, wallet) : null };
  if (imageRoute.path === '/overview') {
    renderOverview = mountOverview(page, monitor.refresh, view);
    renderOverview(health, active);
  } else if (imageRoute.path === '/predictions') mountPredictions(page, view);
  else if (imageRoute.path === '/models') mountModels(page, view);
  else if (imageRoute.path === '/cache') mountCache(page, view);
  else if (imageRoute.path.startsWith('/audit')) mountAudit(page, imageRoute, view);
  else if (imageRoute.imageId) mountImageDetails(page, imageRoute, view);
  else mountCatalog(page, view, imageRoute.path === '/my-images');
}

connect.addEventListener('click', () => void session.connect());
signIn.addEventListener('click', () => void session.signIn());
switchNetwork.addEventListener('click', () => void session.switchNetwork());
byId('disconnect-wallet').addEventListener('click', () => {
  session.disconnect();
  connect.focus();
});
profile.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && profile.open) {
    profile.open = false;
    profile.querySelector('summary').focus();
  }
});
document.querySelector('.skip-link').addEventListener('click', (event) => {
  event.preventDefault();
  byId('main-content').focus();
});

const stopRouter = startRouter((route, focus) => {
  disposeImagePage();
  imageRoute = route.imageId || route.auditId || ['/overview', '/library', '/my-images', '/predictions', '/models', '/cache', '/audit'].includes(route.path) ? route : null;
  document.title = `${route.label} · Hybrid Storage`;
  byId('active-page').textContent = route.label;
  for (const [path, link] of navLinks) {
    const current = path === route.path || (path === '/audit' && Boolean(route.auditId));
    link.classList.toggle('active', current || (path === '/library' && Boolean(route.imageId)));
    if (current) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (imageRoute) {
    renderImagePage(session.snapshot());
  } else {
    renderOverview = null;
    mountPlaceholder(page, route);
  }
  if (focus) {
    window.scrollTo(0, 0);
    page.querySelector('h1').focus({ preventScroll: true });
  }
});

function start() {
  renderImagePage(session.snapshot());
  void session.start();
  void monitor.start();
}

function stop() {
  disposeImagePage();
  notificationScope?.abort();
  notificationKey = undefined;
  unavailableAccount = null;
  if (imageRoute) page.replaceChildren();
  monitor.stop();
  session.stop();
}

function restore(event) {
  if (event.persisted) start();
}

start();
window.addEventListener('pagehide', stop);
window.addEventListener('pageshow', restore);
if (import.meta.hot) import.meta.hot.dispose(() => {
  stopRouter();
  stop();
  window.removeEventListener('pagehide', stop);
  window.removeEventListener('pageshow', restore);
});
