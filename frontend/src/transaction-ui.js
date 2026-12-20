import { txHref } from './audit.js';
import { actionMessage, txHashPattern, waitForTransaction } from './image-contracts.js';
import { actionButton, copyButton, element } from './ui.js';

export function appendTransaction(node, hash, network, linkClass = '', codeClass = '') {
  node.append(element('code', codeClass, hash), copyButton('transaction hash', hash));
  const href = txHref(network, hash);
  if (href) {
    const link = element('a', linkClass, 'View on Etherscan');
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    node.append(link);
  }
}

export function transactionHash(hash, network) {
  const wrapper = element('div', 'ml-hash');
  if (txHashPattern.test(hash ?? '')) appendTransaction(wrapper, hash, network);
  else wrapper.textContent = 'Unavailable';
  return wrapper;
}

export function transactionTracker(container, chain, context, refresh) {
  const { signal, deployment } = context;
  const node = element('aside', 'tx-toast');
  node.hidden = true;
  node.setAttribute('role', 'status');
  container.append(node);
  let running = false;
  let txHash = null;

  function report(state, message, hash = txHash) {
    if (signal.aborted) return;
    txHash = hash;
    node.hidden = false;
    node.dataset.state = state;
    const label = element('strong', '', message);
    node.replaceChildren(label);
    if (hash) appendTransaction(node, hash, deployment.chainId, 'button secondary', 'tx-hash');
    if (!running || state !== 'pending') {
      const dismiss = actionButton('Dismiss');
      dismiss.addEventListener('click', () => { node.hidden = true; });
      node.append(dismiss);
    }
  }

  async function runAndRefresh(send, controls) {
    if (await run(send, controls)) await refresh();
  }

  function statusButton(id, active) {
    const toggle = actionButton(active ? 'Suspend Image' : 'Activate Image');
    const method = active ? 'suspendImage' : 'activateImage';
    toggle.addEventListener('click', () => void runAndRefresh(() => chain.ownerAction(method, id), [toggle]));
    return toggle;
  }

  async function run(send, controls = []) {
    if (running || signal.aborted) return null;
    running = true;
    const previous = controls.map((control) => control.disabled);
    controls.forEach((control) => { control.disabled = true; });
    report('pending', 'Confirm in your wallet', null);
    try {
      const result = await waitForTransaction(await send(), report);
      signal.throwIfAborted();
      return result;
    } catch (error) {
      report('failed', actionMessage(error, chain.contracts));
      return null;
    } finally {
      running = false;
      controls.forEach((control, index) => { control.disabled = previous[index]; });
    }
  }

  return { report, run, runAndRefresh, statusButton };
}
