import {
  createElement, Activity, Bell, Box, ChartColumn, ChartNoAxesCombined, ChevronDown, CircleAlert,
  Cpu, Database, FileQuestionMark, FolderLock, Image, Images, Layers, LayoutDashboard,
  LockKeyhole, LogOut, Network, Radio, RefreshCw, Server, ShieldCheck, Wallet,
} from 'lucide';

const icons = {
  activity: Activity, bell: Bell, box: Box, 'chart-column': ChartColumn, 'chart-no-axes-combined': ChartNoAxesCombined,
  'chevron-down': ChevronDown, 'circle-alert': CircleAlert, cpu: Cpu, database: Database,
  'file-question-mark': FileQuestionMark, 'folder-lock': FolderLock, image: Image, images: Images, layers: Layers,
  'layout-dashboard': LayoutDashboard, 'lock-keyhole': LockKeyhole, 'log-out': LogOut, network: Network, radio: Radio,
  'refresh-cw': RefreshCw, server: Server, 'shield-check': ShieldCheck, wallet: Wallet,
};

export function element(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

export function icon(name) {
  return createElement(icons[name], { class: 'icon', 'stroke-width': 1.75, 'aria-hidden': 'true', focusable: 'false' });
}

export function statusBadge(state, text) {
  const badge = element('span', 'status-badge');
  badge.dataset.state = state;
  badge.append(element('span', 'status-dot'), element('span', '', text));
  return badge;
}

export function pageHeading(title, description) {
  const header = element('div', 'page-heading');
  const heading = element('h1', '', title);
  heading.tabIndex = -1;
  header.append(heading);
  if (description) header.append(element('p', 'page-description', description));
  return header;
}

export function actionButton(text, kind = 'secondary') {
  const button = element('button', 'button ' + kind, text);
  button.type = 'button';
  return button;
}

export function submitButton(text, kind = 'primary') {
  const button = actionButton(text, kind);
  button.type = 'submit';
  return button;
}

export function selectOptions(values) {
  const select = element('select');
  for (const [value, text] of values) {
    const option = element('option', '', text);
    option.value = value;
    select.append(option);
  }
  return select;
}

export function pageControls() {
  const pager = element('div', 'image-pager');
  const previous = actionButton('Previous');
  const next = actionButton('Next');
  const count = element('span', 'muted');
  pager.append(previous, count, next);
  return { pager, previous, count, next };
}

export function cacheBadge(image) {
  return statusBadge(image.in_ram_cache ? 'healthy' : '', image.in_ram_cache ? 'In RAM Cache' : 'Not Cached');
}

export function imageTable(headers, rows, name) {
  const wrapper = element('div', 'image-table-wrap');
  const table = element('table', 'image-table');
  if (name) {
    wrapper.classList.add('ml-table-wrap');
    wrapper.tabIndex = 0;
    wrapper.setAttribute('role', 'region');
    wrapper.setAttribute('aria-label', name);
    table.classList.add('ml-table');
    table.setAttribute('aria-label', name);
  }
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
      cell.append(name ? value ?? 'Unavailable' : value);
      tr.append(cell);
    }
    body.append(tr);
  }
  table.append(thead, body);
  wrapper.append(table);
  return wrapper;
}

export function field(label, input) {
  const wrapper = element('label', 'image-field');
  wrapper.append(element('span', '', label), input);
  return wrapper;
}

export function copyButton(label, value) {
  const button = actionButton('Copy ' + label);
  button.classList.add('copy-button');
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(value);
      button.textContent = 'Copied';
    } catch {
      button.textContent = 'Copy unavailable';
    }
  });
  return button;
}

export function modal(title, signal) {
  const dialog = element('dialog', 'image-dialog');
  const header = element('header', 'image-dialog-header');
  const close = actionButton('Close');
  header.append(element('h2', '', title), close);
  const body = element('div', 'image-dialog-body');
  dialog.setAttribute('aria-label', title);
  dialog.append(header, body);
  const dismiss = () => dialog.close();
  close.addEventListener('click', dismiss);
  signal?.addEventListener('abort', dismiss, { once: true });
  dialog.addEventListener('close', () => {
    signal?.removeEventListener('abort', dismiss);
    dialog.remove();
  }, { once: true });
  document.body.append(dialog);
  dialog.showModal();
  return { dialog, body, close };
}

export function imageNotice(text, state = '') {
  const note = element('p', 'image-notice', text);
  note.dataset.state = state;
  note.setAttribute('role', 'status');
  return note;
}
