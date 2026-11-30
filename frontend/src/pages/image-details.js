import { formatEther } from 'ethers';
import { networkName } from '../config.js';
import { actionMessage, ImageActionError, recipientAddress, salePrice } from '../image-contracts.js';
import { eth, fileSize, imagePath, readImage, sameAddress } from '../images.js';
import { downloadVerified, sha256, STORAGE_SOURCES, verifyHashes } from '../integrity.js';
import { transactionTracker } from '../transaction-ui.js';
import { mountAuditRecords } from './audit.js';
import { mountImageForecast } from './predictions.js';
import { actionButton, copyButton, element, field, icon, imageNotice, modal, pageHeading, statusBadge } from '../ui.js';

const tabs = [['details', 'Details'], ['access', 'Access'], ['predictions', 'Predictions'], ['audit', 'Audit']];
const PREVIEW_CHECK_MS = 4_000;
const extensions = { 'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp' };

function addMetadata(list, label, value, { copy = false, mono = false } = {}) {
  const item = element('div', 'image-data-item');
  item.append(element('dt', '', label));
  const data = element('dd');
  data.append(element(mono ? 'code' : 'span', '', value));
  if (copy) data.append(copyButton(label, value));
  item.append(data);
  list.append(item);
}

function storageBadge(label, value) {
  return statusBadge(value === true ? 'healthy' : value == null ? 'degraded' : '',
    value === true ? label + ' · Available' : value == null ? label + ' · Unknown' : label + ' · Unavailable');
}

function integrityResult(result) {
  const note = element('section', 'integrity-result');
  note.dataset.state = result.match ? 'confirmed' : 'failed';
  note.setAttribute('role', 'status');
  note.append(element('strong', '', result.match ? 'Integrity Verified (MATCH)' : 'Integrity Check Failed (SHA-256 MISMATCH)'));
  const hashes = element('dl', 'image-metadata');
  addMetadata(hashes, 'Browser SHA-256', result.computed, { mono: true });
  addMetadata(hashes, 'On-chain SHA-256', result.onChain, { mono: true });
  if (result.reported !== undefined) addMetadata(hashes, 'Response SHA-256', result.reported || 'Missing', { mono: true });
  if (result.storageSource !== undefined) addMetadata(hashes, 'Storage source', STORAGE_SOURCES[result.storageSource] ?? 'Unknown');
  note.append(hashes);
  return note;
}

export function mountImageDetails(container, route, view) {
  const { api, chain, context } = view;
  const { address, signal, deployment } = context;
  const id = route.imageId;
  const tab = route.tab ?? 'details';
  const header = element('header', 'view-header image-view-header');
  const back = element('a', 'button secondary', 'Back to Image Library');
  back.href = '#/library';
  const navigation = element('div', 'image-actions');
  const reload = actionButton('Refresh');
  reload.hidden = !deployment;
  navigation.append(reload, back);
  header.append(pageHeading('Image Details', 'Image #' + id), navigation);
  container.replaceChildren(header);
  if (!deployment) {
    container.append(imageNotice('Waiting for the active deployment.'));
    return;
  }

  const tracker = transactionTracker(container, chain, context);
  const nav = element('nav', 'image-tabs');
  nav.setAttribute('aria-label', 'Image details views');
  for (const [value, label] of tabs) {
    const link = element('a', 'button secondary', label);
    link.href = imagePath(id, value);
    if (tab === value) link.setAttribute('aria-current', 'page');
    nav.append(link);
  }
  const content = element('div');
  container.append(nav, content);
  if (tab === 'audit') {
    const refreshAudit = mountAuditRecords(content, view, { relatedImage: id });
    if (refreshAudit) reload.addEventListener('click', refreshAudit, { signal });
    else reload.disabled = true;
    return;
  }
  if (tab === 'predictions') {
    const refreshForecast = mountImageForecast(content, id, view);
    reload.addEventListener('click', refreshForecast, { signal });
    return;
  }

  let metadata;
  let chainState;
  let previewUrl;
  let downloading = false;
  let polling = false;
  let refreshing = false;
  const downloadStatus = element('div', 'image-download-status');
  const fileStatus = element('div', 'image-download-status');
  const preview = element('img', 'verified-image');
  preview.hidden = true;
  const download = actionButton('Download & Verify SHA-256', 'primary');
  download.addEventListener('click', () => void handleDownload());

  function clearPreview(clearStatus = true) {
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = null;
    preview.removeAttribute('src');
    preview.hidden = true;
    if (clearStatus) downloadStatus.replaceChildren();
  }

  const owner = () => sameAddress(chainState?.owner, address);
  const mayDownload = () => Boolean(address && chainState?.access === true);

  async function refreshChain() {
    try {
      const next = await chain.read(id);
      signal.throwIfAborted();
      chainState = next;
    } catch (error) {
      if (signal.aborted) return;
      chainState = null;
    }
    if (!mayDownload() && previewUrl) clearPreview();
  }

  async function refresh() {
    if (refreshing || signal.aborted) return;
    refreshing = reload.disabled = true;
    try {
      metadata = await readImage(api, id, context);
      await refreshChain();
      render();
    } catch (error) {
      clearPreview();
      if (!signal.aborted) content.replaceChildren(imageNotice(error?.name === 'ApiError' ? error.message :
        'Image details could not be loaded.', 'failed'));
    } finally {
      refreshing = reload.disabled = false;
    }
  }
  reload.addEventListener('click', () => void refresh());

  function render() {
    if (signal.aborted || !metadata) return;
    const notices = [];
    if (!chainState) notices.push(imageNotice('Direct contract reads are unavailable. Reconnect to the active network to use image actions.', 'failed'));
    else if (chainState.registryPaused || chainState.paymentPaused) {
      const paused = [chainState.registryPaused && 'Image Registry', chainState.paymentPaused && 'Access Payment'].filter(Boolean);
      notices.push(imageNotice(paused.join(' and ') + ' paused', 'pending'));
    }
    content.replaceChildren(...notices, tab === 'access' ? renderAccess() : renderDetails());
  }

  function renderDetails() {
    const view = element('div', 'image-details-grid');
    const main = element('section', 'image-panel');
    main.append(element('h2', '', metadata.title));
    const list = element('dl', 'image-metadata');
    const currentStatus = chainState?.status ?? metadata.status;
    const selling = chainState?.sale ?? metadata.sale.enabled;
    const currentPrice = chainState?.price ?? metadata.sale.price_wei;
    const registeredAt = chainState ? new Date(Number(chainState.registeredAt) * 1_000).toISOString() : metadata.registered_at;
    addMetadata(list, 'Image ID', id, { mono: true });
    addMetadata(list, 'Owner', chainState?.owner ?? metadata.owner, { copy: true, mono: true });
    addMetadata(list, 'On-chain status', currentStatus);
    addMetadata(list, 'IPFS CID', chainState?.cid ?? metadata.cid, { copy: true, mono: true });
    addMetadata(list, 'SHA-256', chainState?.originalHash ?? metadata.original_hash, { copy: true, mono: true });
    addMetadata(list, 'Size', fileSize(metadata.size_bytes));
    addMetadata(list, 'MIME', metadata.mime_type);
    addMetadata(list, 'Price', selling ? eth(currentPrice) : 'Not for sale', { mono: true });
    addMetadata(list, 'Created at', new Date(registeredAt).toLocaleString());
    main.append(list, element('h3', 'storage-heading', 'Storage Layers'));
    const layers = element('div', 'image-badges');
    layers.append(storageBadge('IPFS', metadata.in_ipfs), storageBadge('Cold Storage', metadata.in_cold_storage),
      statusBadge(metadata.in_ram_cache ? 'healthy' : '', metadata.in_ram_cache ? 'In RAM Cache' : 'Not Cached'));
    main.append(layers);

    const tools = element('section', 'image-panel image-tools');
    const statusLabel = !address ? 'Sign in to check access' : !chainState ? 'Access could not be verified' :
      mayDownload() ? 'Accessible' : 'Locked';
    const status = statusBadge(mayDownload() ? 'healthy' : '', statusLabel);
    download.disabled = downloading || !mayDownload();
    download.title = mayDownload() ? '' : 'Confirmed current access is required to download';
    const purchase = actionButton('Purchase Access');
    purchase.disabled = !address || !chainState || mayDownload() || !selling ||
      currentStatus !== 'Active' || Boolean(chainState?.registryPaused || chainState?.paymentPaused);
    purchase.addEventListener('click', () => void showPurchase(purchase));
    const buttons = element('div', 'image-actions');
    buttons.append(download, purchase);
    tools.append(element('h2', '', 'Image access'), status);
    if (!mayDownload()) {
      const placeholder = element('div', 'image-thumb locked');
      placeholder.append(icon('lock-keyhole'), element('span', '', 'Protected image'));
      tools.append(placeholder, element('p', 'muted', address ? 'Download requires current on-chain access.' : 'Sign in with your wallet to purchase or download.'));
    }
    tools.append(buttons, preview, downloadStatus);
    const verify = element('section', 'verify-local');
    verify.append(element('h3', '', 'Verify Local File'));
    const input = element('input');
    input.type = 'file';
    input.id = 'verify-local-file';
    input.disabled = !chainState;
    let selection = 0;
    input.addEventListener('change', async () => {
      const file = input.files[0];
      const version = ++selection;
      fileStatus.replaceChildren();
      if (!file) return;
      fileStatus.append(imageNotice('Computing SHA-256…'));
      try {
        const [computed, onChain] = await Promise.all([sha256(file), chain.originalHash(id)]);
        if (signal.aborted || version !== selection || !input.isConnected) return;
        fileStatus.replaceChildren(integrityResult({ match: verifyHashes(computed, onChain), computed, onChain }));
      } catch {
        if (!signal.aborted && version === selection && input.isConnected) {
          fileStatus.replaceChildren(imageNotice('The file or on-chain SHA-256 could not be read.', 'failed'));
        }
      }
    });
    verify.append(field('Choose a file to verify in this browser', input), fileStatus);
    tools.append(verify);
    view.append(main, tools);
    return view;
  }

  function renderAccess() {
    const panel = element('section', 'image-panel owner-actions');
    panel.append(element('h2', '', 'Manage image access'));
    if (!owner()) {
      panel.append(imageNotice('Only the current on-chain owner can manage this image.'));
      return panel;
    }
    const changeAvailable = chainState.status === 'Active' && !chainState.registryPaused && !chainState.paymentPaused;
    const sale = element('form', 'form-stack owner-form');
    sale.append(element('h3', '', 'Sale terms'));
    const price = element('input');
    price.id = 'sale-price';
    price.inputMode = 'decimal';
    price.value = formatEther(chainState.price);
    const enabled = element('input');
    enabled.id = 'sale-enabled';
    enabled.type = 'checkbox';
    enabled.checked = chainState.sale;
    const save = actionButton('Set Sale', 'primary');
    save.type = 'submit';
    save.disabled = !changeAvailable;
    sale.addEventListener('submit', (event) => {
      event.preventDefault();
      const listed = enabled.checked;
      void ownerOperation(() => chain.ownerAction('setSale', id, salePrice(price.value, listed), listed), [save, price, enabled]);
    });
    sale.append(field('Price (ETH)', price), field('Enable sale', enabled), save);

    const access = element('form', 'form-stack owner-form');
    access.append(element('h3', '', 'Wallet permission'));
    const recipient = element('input');
    recipient.id = 'access-wallet';
    recipient.required = true;
    recipient.maxLength = 42;
    recipient.placeholder = '0x…';
    const grant = actionButton('Grant Access', 'primary');
    const revoke = actionButton('Revoke Access');
    grant.disabled = !changeAvailable;
    const actions = element('div', 'image-actions');
    actions.append(grant, revoke);
    const change = (method) => void ownerOperation(() =>
      chain.ownerAction(method, id, recipientAddress(recipient.value)), [grant, revoke, recipient]);
    grant.addEventListener('click', () => change('grantAccess'));
    revoke.addEventListener('click', () => change('revokeAccess'));
    access.addEventListener('submit', (event) => event.preventDefault());
    access.append(field('Wallet address', recipient), actions);

    const lifecycle = element('section', 'form-stack owner-form');
    lifecycle.append(element('h3', '', 'On-chain status'));
    const toggle = actionButton(chainState.status === 'Active' ? 'Suspend Image' : 'Activate Image');
    toggle.disabled = chainState.registryPaused;
    toggle.addEventListener('click', () => void ownerOperation(() =>
      chain.ownerAction(chainState.status === 'Active' ? 'suspendImage' : 'activateImage', id), [toggle]));
    lifecycle.append(statusBadge(chainState.status === 'Active' ? 'healthy' : 'degraded', chainState.status), toggle);
    panel.append(sale, access, lifecycle);
    return panel;
  }

  async function ownerOperation(send, controls) {
    if (await tracker.run(send, controls)) await refresh();
  }

  async function showPurchase(button) {
    button.disabled = true;
    try {
      const quotedPrice = await chain.quote(id);
      signal.throwIfAborted();
      const { dialog, body } = modal('Confirm purchase');
      const info = element('dl', 'image-metadata');
      addMetadata(info, 'Image', `${metadata.title} (#${id})`);
      addMetadata(info, 'Network', `${networkName(deployment.chainId)} (${deployment.chainId})`);
      addMetadata(info, 'Price', eth(quotedPrice), { mono: true });
      const confirm = actionButton('Confirm Purchase', 'primary');
      confirm.addEventListener('click', async () => {
        dialog.close();
        if (await tracker.run(() => chain.purchase(id, quotedPrice), [download, button])) {
          await refresh();
          if (!mayDownload()) tracker.report('failed', 'The transaction confirmed, but current access could not be verified.');
        } else await refresh();
      }, { once: true });
      signal.addEventListener('abort', () => dialog.close(), { once: true });
      body.append(info, confirm);
    } catch (error) {
      tracker.report('failed', actionMessage(error, chain.contracts), null);
      if (!signal.aborted) await refresh();
    } finally {
      button.disabled = false;
    }
  }

  async function handleDownload() {
    if (downloading || !mayDownload() || signal.aborted) return;
    downloading = true;
    download.disabled = true;
    clearPreview();
    downloadStatus.replaceChildren(imageNotice('Downloading and checking SHA-256…'));
    try {
      const result = await downloadVerified(api, chain, { imageId: id, address, signal });
      signal.throwIfAborted();
      downloadStatus.replaceChildren(integrityResult(result));
      if (!result.match) return;
      previewUrl = URL.createObjectURL(result.blob);
      preview.src = previewUrl;
      preview.alt = metadata.title;
      preview.hidden = false;
      const save = element('a');
      save.href = previewUrl;
      const filename = metadata.title.replace(/[^\p{L}\p{N} -]/gu, '').trim() || 'image-' + id;
      save.download = `${filename}.${extensions[result.blob.type]}`;
      document.body.append(save);
      save.click();
      save.remove();
      if (result.storageSource === 'ram_cache' || result.storageSource === 'ipfs') {
        void refreshStorage();
      }
    } catch (error) {
      if (!signal.aborted) {
        clearPreview();
        const denied = error?.status === 403 || error?.message?.startsWith('Access denied');
        if (denied && chainState) {
          chainState.access = false;
          render();
        }
        downloadStatus.replaceChildren(imageNotice(error?.name === 'ApiError' || denied ?
          error.message : 'The image could not be safely downloaded. Try again.', 'failed'));
      }
    } finally {
      downloading = false;
      download.disabled = !mayDownload();
    }
  }

  async function refreshStorage() {
    try {
      const latest = await readImage(api, id, context);
      if (!signal.aborted && latest.in_ram_cache !== metadata.in_ram_cache) {
        metadata = latest;
        render();
      }
    } catch {
      // The storage labels can be refreshed without repeating the download.
    }
  }

  async function checkPreview() {
    if (!address || !chainState || polling || refreshing || downloading || signal.aborted || tab !== 'details') return;
    polling = true;
    const initial = chainState;
    try {
      const access = await chain.hasAccess(id, address);
      if (!signal.aborted && chainState === initial && access !== initial.access) {
        chainState.access = access;
        if (!access) clearPreview();
        render();
        void refresh();
      }
    } catch {
      if (!signal.aborted && chainState === initial) {
        clearPreview();
        chainState = null;
        render();
      }
    } finally {
      polling = false;
    }
  }

  const interval = address && tab === 'details' ? setInterval(checkPreview, PREVIEW_CHECK_MS) : null;
  if (interval) {
    window.addEventListener('focus', checkPreview, { signal });
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) clearPreview();
      else void checkPreview();
    }, { signal });
  }
  signal.addEventListener('abort', () => {
    clearInterval(interval);
    clearPreview();
  }, { once: true });
  content.append(imageNotice('Loading image details…'));
  void refresh();
}

