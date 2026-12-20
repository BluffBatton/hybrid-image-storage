import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import test from 'node:test';
import { JsonRpcProvider } from 'ethers';
import { createApiClient } from '../src/api.js';
import { createSession } from '../src/session.js';
import { createWallet } from '../src/wallet.js';

test('local FastAPI accepts EIP-191 signatures from Hardhat through an EIP-1193 test adapter', async (t) => {
  const baseUrl = new URL(process.env.LAB3_LIVE_API_URL || 'http://127.0.0.1:8000');
  assert.ok(['127.0.0.1', 'localhost'].includes(baseUrl.hostname));
  const rpc = new JsonRpcProvider('http://127.0.0.1:8545');
  assert.equal((await rpc.getNetwork()).chainId, 31337n);
  t.after(() => rpc.destroy());
  const origin = 'http://127.0.0.1:5173';
  let session;
  const api = createApiClient(baseUrl.href, {
    getSession: () => session.credentials(),
    async fetcher(url, options) {
      options.headers.set('Origin', origin);
      const response = await fetch(url, options);
      assert.equal(response.headers.get('Access-Control-Allow-Origin'), origin);
      return response;
    },
  });
  const preflight = await fetch(new URL('/api/auth/me', baseUrl), {
    method: 'OPTIONS', headers: { Origin: origin, 'Access-Control-Request-Method': 'GET',
      'Access-Control-Request-Headers': 'authorization' },
  });
  assert.equal(preflight.status, 200);
  assert.equal(preflight.headers.get('Access-Control-Allow-Origin'), origin);
  assert.match(preflight.headers.get('Access-Control-Allow-Headers'), /Authorization/i);
  const health = await api('/api/health');
  assert.equal(health.status, 'healthy');
  assert.equal(health.chain_id, 31337);

  const testWallet = new EventEmitter();
  let account = (await rpc.send('eth_accounts', []))[5];
  testWallet.request = ({ method, params }) => {
    if (method === 'eth_accounts' || method === 'eth_requestAccounts') return [account];
    if (method === 'eth_chainId') return '0x7a69';
    assert.equal(method, 'personal_sign');
    assert.equal(params[1].toLowerCase(), account.toLowerCase());
    return rpc.send(method, params);
  };
  session = createSession({ wallet: createWallet(testWallet), api });
  t.after(() => session.stop());
  session.setDeployment({ id: health.deployment_id, chainId: '31337',
    contracts: Object.values(health.components.ethereum_rpc.contracts).map((address) => ({ address })) });
  await session.start();
  await session.signIn();
  assert.deepEqual(session.snapshot().profile?.roles, ['user'], session.snapshot().message);
  account = health.components.oracle.active_oracle;
  testWallet.emit('accountsChanged', [account]);
  assert.equal(session.credentials(), null);
  for (let tries = 0; !session.snapshot().account && tries < 50; tries += 1) await delay(10);
  assert.equal(session.snapshot().account?.address.toLowerCase(), account.toLowerCase());
  await session.signIn();
  assert.deepEqual(session.snapshot().profile?.roles, ['user', 'operator'], session.snapshot().message);
  testWallet.emit('disconnect');
  assert.equal(session.credentials(), null);
});
