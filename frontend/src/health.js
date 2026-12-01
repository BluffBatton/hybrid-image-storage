import { HEALTH_INTERVAL_MS } from './config.js';

export function createHealthMonitor(api, onChange, interval = HEALTH_INTERVAL_MS) {
  let running = false;
  let request;
  let timer;
  let report = null;
  let phase = 'loading';

  async function refresh() {
    if (!running || request) return;
    clearTimeout(timer);
    const pending = new AbortController();
    request = pending;
    onChange({ phase, report, refreshing: true });
    try {
      const result = await api('/api/health', { signal: pending.signal, acceptUnavailable: true });
      if (!['healthy', 'degraded', 'unavailable'].includes(result?.status) || !result.components) {
        throw new Error('Invalid health response');
      }
      if (request === pending) {
        report = result;
        phase = result.status;
      }
    } catch {
      if (request === pending) {
        report = null;
        phase = 'unavailable';
      }
    } finally {
      if (request === pending) {
        request = null;
        if (running) {
          onChange({ phase, report, refreshing: false });
          timer = setTimeout(refresh, interval);
        }
      }
    }
  }

  return {
    start() {
      if (running) return;
      running = true;
      return refresh();
    },
    refresh,
    stop() {
      running = false;
      clearTimeout(timer);
      request?.abort();
      request = null;
    },
  };
}
