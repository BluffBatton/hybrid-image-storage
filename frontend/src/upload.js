import { actionMessage, ImageActionError, waitForTransaction } from './image-contracts.js';
import { IMAGE_TYPES, imagePath, matchesDeployment, sameAddress, validateUpload } from './images.js';
import { isWalletRejection } from './wallet.js';
import { actionButton, copyButton, element, field, modal } from './ui.js';

const hexHash = /^0x[0-9a-f]{64}$/i;

export function uploadKey({ deployment, address }) {
  return `hybrid-storage:upload:${deployment.chainId}:${deployment.id}:${address.toLowerCase()}`;
}

export function uploadJournal(storage, context) {
  const key = uploadKey(context);
  return {
    read() {
      const stored = storage.getItem(key);
      if (!stored) return null;
      const record = JSON.parse(stored);
      if (typeof record.uploadId !== 'string' || typeof record.cid !== 'string' ||
          !hexHash.test(record.originalHash) || !Number.isSafeInteger(record.fromBlock) || record.fromBlock < 0 ||
          (record.txHash !== null && !hexHash.test(record.txHash))) {
        throw new ImageActionError('The pending upload record could not be read. Check your wallet activity before trying again.');
      }
      return record;
    },
    write(record) { storage.setItem(key, JSON.stringify(record)); },
    clear() { storage.removeItem(key); },
    key,
  };
}

export function imageUpload(api, chain, context, journal, report) {
  const { signal, deployment } = context;

  async function confirm(record, txHash) {
    signal.throwIfAborted();
    report('pending', 'Finalizing upload…', txHash);
    const result = await api('/api/images/confirm', {
      method: 'POST', authenticated: true, signal, json: { upload_id: record.uploadId, tx_hash: txHash },
    });
    signal.throwIfAborted();
    if (result.status !== 'confirmed' || result.upload_id !== record.uploadId || result.tx_hash.toLowerCase() !== txHash.toLowerCase()) {
      throw new ImageActionError('The API could not confirm this upload. Try confirming again.');
    }
    journal.clear();
    return { image: result.image, txHash };
  }

  return {
    async start(file, title) {
      signal.throwIfAborted();
      validateUpload(file, title);
      if (journal.read()) throw new ImageActionError('Confirm the pending registration before uploading another image.');
      const body = new FormData();
      body.set('file', file);
      body.set('title', title.trim());
      report('pending', 'Preparing encrypted upload…');
      const prepared = await api('/api/images/prepare', { method: 'POST', authenticated: true, signal, body });
      signal.throwIfAborted();
      if (!matchesDeployment(prepared, deployment) || !sameAddress(prepared.registry_address, chain.registryAddress)) {
        throw new ImageActionError('The upload belongs to a different deployment. Refresh the page.');
      }
      const block = await chain.latestBlock();
      signal.throwIfAborted();
      const record = {
        uploadId: prepared.upload_id, cid: prepared.cid, originalHash: prepared.original_hash,
        txHash: null, fromBlock: block.number,
      };
      let dispatched = false;
      try {
        report('pending', 'Confirm registration in your wallet');
        const tx = await chain.register(record.cid, record.originalHash, () => {
          journal.write(record);
          dispatched = true;
        });
        const { hash } = await waitForTransaction(tx, report, (txHash) => {
          record.txHash = txHash;
          journal.write(record);
        });
        return await confirm(record, hash);
      } catch (error) {
        // A refusal or a mined failure is conclusive. Keep the intent when broadcast is uncertain.
        if ((dispatched && isWalletRejection(error)) ||
            error.receipt?.status === 0 || (error.code === 'TRANSACTION_REPLACED' && error.cancelled)) {
          journal.clear();
        }
        throw error;
      }
    },
    async retry() {
      signal.throwIfAborted();
      const record = journal.read();
      if (!record) throw new ImageActionError('There is no pending upload for this wallet and deployment.');
      let receipt = record.txHash ? await chain.receipt(record.txHash) : null;
      if (!receipt) {
        const found = await chain.findRegistration(record);
        if (!found) {
          throw new ImageActionError('Registration is not confirmed yet. Check your wallet activity and try confirming again.');
        }
        record.txHash = found;
        journal.write(record);
        receipt = await chain.receipt(found);
      }
      signal.throwIfAborted();
      if (receipt?.status === 0) {
        journal.clear();
        throw new ImageActionError('The registration reverted. You can start a new upload.');
      }
      if (receipt?.status !== 1) throw new ImageActionError('Registration is not confirmed yet. Try confirming again shortly.');
      return confirm(record, record.txHash);
    },
  };
}

export function mountUploadButton({ api, chain, context, session }, { small = false, onUploaded } = {}) {
  const open = actionButton('Upload Image', small ? 'secondary' : 'primary');
  if (!context.address) {
    open.disabled = true;
    open.title = 'Sign in with your wallet to upload images';
    return open;
  }
  let journal;
  try { journal = uploadJournal(window.localStorage, context); } catch {
    open.disabled = true;
    open.title = 'Allow local storage to safely resume a pending upload';
    return open;
  }
  function showUpload() {
    try {
      open.textContent = journal.read() ? 'Resume Upload' : 'Upload Image';
    } catch {
      open.textContent = 'Resume Upload';
    }
  }

  open.addEventListener('click', () => {
    const { dialog, body, close } = modal('Upload Image');
    const form = document.createElement('form');
    form.className = 'form-stack';
    const title = document.createElement('input');
    title.id = 'upload-title';
    title.name = 'title';
    title.required = true;
    title.maxLength = 200;
    const file = document.createElement('input');
    file.id = 'upload-file';
    file.name = 'file';
    file.type = 'file';
    file.accept = IMAGE_TYPES.join(',');
    file.required = true;
    const note = document.createElement('p');
    note.className = 'muted';
    note.textContent = 'JPEG, PNG or WebP · up to 10 MiB';
    const submit = actionButton('Prepare Upload', 'primary');
    submit.type = 'submit';
    const retry = actionButton('Retry Confirmation', 'primary');
    const progress = document.createElement('div');
    progress.setAttribute('role', 'status');
    progress.className = 'upload-progress';
    let running = false;
    const signal = context.signal;
    const report = (state, message, hash) => {
      if (signal.aborted || !dialog.open) return;
      progress.dataset.state = state;
      progress.replaceChildren(document.createTextNode(message));
      if (hash) progress.append(element('code', 'tx-hash', hash), copyButton('Transaction hash', hash));
    };
    const flow = imageUpload(api, chain, context, journal, report);
    function renderPending() {
      const pending = journal.read();
      form.hidden = Boolean(pending);
      retry.hidden = !pending;
      if (pending) report('pending', 'Registration awaits confirmation. Retry without sending another transaction.', pending.txHash);
    }

    async function run(operation) {
      if (running || signal.aborted) return;
      running = true;
      close.disabled = submit.disabled = retry.disabled = file.disabled = title.disabled = true;
      try {
        const { image, txHash } = navigator.locks ? await navigator.locks.request(journal.key, { ifAvailable: true }, (lock) => {
          if (!lock) throw new ImageActionError('This wallet has an upload running in another tab.');
          return operation();
        }) : await operation();
        signal.throwIfAborted();
        await session.refreshProfile();
        signal.throwIfAborted();
        form.hidden = retry.hidden = true;
        const details = element('a', 'button primary', 'View Image');
        details.href = imagePath(image.image_id);
        details.addEventListener('click', () => dialog.close(), { once: true });
        report('confirmed', 'Image registration and upload confirmed', txHash);
        body.append(details);
        void onUploaded?.();
      } catch (error) {
        if (!signal.aborted && dialog.open) {
          let pending;
          try { renderPending(); pending = journal.read(); } catch {}
          const message = actionMessage(error, chain.contracts);
          report('failed', pending ? `${message} Use Retry Confirmation to resume.` : message, pending?.txHash);
        }
      } finally {
        running = false;
        close.disabled = submit.disabled = retry.disabled = file.disabled = title.disabled = false;
        showUpload();
      }
    }

    form.append(field('Image title', title), field('Image file', file), note, submit);
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      void run(() => flow.start(file.files[0], title.value));
    });
    retry.addEventListener('click', () => void run(flow.retry));
    dialog.addEventListener('cancel', (event) => { if (running) event.preventDefault(); });
    signal.addEventListener('abort', () => dialog.close(), { once: true });
    dialog.addEventListener('close', showUpload);
    body.append(form, retry, progress);
    try { renderPending(); } catch {
      form.hidden = true;
      retry.hidden = true;
      report('failed', 'The pending upload record is unreadable. Check the wallet before sending another registration.');
    }
  }, { signal: context.signal });

  showUpload();
  return open;
}

