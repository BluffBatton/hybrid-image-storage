import { actionMessage, waitForTransaction } from './image-contracts.js';
import { actionButton, copyButton, element } from './ui.js';

export function transactionTracker(container, chain, context) {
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
    if (hash) {
      node.append(element('code', 'tx-hash', hash), copyButton('transaction hash', hash));
      if (deployment.chainId === '11155111') {
        const link = element('a', 'button secondary', 'View on Etherscan');
        link.href = `https://sepolia.etherscan.io/tx/${hash}`;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        node.append(link);
      }
    }
    if (!running || state !== 'pending') {
      const dismiss = actionButton('Dismiss');
      dismiss.addEventListener('click', () => { node.hidden = true; });
      node.append(dismiss);
    }
  }

  return {
    report,
    async run(send, controls = []) {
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
    },
  };
}

