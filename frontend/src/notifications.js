import { ensureScope, mlError } from './ml.js';
import { transactionHash } from './pages/audit.js';
import { actionButton, element, icon, imageNotice, modal } from './ui.js';

const PAGE_SIZE = 8;
const POLL_MS = 15_000;

const eventTitles = {
  AccessPurchased: 'Access purchase', AccessGranted: 'Access granted', AccessRevoked: 'Access revoked',
  ImageStatusChanged: 'Image status changed', FundsWithdrawn: 'Sale funds withdrawn',
  SaleChanged: 'Sale settings changed',
  AuditPublished: 'ML audit published', ModelVersionRegistered: 'Model version registered', OracleReplaced: 'Oracle replaced',
  Paused: 'Contract paused', Unpaused: 'Contract resumed',
};

export function notificationDetails(event) {
  const id = /^[1-9]\d{0,77}$/.test(event.image_id ?? '') && BigInt(event.image_id) < 2n ** 256n ? event.image_id : null;
  const audit = /^[1-9]\d{0,77}$/.test(event.audit_id ?? '') && BigInt(event.audit_id) < 2n ** 256n ? event.audit_id : null;
  const label = id ? `Image #${id}` : 'Image';
  const args = event.payload?.args ?? {};
  const descriptions = {
    AccessPurchased: `${label}: access was purchased.`, AccessGranted: `${label}: access was granted.`,
    AccessRevoked: `${label}: access was revoked.`, ImageStatusChanged: `${label}: ${args.previousStatus ?? '?'} → ${args.newStatus ?? '?'}.`,
    FundsWithdrawn: 'Sale proceeds were withdrawn from AccessPayment.', AuditPublished: `Audit #${audit ?? '?'} was published for ${label.toLowerCase()}.`,
    SaleChanged: `${label}: sale ${args.enabled === true ? 'enabled' : 'disabled'}.`,
    ModelVersionRegistered: 'A model version was registered in CacheAuditRegistry.', OracleReplaced: 'The active oracle was replaced.',
    Paused: `${event.contract_name} was paused.`, Unpaused: `${event.contract_name} resumed operation.`,
  };
  return { title: eventTitles[event.event_name] ?? event.event_name, description: descriptions[event.event_name] ?? 'An indexed contract event was recorded.',
    href: audit ? `#/audit?audit=${audit}` : id ? `#/images/${id}` : null };
}

export function notificationClient(api, context) {
  const options = { signal: context.signal, authenticated: true };
  return {
    async list(unread, offset) {
      const query = new URLSearchParams({ unread_only: String(unread), limit: String(PAGE_SIZE), offset: String(offset) });
      return ensureScope(await api(`/api/notifications?${query}`, options), context);
    },
    async mark(id) {
      if (id != null && !/^[1-9]\d{0,18}$/.test(id)) throw new Error('Invalid notification ID.');
      return api(`/api/notifications/${id == null ? 'read-all' : `${id}/read`}`, { ...options, method: 'POST' });
    },
  };
}

export function notificationPolling({ client, signal, query, onData, onError, interval = POLL_MS }) {
  let timer;
  let running = false;
  let refreshNeeded = false;
  let queuedAction;
  signal.addEventListener('abort', () => clearTimeout(timer), { once: true });
  async function run(action) {
    if (signal.aborted) return;
    if (running) {
      if (action) queuedAction = action;
      else refreshNeeded = true;
      return;
    }
    if (queuedAction) {
      action = queuedAction;
      queuedAction = undefined;
    }
    running = true;
    clearTimeout(timer);
    let operationError;
    try {
      if (action) try { await action(); } catch (error) { operationError = error; }
      signal.throwIfAborted();
      const scope = query();
      const data = await client.list(scope.unread, scope.offset);
      if (signal.aborted) return;
      const current = query();
      if (current.unread === scope.unread && current.offset === scope.offset) onData(data, operationError);
      else refreshNeeded = true;
    } catch (error) {
      if (!signal.aborted) onError(error);
    } finally {
      running = false;
      if (!signal.aborted) {
        const delay = refreshNeeded || queuedAction ? 0 : interval;
        refreshNeeded = false;
        timer = setTimeout(() => void run(), delay);
      }
    }
  }
  return { refresh: () => run(), mark: (id) => run(() => client.mark(id)) };
}

export function mountNotifications(host, { api, ledger, context, unavailable }) {
  const { signal } = context;
  const bell = actionButton('');
  bell.classList.add('notification-bell');
  const badge = element('span', 'notification-count');
  badge.hidden = true;
  bell.append(icon('bell'), badge);
  bell.setAttribute('aria-haspopup', 'dialog');
  bell.setAttribute('aria-label', unavailable ? 'Notifications unavailable' : 'Notifications');
  host.replaceChildren(bell);
  let drawer;
  let data;
  let error;
  let unread = false;
  let offset = 0;
  const poll = notificationPolling({ client: notificationClient(api, context), signal, query: () => ({ unread, offset }),
    onData(response, operationError) {
      data = response;
      error = operationError;
      if (!response.items.length && offset > 0) { offset = Math.max(0, offset - PAGE_SIZE); void poll.refresh(); return; }
      render();
    },
    onError(failure) { error = failure; data = null; render(); },
  });
  const checkUnavailable = () => unavailable || (error && !data);
  const scopeTimes = new Map();
  let frame;

  function render() {
    if (signal.aborted) return;
    badge.textContent = data ? String(data.unread_count) : '';
    badge.hidden = !data?.unread_count;
    bell.setAttribute('aria-label', checkUnavailable() ? 'Notifications unavailable' :
      (data ? `Notifications, ${data.unread_count} unread` : 'Notifications'));
    if (!drawer) return;
    frame?.abort();
    frame = new AbortController();
    const screen = AbortSignal.any([signal, frame.signal]);
    const body = drawer.body;
    const focusName = document.activeElement?.dataset.notificationControl;
    body.replaceChildren();
    const controls = element('div', 'image-toolbar notification-tools');
    const control = (title, fn) => {
      const button = actionButton(title);
      button.dataset.notificationControl = title;
      button.addEventListener('click', fn, { signal: screen });
      controls.append(button);
      return button;
    };
    const change = (nextUnread, nextOffset) => { unread = nextUnread; offset = nextOffset; data = null; error = null; render(); void poll.refresh(); };
    if (checkUnavailable()) {
      body.append(imageNotice('Notifications are temporarily unavailable.', 'error'));
      if (!unavailable) { control('Retry notifications', () => void poll.refresh()); body.append(controls); }
      return;
    }
    const allTab = control('All', () => change(false, 0)); allTab.setAttribute('aria-pressed', String(!unread));
    const unreadTab = control('Unread', () => change(true, 0)); unreadTab.setAttribute('aria-pressed', String(unread));
    const markAll = control('Mark all as read', () => mark()); markAll.disabled = !data?.unread_count;
    body.append(controls);
    if (error) body.append(imageNotice(mlError(error), 'error'));
    if (!data) { body.append(imageNotice('Loading notifications…')); return; }
    if (!data.items.length) { body.append(imageNotice(unread ? 'No unread notifications.' : 'No notifications yet.')); return; }
    const list = element('ul', 'notification-list');
    for (const event of data.items) {
      const info = notificationDetails(event);
      const item = element('li');
      item.dataset.notificationId = event.notification_id;
      const time = element('time', 'muted', `Indexed ${event.created_at} · Block ${event.block_number}`);
      time.dateTime = event.created_at;
      if (ledger) {
        if (!scopeTimes.has(event.block_number)) {
          if (scopeTimes.size >= 64) scopeTimes.delete(scopeTimes.keys().next().value);
          scopeTimes.set(event.block_number, ledger.eventTime(event.block_number, signal).catch(() => null));
        }
        void scopeTimes.get(event.block_number).then((value) => {
          if (value && !screen.aborted) { time.dateTime = value; time.textContent = `${value} · Block ${event.block_number}`; }
        });
      }
      item.append(element('strong', '', info.title), time, element('p', '', info.description), transactionHash(event.tx_hash, context.deployment.chainId));
      if (info.href) {
        const link = element('a', '', event.audit_id ? 'View audit' : 'View image');
        link.href = info.href;
        link.addEventListener('click', () => drawer?.dialog.close(), { signal: screen });
        item.append(link);
      }
      if (!event.is_read) {
        const action = actionButton('Mark as read');
        action.dataset.notificationControl = `Read ${event.notification_id}`;
        action.addEventListener('click', () => mark(event.notification_id), { signal: screen });
        item.append(action);
      }
      list.append(item);
    }
    const previous = control('Previous notifications', () => change(unread, Math.max(0, offset - PAGE_SIZE)));
    previous.disabled = offset === 0;
    const next = control('Next notifications', () => change(unread, offset + PAGE_SIZE));
    next.disabled = data.items.length < PAGE_SIZE || (unread && offset + PAGE_SIZE >= data.unread_count);
    body.append(list);
    if (focusName) ([...body.querySelectorAll('[data-notification-control]')].find((btn) => btn.dataset.notificationControl === focusName) ?? drawer.close).focus();
  }

  function mark(id) {
    drawer.body.querySelectorAll('button').forEach((btn) => { btn.disabled = true; });
    void poll.mark(id);
  }

  bell.addEventListener('click', () => {
    drawer = modal('Notifications');
    drawer.dialog.classList.add('notification-drawer');
    drawer.dialog.addEventListener('close', () => { frame?.abort(); drawer = null; if (!signal.aborted) bell.focus(); }, { once: true });
    render();
    if (!unavailable) void poll.refresh();
  }, { signal });
  signal.addEventListener('abort', () => {
    frame?.abort();
    drawer?.body.replaceChildren();
    drawer?.dialog.close();
    drawer = null;
    host.replaceChildren();
  }, { once: true });
  if (!unavailable) void poll.refresh();
}
