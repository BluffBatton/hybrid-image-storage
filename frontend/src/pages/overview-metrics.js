import { fileSize, loadCatalog } from '../images.js';
import { amount, ensureScope, modelNames } from '../ml.js';
import { barChart, dataGrid, panel } from '../ml-ui.js';
import { copyButton, element, imageNotice } from '../ui.js';

export function storagePresence(images) {
  return [
    { name: 'IPFS', confirmed: images.filter((image) => image.in_ipfs === true).length,
      unknown: images.filter((image) => image.in_ipfs == null).length },
    { name: 'Cold Storage', confirmed: images.filter((image) => image.in_cold_storage === true).length,
      unknown: images.filter((image) => image.in_cold_storage == null).length },
    { name: 'RAM Cache', confirmed: images.filter((image) => image.in_ram_cache === true).length,
      unknown: images.filter((image) => image.in_ram_cache == null).length },
  ];
}

const bytes = (value) => Number.isFinite(value) ? fileSize(value) : 'Unavailable';

export function overviewMetrics(parent, { api, analysis, context }) {
  const root = element('div', 'ml-workspace');
  parent.append(root);
  let stamp;
  let current;

  return function render(health) {
    if (health.refreshing || context.signal.aborted) return;
    const nextStamp = health.report?.checked_at ?? health.phase;
    if (stamp === nextStamp) return;
    stamp = nextStamp;
    current?.abort();
    current = new AbortController();
    const signal = AbortSignal.any([current.signal, context.signal]);
    if (!context.deployment || !health.report) {
      root.replaceChildren(imageNotice('Runtime metrics require an active deployment.'));
      return;
    }
    if (!root.childElementCount) root.append(imageNotice('Loading runtime metrics…'));
    void load(health.report, signal);
  };

  async function load(report, signal) {
    const [cache, catalog, registered, events] = await Promise.allSettled([
      api('/api/cache/analytics', { signal }).then((data) => ensureScope(data, { ...context, signal })),
      loadCatalog(api, { deployment: context.deployment, signal }),
      analysis.registeredImages(signal),
      analysis.recentEvents(signal),
    ]);
    if (signal.aborted) return;
    const analytics = cache.value;
    const memory = analytics?.ram_cache;
    const model = report.components?.ml_model;
    const modelName = model?.status === 'healthy' && model.sha256_verified ?
      `${modelNames[model.model_id] ?? model.algorithm} · ${model.config_id}` : 'Unavailable';
    const hash = model?.status === 'healthy' && model.sha256_verified ? element('code', '', model.model_sha256) : 'Unavailable';
    const ratio = memory?.capacity_bytes > 0 ? amount(memory.used_bytes / memory.capacity_bytes * 100, 6) + '%' : '';
    const kpis = panel('Runtime overview');
    kpis.append(dataGrid([
      ['Total Registered Images', registered.value],
      ['Images in RAM Cache', memory ? amount(memory.entry_count) : null],
      ['RAM Occupancy', memory ? `${bytes(memory.used_bytes)} / ${bytes(memory.capacity_bytes)} · ${ratio}` : null],
      ['RAM Reserved', memory ? bytes(memory.reserved_bytes) : null],
      ['Total User Downloads', analytics ? amount(analytics.successful_user_requests) : null],
      ['Cache Hit Rate', memory ? amount(memory.hit_rate * 100, 2) + '%' : null],
      ['Active ML Model', modelName], ['Model Version / SHA-256', hash],
    ]), element('p', 'muted', 'Cache hit rate comes from the live RAM cache counters. Total downloads count successful user deliveries.'));
    const layouts = element('div', 'ml-two');
    const layers = panel('Storage Layer Presence', 'An image can be present in more than one layer. Counts cover catalog metadata.');
    if (catalog.status === 'fulfilled') {
      layers.append(dataGrid(storagePresence(catalog.value).map(({ name, confirmed, unknown }) =>
        [name, unknown ? `${confirmed} confirmed · ${unknown} unknown` : String(confirmed)])));
    } else layers.append(imageNotice('Storage presence is temporarily unavailable.'));
    const downloads = panel('Download Source Breakdown', 'Successful user deliveries by actual source.');
    if (analytics) {
      const sourceLabels = { ram_cache: 'RAM Cache', ipfs: 'IPFS', cold_storage: 'Cold Storage' };
      const items = Object.entries(analytics.delivery_sources).map(([key, value]) =>
        ({ name: sourceLabels[key] ?? key, value: value.requests }));
      downloads.append(barChart(items, 'Successful downloads by source'), dataGrid([
        ['Denied', amount(analytics.denied_user_requests)], ['Errors', amount(analytics.error_user_requests)],
        ['Prefetch requests', amount(analytics.prefetch_requests)],
      ]));
    } else downloads.append(imageNotice('Runtime delivery analytics are temporarily unavailable.'));
    layouts.append(layers, downloads);
    const recent = panel('Recent confirmed events', 'Image and audit events from the latest 1,024 blocks.');
    if (events.value?.length) {
      const list = element('ul', 'ml-events');
      for (const event of events.value) {
        const item = element('li');
        item.append(element('strong', '', `${event.label} · Image #${event.imageId}`),
          element('code', '', `Block ${event.block} · ${event.hash}`), copyButton('transaction hash', event.hash));
        list.append(item);
      }
      recent.append(list);
    } else recent.append(imageNotice(events.status === 'fulfilled' ?
      'No image or audit events in the recent block window.' : 'Recent events could not be read from the active chain.'));
    const daily = panel('Daily user downloads', 'Successful user deliveries across the last 14 UTC calendar days. The current day is partial.');
    if (analytics?.daily_user_downloads?.length) {
      daily.append(barChart(analytics.daily_user_downloads.map((day) => ({ name: day.utc_date,
        value: day.successful_downloads })), 'Successful deliveries by UTC day'));
    } else daily.append(imageNotice('The deployment-scoped daily series is unavailable.'));
    root.replaceChildren(kpis, layouts, recent, daily);
  }
}
