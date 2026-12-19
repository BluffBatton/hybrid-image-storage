import { actionMessage } from '../image-contracts.js';
import { eth, fileSize, filterCatalog, imagePath, loadCatalog, VIEW_PAGE_SIZE } from '../images.js';
import { transactionTracker } from '../transaction-ui.js';
import { actionButton, cacheBadge, element, field, icon, imageNotice, imageTable, pageControls, pageHeading, selectOptions, statusBadge } from '../ui.js';
import { mountUploadButton } from '../upload.js';

const layoutLabels = ['Grid', 'Table'];

function linkFor(image, text = image.title, tab) {
  const link = element('a', 'image-link', text);
  link.href = imagePath(image.image_id, tab);
  return link;
}

function status(image) {
  return statusBadge(image.status === 'Active' ? 'healthy' : 'degraded', image.status);
}

function catalogCid(image) {
  const cid = element('code', 'catalog-cid', image.cid);
  cid.title = image.cid;
  return cid;
}

function access(image) {
  if (image.has_access == null) return statusBadge('', 'Sign in to check access');
  return statusBadge(image.has_access ? 'healthy' : '', image.has_access ? 'Accessible' : 'Locked');
}

function price(image) {
  return image.sale.enabled ? eth(image.sale.price_wei) : 'Not for sale';
}

function rowValues(image) {
  return [linkFor(image), element('code', '', '#' + image.image_id), status(image), cacheBadge(image), access(image),
    element('span', 'mono', price(image)), element('span', '', fileSize(image.size_bytes) + ' · ' + image.mime_type), catalogCid(image)];
}

function gridCard(image, actions) {
  const card = element('article', 'image-card');
  const accessible = image.has_access === true;
  const thumb = linkFor(image, '');
  thumb.className = accessible ? 'image-thumb' : 'image-thumb locked';
  thumb.setAttribute('aria-label', 'Open ' + image.title);
  thumb.append(icon(accessible ? 'image' : 'lock-keyhole'));
  thumb.append(element('span', '', accessible ? 'Open details to view' : 'Protected image'));
  const body = element('div', 'image-card-body');
  const heading = element('h2');
  heading.append(linkFor(image));
  const badges = element('div', 'image-badges');
  badges.append(status(image), cacheBadge(image), access(image));
  const meta = element('p', 'image-card-meta');
  meta.append(element('code', '', '#' + image.image_id), element('span', '', fileSize(image.size_bytes)), element('span', '', image.mime_type));
  body.append(heading, meta, badges, catalogCid(image), element('p', 'catalog-price mono', price(image)));
  if (actions) body.append(actions);
  card.append(thumb, body);
  return card;
}

function metric(label, description) {
  const node = element('section', 'image-metric');
  const value = element('strong', 'mono', '—');
  node.append(element('h2', '', label), value);
  if (description) node.append(element('p', 'muted', description));
  return { node, value };
}

export function pageOf(images, current) {
  const pages = Math.max(1, Math.ceil(images.length / VIEW_PAGE_SIZE));
  const number = Math.min(Math.max(current, 1), pages);
  return { pages, number, items: images.slice((number - 1) * VIEW_PAGE_SIZE, number * VIEW_PAGE_SIZE) };
}

export function mountCatalog(container, state, ownerOnly = false) {
  const { api, chain, context } = state;
  const { address, signal, deployment } = context;
  const header = element('header', 'view-header image-view-header');
  header.append(pageHeading(ownerOnly ? 'My Images' : 'Image Library',
    ownerOnly ? 'Manage your registered images and wallet permissions.' : 'Browse registered image metadata and check access.'));
  const toolbar = element('div', 'image-actions');
  const refresh = actionButton('Refresh');
  const upload = deployment && mountUploadButton(state, { onUploaded: load });
  toolbar.append(refresh);
  if (upload) toolbar.append(upload);
  header.append(toolbar);
  container.replaceChildren(header);

  if (!deployment || (ownerOnly && !address)) {
    refresh.hidden = true;
    container.append(imageNotice(!deployment ? 'Waiting for the active deployment.' : 'Sign in with your wallet to view your images.'));
    return;
  }

  const tracker = transactionTracker(container, chain, context, load);
  const filters = element('div', 'image-filters');
  const search = element('input');
  search.type = 'search';
  search.placeholder = 'Title, image ID, or CID';
  const statusChoice = selectOptions([['', 'All statuses'], ['Active', 'Active'], ['Suspended', 'Suspended']]);
  const cacheChoice = selectOptions([['', 'All cache states'], ['cached', 'In RAM Cache'], ['uncached', 'Not Cached']]);
  const accessChoice = selectOptions([['', 'All access states'], ['accessible', 'Accessible'], ['locked', 'Locked']]);
  accessChoice.disabled = !address;
  const layout = element('div', 'image-segment');
  layout.setAttribute('aria-label', 'Catalog layout');
  const layoutButtons = layoutLabels.map((label) => actionButton(label));
  layout.append(...layoutButtons);
  filters.append(field('Search images', search), field('On-chain status', statusChoice), field('RAM cache', cacheChoice), field('Access', accessChoice), layout);

  const tabs = element('nav', 'image-tabs');
  tabs.setAttribute('aria-label', 'Owner views');
  const imagesTab = actionButton('Images');
  const grantsTab = actionButton('Access Rights');
  tabs.append(imagesTab, grantsTab);
  const owned = metric('My Images');
  const downloads = metric('Total Downloads of My Images', 'Successful server deliveries of all your images, regardless of whether the file was saved locally.');
  const balance = metric('Withdrawable Balance');
  const grants = metric('Active Access Grants');
  downloads.value.textContent = 'Unavailable';
  const withdraw = actionButton('Withdraw ETH', 'primary');
  withdraw.disabled = true;
  balance.node.append(withdraw);
  const metrics = element('div', 'image-metrics');
  metrics.append(owned.node, downloads.node, balance.node, grants.node);
  const result = element('div', 'catalog-result');
  const { pager, previous, count, next } = pageControls();
  count.setAttribute('aria-live', 'polite');
  if (ownerOnly) container.append(metrics, tabs);
  container.append(filters, result, pager);

  let images = [];
  let rights;
  let listingError = null;
  let currentPage = 1;
  let grid = !ownerOnly;
  let showingRights = false;

  function ownerActions(image) {
    const actions = element('div', 'image-actions catalog-owner-actions');
    const link = linkFor(image, 'Manage image', 'access');
    actions.append(link, tracker.statusButton(image.image_id, image.status !== 'Suspended'));
    return actions;
  }

  function renderRights() {
    if (!rights?.length) {
      result.replaceChildren(imageNotice(rights === null ? 'Access rights could not be read. Refresh to retry.' :
        rights ? 'No current access grants or purchases.' : 'Reading access permissions from the blockchain…'));
      return;
    }
    const byId = new Map(images.map((image) => [image.image_id, image]));
    const rows = rights.map((right) => {
      const image = byId.get(right.imageId);
      const revoke = actionButton('Revoke Access');
      revoke.addEventListener('click', () => void tracker.runAndRefresh(
        () => chain.ownerAction('revokeAccess', right.imageId, right.address), [revoke]));
      return [linkFor(image), element('code', '', right.address), right.purchased ? 'Purchased' : 'Granted',
        statusBadge(right.active ? 'healthy' : 'degraded', right.active ? 'Active' : 'Temporarily inactive'), revoke];
    });
    result.replaceChildren(imageTable(['Image', 'Wallet', 'Permission', 'Current access', 'Action'], rows));
  }

  function render() {
    if (signal.aborted) return;
    filters.hidden = showingRights;
    pager.hidden = refresh.disabled || showingRights || Boolean(listingError);
    imagesTab.setAttribute('aria-pressed', String(!showingRights));
    grantsTab.setAttribute('aria-pressed', String(showingRights));
    layoutButtons.forEach((button, index) => button.setAttribute('aria-pressed', String(grid === (index === 0))));
    if (refresh.disabled) {
      const loading = imageNotice('Loading image metadata…');
      loading.classList.add('catalog-loading');
      result.replaceChildren(loading);
      return;
    }
    if (listingError) {
      result.replaceChildren(imageNotice(listingError, 'failed'));
      return;
    }
    if (showingRights) return renderRights();

    const filtered = filterCatalog(images, {
      search: search.value, status: statusChoice.value, cache: cacheChoice.value, access: accessChoice.value,
    });
    const view = pageOf(filtered, currentPage);
    currentPage = view.number;
    previous.disabled = currentPage === 1;
    next.disabled = currentPage === view.pages;
    count.textContent = `Page ${currentPage} of ${view.pages} · ${filtered.length} ${filtered.length === 1 ? 'image' : 'images'}`;
    pager.hidden = !filtered.length;
    if (!filtered.length) {
      result.replaceChildren(imageNotice(images.length ? 'No images match these filters.' :
        ownerOnly ? 'No images registered yet.' : 'No images have been registered in this deployment.'));
      if (ownerOnly && !images.length && upload) {
        result.append(mountUploadButton(state, { small: true, onUploaded: load }));
      }
      return;
    }
    if (grid) {
      const gridNode = element('div', 'image-grid');
      for (const image of view.items) gridNode.append(gridCard(image, ownerOnly ? ownerActions(image) : null));
      result.replaceChildren(gridNode);
      return;
    }
    const rows = view.items.map((image) => {
      const values = rowValues(image);
      if (ownerOnly) values.push(ownerActions(image));
      return values;
    });
    const headers = ['Title', 'ID', 'On-chain status', 'RAM cache', 'Access', 'Price', 'File', 'CID'];
    if (ownerOnly) headers.push('Actions');
    result.replaceChildren(imageTable(headers, rows));
  }

  async function load() {
    if (refresh.disabled || signal.aborted) return;
    refresh.disabled = true;
    if (ownerOnly) downloads.value.textContent = 'Loading…';
    listingError = null;
    render();
    try {
      images = await loadCatalog(api, { ...context, owner: ownerOnly ? address : null,
        onOwnerStats: ownerOnly ? (count) => { downloads.value.textContent = count ?? 'Unavailable'; } : undefined });
      if (ownerOnly) {
        owned.value.textContent = String(images.length);
        rights = undefined;
        grants.value.textContent = '—';
        withdraw.disabled = true;
        const [freshBalance, freshRights] = await Promise.allSettled([chain.balance(), chain.accessRights(images)]);
        signal.throwIfAborted();
        balance.value.textContent = freshBalance.status === 'fulfilled' ? eth(freshBalance.value.amount) : 'Unavailable';
        balance.node.title = freshBalance.value?.paused ? 'Access Payment is paused.' : '';
        withdraw.disabled = !freshBalance.value?.amount || freshBalance.value.paused;
        rights = freshRights.status === 'rejected' ? null : freshRights.value;
        grants.value.textContent = rights === null ? 'Unavailable' : String(rights.filter((right) => right.active).length);
      }
    } catch (error) {
      if (ownerOnly) downloads.value.textContent = 'Unavailable';
      listingError = actionMessage(error);
    } finally {
      refresh.disabled = false;
      render();
    }
  }

  refresh.addEventListener('click', load);
  filters.addEventListener('input', () => { currentPage = 1; render(); });
  previous.addEventListener('click', () => { currentPage -= 1; render(); });
  next.addEventListener('click', () => { currentPage += 1; render(); });
  layoutButtons.forEach((button, index) => button.addEventListener('click', () => { grid = index === 0; render(); }));
  imagesTab.addEventListener('click', () => { showingRights = false; render(); });
  grantsTab.addEventListener('click', () => { showingRights = true; render(); });
  withdraw.addEventListener('click', () => void tracker.runAndRefresh(chain.withdraw, [withdraw]));
  void load();
}

