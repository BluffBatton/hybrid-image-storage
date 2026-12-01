import { actionMessage } from '../image-contracts.js';
import { eth, fileSize, filterCatalog, imagePath, loadCatalog, VIEW_PAGE_SIZE } from '../images.js';
import { transactionTracker } from '../transaction-ui.js';
import { actionButton, element, field, icon, imageNotice, pageHeading, statusBadge } from '../ui.js';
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

function cache(image) {
  return statusBadge(image.in_ram_cache ? 'healthy' : '', image.in_ram_cache ? 'In RAM Cache' : 'Not Cached');
}

function access(image) {
  if (image.has_access == null) return statusBadge('', 'Sign in to check access');
  return statusBadge(image.has_access ? 'healthy' : '', image.has_access ? 'Accessible' : 'Locked');
}

function price(image) {
  return image.sale.enabled ? eth(image.sale.price_wei) : 'Not for sale';
}

function rowValues(image) {
  const cid = element('code', 'catalog-cid', image.cid);
  cid.title = image.cid;
  return [linkFor(image), element('code', '', '#' + image.image_id), status(image), cache(image), access(image),
    element('span', 'mono', price(image)), element('span', '', fileSize(image.size_bytes) + ' · ' + image.mime_type), cid];
}

function gridCard(image) {
  const card = element('article', 'image-card');
  const thumb = linkFor(image, '');
  thumb.className = image.has_access === true ? 'image-thumb' : 'image-thumb locked';
  thumb.setAttribute('aria-label', 'Open ' + image.title);
  thumb.append(icon(image.has_access === true ? 'image' : 'lock-keyhole'));
  thumb.append(element('span', '', image.has_access === true ? 'Open details to view' : 'Protected image'));
  const body = element('div', 'image-card-body');
  const heading = element('h2');
  heading.append(linkFor(image));
  const badges = element('div', 'image-badges');
  badges.append(status(image), cache(image), access(image));
  const meta = element('p', 'image-card-meta');
  meta.append(element('code', '', '#' + image.image_id), element('span', '', fileSize(image.size_bytes)), element('span', '', image.mime_type));
  const cid = element('code', 'catalog-cid', image.cid);
  cid.title = image.cid;
  body.append(heading, meta, badges, cid, element('p', 'catalog-price mono', price(image)));
  card.append(thumb, body);
  return card;
}

function table(headers, rows) {
  const wrapper = element('div', 'image-table-wrap');
  const table = element('table', 'image-table');
  const thead = element('thead');
  const titles = element('tr');
  for (const header of headers) {
    const cell = element('th', '', header);
    cell.scope = 'col';
    titles.append(cell);
  }
  thead.append(titles);
  const body = element('tbody');
  for (const columns of rows) {
    const row = element('tr');
    for (const value of columns) {
      const cell = element('td');
      cell.append(value);
      row.append(cell);
    }
    body.append(row);
  }
  table.append(thead, body);
  wrapper.append(table);
  return wrapper;
}

function choice(label, values) {
  const select = element('select');
  for (const [value, text] of values) {
    const option = element('option', '', text);
    option.value = value;
    select.append(option);
  }
  return { wrapper: field(label, select), select };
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

  const tracker = transactionTracker(container, chain, context);
  const filters = element('div', 'image-filters');
  const search = element('input');
  search.type = 'search';
  search.placeholder = 'Title, image ID, or CID';
  const statusChoice = choice('On-chain status', [['', 'All statuses'], ['Active', 'Active'], ['Suspended', 'Suspended']]);
  const cacheChoice = choice('RAM cache', [['', 'All cache states'], ['cached', 'In RAM Cache'], ['uncached', 'Not Cached']]);
  const accessChoice = choice('Access', [['', 'All access states'], ['accessible', 'Accessible'], ['locked', 'Locked']]);
  accessChoice.select.disabled = !address;
  const layout = element('div', 'image-segment');
  layout.setAttribute('aria-label', 'Catalog layout');
  const layoutButtons = layoutLabels.map((label) => actionButton(label));
  layout.append(...layoutButtons);
  filters.append(field('Search images', search), statusChoice.wrapper, cacheChoice.wrapper, accessChoice.wrapper, layout);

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
  const pager = element('div', 'image-pager');
  const previous = actionButton('Previous');
  const next = actionButton('Next');
  const count = element('span', 'muted');
  count.setAttribute('aria-live', 'polite');
  pager.append(previous, count, next);
  if (ownerOnly) container.append(metrics, tabs);
  container.append(filters, result, pager);

  let images = [];
  let rights = null;
  let rightsError = false;
  let busy = false;
  let listingError = null;
  let currentPage = 1;
  let grid = !ownerOnly;
  let showingRights = false;

  function ownerActions(image) {
    const actions = element('div', 'image-actions catalog-owner-actions');
    const link = linkFor(image, 'Manage image', 'access');
    const suspended = image.status === 'Suspended';
    const toggle = actionButton(suspended ? 'Activate Image' : 'Suspend Image');
    toggle.addEventListener('click', async () => {
      const method = suspended ? 'activateImage' : 'suspendImage';
      if (await tracker.run(() => chain.ownerAction(method, image.image_id), [toggle])) await load();
    });
    actions.append(link, toggle);
    return actions;
  }

  function render() {
    if (signal.aborted) return;
    filters.hidden = showingRights;
    pager.hidden = busy || showingRights || Boolean(listingError);
    imagesTab.setAttribute('aria-pressed', String(!showingRights));
    grantsTab.setAttribute('aria-pressed', String(showingRights));
    layoutButtons.forEach((button, index) => button.setAttribute('aria-pressed', String(grid === (index === 0))));
    if (busy) {
      const loading = imageNotice('Loading image metadata…');
      loading.classList.add('catalog-loading');
      result.replaceChildren(loading);
      return;
    }
    if (listingError) {
      result.replaceChildren(imageNotice(listingError, 'failed'));
      return;
    }
    if (showingRights) {
      if (!rights?.length) {
        result.replaceChildren(imageNotice(rightsError ? 'Access rights could not be read. Refresh to retry.' :
          rights ? 'No current access grants or purchases.' : 'Reading access permissions from the blockchain…'));
        return;
      }
      const rows = rights.map((right) => {
        const image = images.find((image) => image.image_id === right.imageId);
        const revoke = actionButton('Revoke Access');
        revoke.addEventListener('click', async () => {
          if (await tracker.run(() => chain.ownerAction('revokeAccess', right.imageId, right.address), [revoke])) await load();
        });
        return [linkFor(image), element('code', '', right.address), right.purchased ? 'Purchased' : 'Granted',
          statusBadge(right.active ? 'healthy' : 'degraded', right.active ? 'Active' : 'Temporarily inactive'), revoke];
      });
      result.replaceChildren(table(['Image', 'Wallet', 'Permission', 'Current access', 'Action'], rows));
      return;
    }

    const filtered = filterCatalog(images, {
      search: search.value, status: statusChoice.select.value, cache: cacheChoice.select.value, access: accessChoice.select.value,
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
      for (const image of view.items) {
        const card = gridCard(image);
        if (ownerOnly) card.querySelector('.image-card-body').append(ownerActions(image));
        gridNode.append(card);
      }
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
    result.replaceChildren(table(headers, rows));
  }

  async function load() {
    if (busy || signal.aborted) return;
    busy = true;
    refresh.disabled = true;
    if (ownerOnly) downloads.value.textContent = 'Loading…';
    listingError = null;
    render();
    try {
      images = await loadCatalog(api, { ...context, owner: ownerOnly ? address : null,
        onOwnerStats: ownerOnly ? (count) => { downloads.value.textContent = count ?? 'Unavailable'; } : undefined });
      if (ownerOnly) {
        owned.value.textContent = String(images.length);
        rights = null;
        rightsError = false;
        grants.value.textContent = '—';
        withdraw.disabled = true;
        const [freshBalance, freshRights] = await Promise.allSettled([chain.balance(), chain.accessRights(images)]);
        signal.throwIfAborted();
        balance.value.textContent = freshBalance.status === 'fulfilled' ? eth(freshBalance.value.amount) : 'Unavailable';
        balance.node.title = freshBalance.value?.paused ? 'Access Payment is paused.' : '';
        withdraw.disabled = !freshBalance.value?.amount || freshBalance.value.paused;
        rightsError = freshRights.status === 'rejected';
        rights = rightsError ? null : freshRights.value;
        grants.value.textContent = rightsError ? 'Unavailable' : String(rights.filter((right) => right.active).length);
      }
    } catch (error) {
      if (ownerOnly) downloads.value.textContent = 'Unavailable';
      listingError = error?.name === 'ApiError' ? error.message : actionMessage(error);
    } finally {
      busy = false;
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
  withdraw.addEventListener('click', async () => {
    if (await tracker.run(chain.withdraw, [withdraw])) await load();
  });
  void load();
}

