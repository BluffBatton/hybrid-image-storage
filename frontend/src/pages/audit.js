import { auditWindow, filterAudits, modelVersionLabel, reportHashResult, txHref } from '../audit.js';
import { imageId, mlError } from '../ml.js';
import { dataGrid, mlTable, panel } from '../ml-ui.js';
import { actionButton, copyButton, element, field, imageNotice, pageHeading } from '../ui.js';

export function transactionHash(hash, network) {
  const wrapper = element('div', 'ml-hash');
  if (!/^0x[0-9a-f]{64}$/i.test(hash ?? '')) { wrapper.textContent = 'Unavailable'; return wrapper; }
  wrapper.append(element('code', '', hash), copyButton('transaction hash', hash));
  const href = txHref(network, hash);
  if (href) {
    const link = element('a', '', 'View on Etherscan');
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    wrapper.append(link);
  }
  return wrapper;
}

function dateTime(seconds) {
  return seconds <= 8_640_000_000_000n ? new Date(Number(seconds) * 1000).toISOString() : `${seconds} Unix seconds`;
}

function modelFilter(value) {
  const candidate = value.trim();
  if (candidate && !/^0x[0-9a-f]{64}$/i.test(candidate) && !/^[\x20-\x7e]{1,24}$/.test(candidate)) {
    throw new Error('Enter a full bytes32 hex value or a legacy model label.');
  }
  return candidate;
}

function reportControls(record, container, { api, ledger, context }, signal) {
  const controls = panel('Verify audit report', 'Web Crypto compares the original report bytes or a chosen local copy with the current on-chain report hash.');
  const ipfs = actionButton('Verify IPFS Report SHA-256', 'primary');
  const picker = element('input'); picker.type = 'file';
  const local = actionButton('Verify Local Report'); local.disabled = true;
  const result = element('div', 'ml-workspace'); result.setAttribute('aria-live', 'polite');
  const actions = element('div', 'image-toolbar');
  actions.append(ipfs, field('Local report file', picker), local);
  controls.append(actions, result);
  container.append(controls);
  const validUri = /^ipfs:\/\/(?:Qm[1-9A-HJ-NP-Za-km-z]{44}|b[a-z2-7]{8,127}|z[1-9A-HJ-NP-Za-km-z]{8,127})$/;
  ipfs.disabled = !validUri.test(record.reportURI);
  if (ipfs.disabled) result.append(imageNotice('The on-chain report URI is not a supported IPFS CID.', 'error'));
  picker.addEventListener('change', () => { local.disabled = !picker.files?.length; }, { signal });

  async function run(readBytes) {
    ipfs.disabled = local.disabled = picker.disabled = true;
    result.replaceChildren(imageNotice('Reading the on-chain hash and verifying bytes…'));
    try {
      const verification = await reportHashResult(async () => {
        const [fresh] = await ledger.records([BigInt(record.auditId)], signal);
        return fresh;
      }, readBytes, signal);
      result.replaceChildren(imageNotice(verification.match ? 'MATCH' : 'MISMATCH', verification.match ? 'success' : 'error'),
        dataGrid([['On-chain Report SHA-256', element('code', '', verification.onchain)],
          ['Computed SHA-256', element('code', '', verification.computed)]]));
    } catch (error) {
      if (!signal.aborted) {
        const unavailable = 'Report verification is unavailable. Check RPC and IPFS connectivity.';
        result.replaceChildren(imageNotice(error.status === 503 ? unavailable : mlError(error, unavailable), 'error'));
      }
    } finally {
      ipfs.disabled = !validUri.test(record.reportURI);
      picker.disabled = false;
      local.disabled = !picker.files?.length;
    }
  }
  ipfs.addEventListener('click', () => void run(async () => (await api(`/api/audit/reports/${record.auditId}?format=raw`, { binary: true, signal })).blob), { signal });
  local.addEventListener('click', () => {
    const [file] = picker.files;
    if (file) void run(() => file);
  }, { signal });
}

function recordView(record, target, view, signal) {
  const { ledger, context } = view;
  const model = element('span', '', 'Checking registration…');
  const transaction = element('div', '', 'Finding the matching AuditPublished log…');
  const scaled = record.predictedRequestsScaled;
  const section = panel(`Audit #${record.auditId}`);
  section.append(dataGrid([
    ['Image ID', record.imageId.toString()], ['Model Version', modelVersionLabel(record.modelVersion)],
    ['Model Version Hex', element('code', '', record.modelVersion)], ['Model Registration', model],
    ['Predicted Requests Scaled', scaled.toString()], ['Predicted Requests', `${scaled / 100n}.${String(scaled % 100n).padStart(2, '0')}`],
    ['Cache Decision', record.shouldCache ? 'Cache' : 'Do not cache'], ['Input Data Hash', element('code', '', record.inputDataHash)],
    ['Report Hash', element('code', '', record.reportHash)], ['Report URI', element('code', '', record.reportURI)],
    ['Oracle', element('code', '', record.oracle)], ['Published At', dateTime(record.publishedAt)],
    ['Period Start', dateTime(record.periodStart)], ['Period End', dateTime(record.periodEnd)], ['Transaction', transaction],
  ]));
  target.replaceChildren(section);
  reportControls(record, target, view, signal);
  void ledger.registration(record.modelVersion, signal).then((registered) => {
    if (!signal.aborted) model.textContent = registered ? 'Registered on-chain' : 'Unregistered';
  }).catch(() => { if (!signal.aborted) model.textContent = 'Registration unavailable'; });
  void ledger.publication(record, signal).then((event) => {
    if (!signal.aborted) transaction.replaceChildren(event ? transactionHash(event.hash, context.deployment.chainId) : 'Matching log unavailable');
  }).catch(() => { if (!signal.aborted) transaction.textContent = 'Publication log unavailable'; });
}

export function mountAuditRecords(container, view, { relatedImage, selectedAudit, signal = view.context.signal } = {}) {
  const section = panel(relatedImage ? 'Related Audit Records' : 'ML Audit Records', 'Reads CacheAuditRegistry directly through the active RPC. Filters apply to each scanned ID range.');
  const summary = element('div');
  const list = element('div', 'ml-workspace');
  const details = element('div', 'ml-workspace');
  container.replaceChildren(section, details);
  if (!view.ledger) { section.append(imageNotice('On-chain audit requires a verified deployment.')); return;
  }
  const form = element('form', 'ml-form-fields');
  const image = element('input'); image.inputMode = 'numeric';
  const version = element('input');
  const apply = actionButton('Apply filters'); apply.type = 'submit';
  const newer = actionButton('Newer audits');
  const older = actionButton('Older audits');
  const refresh = actionButton('Refresh audit');
  if (!relatedImage) form.append(field('Image ID', image));
  form.append(field('Model hex or legacy label', version), apply);
  const paging = element('div', 'image-toolbar');
  paging.append(newer, older, refresh);
  section.append(summary, form, paging, list);
  const cursors = [undefined];
  let page = 0;
  let next = null;
  let lookup = selectedAudit;
  let filter = { image: relatedImage, model: '' };
  let pending;
  let selected;

  async function load() {
    pending?.abort();
    selected?.abort();
    pending = new AbortController();
    const operation = AbortSignal.any([signal, pending.signal]);
    list.replaceChildren(imageNotice('Reading on-chain audit records…'));
    details.replaceChildren();
    newer.disabled = older.disabled = true;
    try {
      const data = await view.ledger.summary(operation);
      let ids = auditWindow(data.total, cursors[page]);
      if (lookup) ids = BigInt(lookup) <= data.total ? [BigInt(lookup)] : [];
      const records = ids.length ? await view.ledger.records(ids, operation) : [];
      operation.throwIfAborted();
      const matched = filterAudits(records, filter);
      summary.replaceChildren(dataGrid([['Total Audits', data.total.toString()], ['Active Oracle', element('code', '', data.oracle)],
        ['Contract Status', data.paused ? 'Paused' : 'Active']]));
      const examined = ids.at(-1);
      next = !lookup && examined > 1n ? examined : null;
      newer.disabled = page === 0;
      older.disabled = next === null;
      function select(record) {
        selected?.abort();
        selected = new AbortController();
        recordView(record, details, view, AbortSignal.any([operation, selected.signal]));
      }
      list.replaceChildren(element('p', 'muted', ids.length ? `Scanned audit IDs ${ids[0]}–${examined}.` : 'No audit records in this selection.'));
      if (matched.length) {
        list.append(mlTable(['Audit', 'Image', 'Model Version', 'Cache Decision', ''], matched.map((record) => {
          const show = actionButton(`View audit #${record.auditId}`);
          show.addEventListener('click', () => select(record), { signal: operation });
          return [`#${record.auditId}`, `#${record.imageId}`, element('code', '', record.modelVersion), record.shouldCache ? 'Cache' : 'Do not cache', show];
        }), 'On-chain audit records'));
        if (lookup) select(matched[0]);
      } else list.append(imageNotice(next ? 'No matches in this range. Older ranges remain available.' : 'No matching audit records.'));
    } catch {
      if (!operation.aborted) {
        summary.replaceChildren();
        list.replaceChildren(imageNotice('On-chain audit is unavailable from the active RPC.', 'error'));
      }
    }
  }
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    try {
      const id = relatedImage || (image.value.trim() ? imageId(image.value.trim()) : '');
      filter = { image: id, model: modelFilter(version.value) };
      lookup = undefined;
      page = 0;
      cursors.length = 1;
      void load();
    } catch (error) { list.replaceChildren(imageNotice(error.message, 'error')); }
  }, { signal });
  older.addEventListener('click', () => { cursors[++page] = next; void load(); }, { signal });
  newer.addEventListener('click', () => { page--; void load(); }, { signal });
  refresh.addEventListener('click', () => void load(), { signal });
  void load();
  return load;
}

function mountEvents(root, { ledger, context }, signal) {
  const section = panel('Contract Events', 'Reads bounded log ranges from the three deployed contracts.');
  root.replaceChildren(section);
  if (!ledger) { section.append(imageNotice('Contract events require a verified deployment.')); return; }
  const controls = element('div', 'image-toolbar');
  const contract = element('select');
  const name = element('select');
  const older = actionButton('Older blocks');
  const latest = actionButton('Latest blocks');
  const output = element('div', 'ml-workspace');
  const options = (target, label, values) => {
    target.replaceChildren(...['', ...values].map((value) => {
      const option = element('option', '', value || label);
      option.value = value;
      return option;
    }));
  };
  const update = () => options(name, 'All event types', contract.value ? ledger.eventNames[contract.value] : [...new Set(Object.values(ledger.eventNames).flat())].sort());
  options(contract, 'All contracts', Object.keys(ledger.eventNames));
  update();
  controls.append(field('Contract', contract), field('Event Type', name), older, latest);
  section.append(controls, output);
  let next = null;
  let current;
  async function load(through) {
    current?.abort();
    current = new AbortController();
    const operation = AbortSignal.any([current.signal, signal]);
    output.replaceChildren(imageNotice('Reading contract logs…'));
    older.disabled = true;
    try {
      const events = await ledger.events({ contract: contract.value, name: name.value, through }, operation);
      operation.throwIfAborted();
      next = events.next;
      older.disabled = next === null;
      output.replaceChildren(element('p', 'muted', `Blocks ${events.from}–${events.to}`));
      if (events.items.length) output.append(mlTable(['Event', 'Contract', 'Block', 'Arguments', 'Transaction'], events.items.map((log) => {
        const args = element('dl', 'audit-event-args');
        for (const [key, value] of Object.entries(log.args)) args.append(element('dt', '', key), element('dd', '', value));
        return [log.name, log.contract, String(log.block), args, transactionHash(log.hash, context.deployment.chainId)];
      }), 'Contract event logs'));
      else output.append(imageNotice('No matching logs in this block range.'));
    } catch { if (!operation.aborted) output.replaceChildren(imageNotice('Contract logs are unavailable from the active RPC.', 'error')); }
  }
  contract.addEventListener('change', () => { update(); void load(); }, { signal });
  name.addEventListener('change', () => void load(), { signal });
  older.addEventListener('click', () => void load(next), { signal });
  latest.addEventListener('click', () => void load(), { signal });
  void load();
}

export function mountAudit(container, route, view) {
  const controls = element('div', 'image-toolbar');
  const records = actionButton('ML Audit Records');
  const events = actionButton('Contract Events');
  controls.append(records, events);
  const output = element('div', 'ml-workspace');
  container.replaceChildren(pageHeading('Blockchain Audit', 'Inspect contract history, publication logs and report integrity.'), controls, output);
  if (view.auditOffline && view.ledger) container.insertBefore(imageNotice('FastAPI is unavailable. Audit records and logs use the previously verified deployment through RPC.'), output);
  let current;
  function show(showEvents) {
    current?.abort();
    current = new AbortController();
    const signal = AbortSignal.any([current.signal, view.context.signal]);
    records.setAttribute('aria-pressed', String(!showEvents));
    events.setAttribute('aria-pressed', String(showEvents));
    if (showEvents) mountEvents(output, view, signal);
    else mountAuditRecords(output, view, { selectedAudit: route.auditId, signal });
  }
  records.addEventListener('click', () => show(false), { signal: view.context.signal });
  events.addEventListener('click', () => show(true), { signal: view.context.signal });
  show(false);
}
