import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import test from 'node:test';
import { Wallet, getBytes, verifyMessage } from 'ethers';
import { ApiError, createApiClient, replaceRequest } from '../src/api.js';
import { chainId, matchesWallet, validRecordId } from '../src/config.js';
import { createHealthMonitor } from '../src/health.js';
import { matchRoute, routes } from '../src/router.js';
import { createSession } from '../src/session.js';
import { createWallet } from '../src/wallet.js';

const deployment = { id: 'frontend-test', chainId: '31337', contracts: [] };

class TestProvider extends EventEmitter {
  signer = Wallet.createRandom();
  chain = '0x7a69';
  enabled = false;
  rejectConnect = false;
  rejectSignature = false;

  async request({ method, params }) {
    switch (method) {
      case 'eth_accounts': return this.enabled ? [this.signer.address] : [];
      case 'eth_chainId': return this.chain;
      case 'eth_requestAccounts':
        if (this.rejectConnect) throw Object.assign(new Error('Rejected'), { code: 4001 });
        this.enabled = true;
        return [this.signer.address];
      case 'wallet_switchEthereumChain':
        this.chain = params[0].chainId;
        this.emit('chainChanged', this.chain);
        return null;
      case 'personal_sign':
        if (this.rejectSignature) throw Object.assign(new Error('Rejected'), { code: 4001 });
        assert.equal(params[1].toLowerCase(), this.signer.address.toLowerCase());
        return this.signer.signMessage(getBytes(params[0]));
      default:
        throw new Error(`Unexpected RPC method ${method}`);
    }
  }

  changeAccount() {
    this.signer = Wallet.createRandom();
    this.emit('accountsChanged', [this.signer.address]);
  }
}

test('record IDs preserve exact uint256 bounds across image and audit routes', () => {
  const limit = 1n << 256n;
  for (const id of ['0', '01', '-1', '1.2', String(limit), '9'.repeat(79)]) {
    assert.equal(validRecordId(id), false);
    assert.equal(matchRoute('#/images/' + id).missing, true);
    assert.equal(matchRoute('#/audit?audit=' + id).missing, true);
  }
  const max = String(limit - 1n);
  assert.equal(matchRoute('#/audit?audit=' + max).auditId, max);
  assert.equal(matchRoute('#/images/' + max + '?tab=access').imageId, max);
});

test('replacing a request leaves other panels live until navigation aborts them', () => {
  const page = new AbortController();
  const first = replaceRequest(null, page.signal);
  const other = replaceRequest(null, page.signal);
  const next = replaceRequest(first, page.signal);
  assert.equal(first.signal.aborted, true);
  assert.equal(next.signal.aborted, false);
  assert.equal(other.signal.aborted, false);
  page.abort();
  assert.equal(next.signal.aborted, true);
  assert.equal(other.signal.aborted, true);
  assert.equal(replaceRequest(next, page.signal).signal.aborted, true);
});

test('wallet identity requires both address and chain, and stop detaches provider events', async (t) => {
  const { session, transport } = useWallet(t);
  await session.start();
  await session.connect();
  const { account } = session.snapshot();
  assert.ok(matchesWallet(account, account.address.toLowerCase(), '31337'));
  assert.equal(matchesWallet(account, account.address, '1'), false);
  assert.equal(matchesWallet(null, account.address, '31337'), false);
  await session.signIn();
  const { signal } = session.credentials();
  transport.emit('disconnect');
  assert.equal(signal.aborted, true);
  assert.equal(session.snapshot().account, null);
  session.stop();
  for (const event of ['accountsChanged', 'chainChanged', 'disconnect']) assert.equal(transport.listenerCount(event), 0);
});

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function useWallet(t, ttl = 60_000) {
  const transport = new TestProvider();
  const message = 'Hybrid Storage Sign-In\nExact message from FastAPI';
  const expiry = new Date(Date.now() + ttl).toISOString();
  let roles = ['user', 'operator'];
  let verifyGate;
  let verified = 0;
  const identity = () => ({ address: transport.signer.address, deployment_id: deployment.id, chain_id: 31337 });
  const api = async (path, options) => {
    if (path.startsWith('/api/auth/nonce?')) return { ...identity(), message, nonce: 'one-time-challenge' };
    if (path === '/api/auth/verify') {
      assert.equal(verifyMessage(message, options.json.signature), identity().address);
      assert.equal(options.json.nonce, 'one-time-challenge');
      const response = { ...identity(), access_token: 'memory-only-test-token', token_type: 'bearer', expires_at: expiry };
      verified += 1;
      await verifyGate;
      return response;
    }
    assert.equal(path, '/api/auth/me');
    assert.ok(options.authenticated || options.token === 'memory-only-test-token');
    return { ...identity(), roles, session_expires_at: expiry };
  };
  const session = createSession({ wallet: createWallet(transport), api });
  session.setDeployment(deployment);
  t.after(() => session.stop());
  return { transport, session, setRoles: (next) => { roles = next; }, holdVerify: (promise) => { verifyGate = promise; },
    verified: () => verified };
}

async function until(predicate) {
  for (let tries = 0; tries < 100; tries += 1) {
    if (predicate()) return;
    await delay(10);
  }
  assert.fail('Timed out waiting for the wallet state');
}

test('routes and chain identifiers retain large values without rounding', () => {
  for (const route of routes) assert.equal(matchRoute(`#${route.path}`).label, route.label);
  const imageId = ((1n << 256n) - 1n).toString();
  assert.equal(matchRoute(`#/images/${imageId}`).imageId, imageId);
  assert.equal(matchRoute(`#/images/${1n << 256n}`).missing, true);
  assert.equal(matchRoute('#/../').missing, true);
  assert.equal(chainId('0x20000000000001'), '9007199254740993');
  assert.equal(chainId(Number.MAX_SAFE_INTEGER + 1), null);
});

test('HTTP client preserves IDs, lets fetch set the multipart boundary and exposes binary metadata', async () => {
  const id = '9007199254740993';
  const snapshot = { token: 'memory-only-token', signal: new AbortController().signal };
  const api = createApiClient('http://127.0.0.1:8000/', {
    getSession: () => snapshot,
    fetcher: async (url, options) => {
      assert.equal(options.credentials, 'omit');
      assert.equal(options.headers.get('Authorization'), 'Bearer memory-only-token');
      if (url.endsWith('/prepare')) {
        assert.equal(options.headers.has('Content-Type'), false);
        const request = new Request(url, options);
        assert.match(request.headers.get('Content-Type'), /^multipart\/form-data; boundary=/);
        return Response.json({ image_id: id });
      }
      if (url.endsWith('/content')) return new Response('bytes', { headers: {
        'X-Storage-Source': 'ram_cache', 'X-Original-SHA256': '0x' + 'ab'.repeat(32), 'Content-Type': 'image/png',
      } });
      assert.equal(JSON.parse(options.body).image_id, id);
      return Response.json({ image_id: id });
    },
  });
  assert.equal((await api('/api/images/confirm', { method: 'POST', authenticated: true, json: { image_id: id } })).image_id, id);
  const form = new FormData();
  form.append('file', new Blob(['image']), 'image.png');
  assert.equal((await api('/api/images/prepare', { method: 'POST', authenticated: true, body: form })).image_id, id);
  const binary = await api(`/api/images/${id}/content`, { binary: true, authenticated: true });
  assert.equal(await binary.blob.text(), 'bytes');
  assert.equal(binary.storageSource, 'ram_cache');
  assert.equal(binary.originalSha256, '0x' + 'ab'.repeat(32));
});

test('HTTP client handles errors without publishing backend exception details and discards aborted responses', async () => {
  const snapshot = { token: 'memory-only-token', signal: new AbortController().signal };
  let unauthorized;
  for (const status of [401, 403, 404, 409, 413, 422, 503]) {
    const api = createApiClient('http://localhost:8000', {
      getSession: () => snapshot, onUnauthorized: (value) => { unauthorized = value; },
      fetcher: () => Response.json({ detail: 'internal test detail' }, { status }),
    });
    await assert.rejects(api('/api/images', { authenticated: true }), (error) =>
      error instanceof ApiError && error.status === status && !error.message.includes('internal test detail'));
  }
  assert.equal(unauthorized, snapshot);
  const offline = createApiClient('http://localhost:8000', { fetcher: () => { throw new TypeError('network fixture'); } });
  await assert.rejects(offline('/api/health'), { name: 'ApiError', status: 0 });
  const pending = deferred();
  const api = createApiClient('http://localhost:8000', { fetcher: () => pending.promise });
  const controller = new AbortController();
  const work = api('/api/health', { signal: controller.signal });
  controller.abort();
  pending.resolve(Response.json({ status: 'healthy' }));
  await assert.rejects(work, { name: 'AbortError' });
});

test('missing wallet, rejected connection and rejected signature leave no session', async (t) => {
  const missing = createSession({ wallet: createWallet(undefined) });
  await missing.connect();
  assert.match(missing.snapshot().message, /No Ethereum wallet/);
  const { session, transport, verified } = useWallet(t);
  await session.start();
  transport.rejectConnect = true;
  await session.connect();
  assert.match(session.snapshot().message, /declined the wallet connection/);
  transport.rejectConnect = false;
  await session.connect();
  transport.rejectSignature = true;
  await session.signIn();
  assert.match(session.snapshot().message, /declined the signature/);
  assert.equal(verified(), 0);
  assert.equal(session.credentials(), null);
});

test('wrong network blocks sign-in, switch enables EIP-191, and roles refresh from the profile', async (t) => {
  const { session, transport, verified, setRoles } = useWallet(t);
  transport.chain = '0xaa36a7';
  await session.start();
  await session.connect();
  assert.equal(session.snapshot().wrongNetwork, true);
  await session.signIn();
  assert.equal(verified(), 0);
  await session.switchNetwork();
  await until(() => session.snapshot().account?.chainId === deployment.chainId);
  assert.equal(session.snapshot().wrongNetwork, false);
  await session.signIn();
  assert.deepEqual(session.snapshot().profile.roles, ['user', 'operator']);
  assert.equal(session.credentials().token, 'memory-only-test-token');
  setRoles(['user', 'owner']);
  await session.refreshProfile();
  assert.deepEqual(session.snapshot().profile.roles, ['user', 'owner']);
  session.disconnect();
  assert.equal(session.snapshot().account, null);
  assert.equal(session.credentials(), null);
});

test('account and chain changes clear protected state and ignore a late sign-in response', async (t) => {
  const { session, transport, verified, holdVerify } = useWallet(t);
  await session.start();
  await session.connect();
  const pending = deferred();
  holdVerify(pending.promise);
  const oldSignIn = session.signIn();
  await until(() => verified() === 1);
  transport.changeAccount();
  assert.equal(session.snapshot().profile, null);
  pending.resolve();
  await oldSignIn;
  await until(() => session.snapshot().account?.address === transport.signer.address);
  assert.equal(session.credentials(), null);
  await session.signIn();
  const signedIn = session.credentials();
  assert.ok(signedIn);
  transport.chain = '0xaa36a7';
  transport.emit('chainChanged', transport.chain);
  assert.equal(session.credentials(), null);
  assert.equal(signedIn.signal.aborted, true);
  await until(() => session.snapshot().wrongNetwork);
});

test('expiry invalidates the token, profile and protected request signal', async (t) => {
  const { session } = useWallet(t, 500);
  await session.start();
  await session.connect();
  await session.signIn();
  const active = session.credentials();
  assert.ok(active);
  await until(() => active.signal.aborted);
  assert.equal(active.signal.aborted, true);
  assert.equal(session.credentials(), null);
  assert.equal(session.snapshot().profile, null);
});

test('health accepts a structured 503, prevents overlap and clears stale data during an API outage', async () => {
  let calls = 0;
  const gate = deferred();
  const fetcher = () => {
    calls += 1;
    if (calls === 1) return gate.promise;
    if (calls === 2) return Response.json({ status: 'degraded', components: { ipfs: { status: 'unavailable' } } });
    throw new TypeError('network outage');
  };
  const updates = [];
  const monitor = createHealthMonitor(createApiClient('http://localhost:8000', { fetcher }), (state) => updates.push(state));
  try {
    const first = monitor.start();
    await monitor.refresh();
    assert.equal(calls, 1);
    gate.resolve(Response.json({ status: 'unavailable', components: { api: { status: 'healthy' } } }, { status: 503 }));
    await first;
    assert.equal(updates.at(-1).report.components.api.status, 'healthy');
    await monitor.refresh();
    assert.equal(updates.at(-1).phase, 'degraded');
    await monitor.refresh();
    assert.equal(updates.at(-1).phase, 'unavailable');
    assert.equal(updates.at(-1).report, null);
  } finally {
    monitor.stop();
  }
});
