import assert from 'node:assert/strict';
import { setTimeout as delay } from 'node:timers/promises';

export async function until(probe, label, timeout = 12_000) {
  const deadline = Date.now() + timeout;
  do {
    const result = await probe();
    if (result) return result;
    await delay(75);
  } while (Date.now() < deadline);
  throw new Error('Timed out waiting for ' + label);
}

export async function connectBrowser(url) {
  const socket = new WebSocket(url);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true });
    socket.addEventListener('error', reject, { once: true });
  });
  let next = 0;
  const calls = new Map();
  const requests = [];
  const responses = [];
  const errors = [];
  socket.addEventListener('message', ({ data }) => {
    const message = JSON.parse(data);
    if (message.method === 'Network.requestWillBeSent') {
      requests.push({ method: message.params.request.method, url: message.params.request.url });
    }
    if (message.method === 'Network.responseReceived') {
      const { url, status, headers } = message.params.response;
      const storage = Object.entries(headers).find(([name]) => name.toLowerCase() === 'x-storage-source');
      responses.push({ url, status, type: message.params.type, storageSource: storage?.[1] });
    }
    if (message.method === 'Runtime.exceptionThrown') errors.push(message.params.exceptionDetails.text);
    const pending = calls.get(message.id);
    if (pending) {
      if (message.error) pending.reject(new Error(message.error.message));
      else pending.resolve(message.result ?? {});
    }
  });
  async function command(method, params = {}) {
    const id = ++next;
    const pending = Promise.withResolvers();
    const timeout = setTimeout(() => pending.reject(new Error('DevTools timeout: ' + method)), 12_000);
    calls.set(id, pending);
    try {
      socket.send(JSON.stringify({ id, method, params }));
      return await pending.promise;
    } finally {
      clearTimeout(timeout);
      calls.delete(id);
    }
  }

  async function evaluate(expression) {
    const result = await command('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.exception?.description?.split('\n')[0] ?? result.exceptionDetails.text);
    }
    return result.result.value;
  }

  const visible = `(node) => Boolean(node?.getClientRects().length && !node.disabled)`;
  return {
    command, evaluate, requests, responses, errors,
    close() { socket.close(); },
    async text(value) { await until(() => evaluate(`document.body?.innerText.includes(${JSON.stringify(value)})`), value); },
    async click(selector, label) {
      const find = `Array.from(document.querySelectorAll(${JSON.stringify(selector)})).find(
        (node) => (${visible})(node) && (!${JSON.stringify(label ?? '')} || node.textContent.trim() === ${JSON.stringify(label ?? '')})
      )`;
      await until(() => evaluate(`Boolean(${find})`), label ?? selector);
      await evaluate(`(${find}).click()`);
    },
    async file(selector, filename) {
      const { root } = await command('DOM.getDocument');
      const { nodeId } = await command('DOM.querySelector', { nodeId: root.nodeId, selector });
      assert.ok(nodeId, selector + ' was not found');
      await command('DOM.setFileInputFiles', { nodeId, files: [filename] });
    },
    async fill(selector, value) {
      await until(() => evaluate('Boolean(document.querySelector(' + JSON.stringify(selector) + '))'), selector);
      await evaluate(`(() => {
        const field = document.querySelector(${JSON.stringify(selector)});
        if (!field) throw new Error('Input not found');
        field.value = ${JSON.stringify(value)};
        field.dispatchEvent(new Event('input', { bubbles: true }));
      })()`);
    },
  };
}
