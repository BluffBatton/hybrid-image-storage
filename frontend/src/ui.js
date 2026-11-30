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

export function modal(title) {
  const dialog = element('dialog', 'image-dialog');
  const header = element('header', 'image-dialog-header');
  const close = actionButton('Close');
  header.append(element('h2', '', title), close);
  const body = element('div', 'image-dialog-body');
  dialog.setAttribute('aria-label', title);
  dialog.append(header, body);
  close.addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => dialog.remove(), { once: true });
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
