export const routes = [
  { path: '/overview', label: 'Overview', icon: 'layout-dashboard' },
  { path: '/library', label: 'Image Library', icon: 'images' },
  { path: '/my-images', label: 'My Images', icon: 'folder-lock' },
  { path: '/predictions', label: 'ML Predictions', icon: 'chart-no-axes-combined' },
  { path: '/cache', label: 'Cache Analytics', icon: 'layers' },
  { path: '/audit', label: 'Blockchain Audit', icon: 'shield-check' },
  { path: '/models', label: 'Model Comparison', icon: 'chart-column' },
];

const MAX_UINT256 = (1n << 256n) - 1n;

export function matchRoute(hash) {
  const path = !hash || hash === '#' || hash === '#/' ? '/overview' : hash.slice(1);
  const page = routes.find((item) => item.path === path);
  if (page) return page;
  const audit = /^\/audit\?audit=([1-9][0-9]{0,77})$/.exec(path);
  if (audit && BigInt(audit[1]) <= MAX_UINT256) {
    return { ...routes.find((item) => item.path === '/audit'), path, auditId: audit[1] };
  }
  const match = /^\/images\/([1-9][0-9]{0,77})(?:\?tab=(details|access|predictions|audit))?$/.exec(path);
  if (match && BigInt(match[1]) <= MAX_UINT256) {
    return {
      path, label: 'Image Details', icon: 'image', imageId: match[1], tab: match[2],
    };
  }
  return { path, label: 'Page not found', icon: 'file-question-mark', missing: true };
}

export function startRouter(render) {
  function navigate() {
    render(matchRoute(window.location.hash), true);
  }
  if (!window.location.hash || window.location.hash === '#/') {
    const url = new URL(window.location.href);
    url.hash = '/overview';
    window.history.replaceState(null, '', url);
  }
  render(matchRoute(window.location.hash), false);
  window.addEventListener('hashchange', navigate);
  return () => window.removeEventListener('hashchange', navigate);
}
