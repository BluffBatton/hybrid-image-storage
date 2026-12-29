import assert from 'node:assert/strict';
import test from 'node:test';
import { ApiError } from '../src/api.js';
import { actionMessage, applyAccessEvents, recipientAddress, salePrice, waitForTransaction } from '../src/image-contracts.js';
import { filterCatalog, loadCatalog, validateUpload } from '../src/images.js';
import { downloadVerified, sha256, verifyHashes } from '../src/integrity.js';
import { pageOf } from '../src/pages/catalog.js';
import { matchRoute } from '../src/router.js';
import { imageUpload, uploadJournal } from '../src/upload.js';

const MAX_IMAGE_ID = ((1n << 256n) - 1n).toString();
const deployment = { chainId: '31337', id: 'local-one' };
const address = '0x' + '22'.repeat(20);
const registry = '0x' + '11'.repeat(20);
const hash = '0x' + '44'.repeat(32);
const txHash = '0x' + '55'.repeat(32);
const file = new File(['original'], 'photo.png', { type: 'image/png' });
const context = (overrides = {}) => ({ deployment, address, signal: new AbortController().signal, ...overrides });

const fixtureImage = (overrides = {}) => ({
  image_id: '1', title: 'First image', cid: 'bafy-first', owner: address, status: 'Active',
  in_ram_cache: false, has_access: null, ...overrides,
});

function memoryStorage() {
  const items = new Map();
  return {
    getItem(key) { return items.get(key) ?? null; },
    setItem(key, value) { items.set(key, value); },
    removeItem(key) { items.delete(key); },
  };
}

function uploadFixture({ confirmError, register } = {}) {
  const ctx = context();
  const storage = memoryStorage();
  const journal = uploadJournal(storage, ctx);
  const paths = [];
  let registrations = 0;
  let submitted;
  let finalError = confirmError;
  const progress = [];
  const flow = imageUpload(async (path, options) => {
    paths.push(path);
    assert.equal(options.authenticated, true);
    if (path.endsWith('prepare')) {
      assert.equal(options.body.get('title'), 'Original file');
      assert.equal(options.body.get('file').name, 'photo.png');
      return { upload_id: 'upload-1', cid: 'bafy-ready', original_hash: hash,
        chain_id: 31337, deployment_id: deployment.id, registry_address: registry };
    }
    assert.deepEqual(options.json, { upload_id: 'upload-1', tx_hash: txHash });
    if (finalError) {
      const error = finalError;
      finalError = null;
      throw error;
    }
    return { status: 'confirmed', upload_id: 'upload-1', tx_hash: txHash, image: fixtureImage() };
  }, {
    registryAddress: registry,
    async latestBlock() { return { number: 7 }; },
    async register(cid, originalHash, beforeSend) {
      assert.equal(cid, 'bafy-ready');
      assert.equal(originalHash, hash);
      beforeSend();
      registrations += 1;
      submitted = journal.read();
      if (register) return register();
      return { hash: txHash, async wait() { return { status: 1, hash: txHash, blockNumber: 8 }; } };
    },
    async receipt() { return { status: 1 }; },
    async findRegistration(record) {
      assert.equal(record.originalHash, hash);
      assert.equal(record.cid, 'bafy-ready');
      return txHash;
    },
  }, ctx, journal, (...stage) => progress.push(stage));
  return { flow, paths, progress, journal, storage, registrations: () => registrations, submitted: () => submitted };
}

test('catalog reads every API page before filtering and can find an exact large ID or CID past the first page', async () => {
  const items = Array.from({ length: 32 }, (_, i) => fixtureImage({ image_id: String(i + 1) }));
  items[31] = fixtureImage({ image_id: MAX_IMAGE_ID, title: 'Final title', cid: 'bafy-target' });
  const calls = [];
  const images = await loadCatalog(async (path, options) => {
    const { searchParams } = new URL(path, 'http://127.0.0.1');
    const offset = Number(searchParams.get('offset'));
    const limit = Number(searchParams.get('limit'));
    calls.push(offset);
    assert.equal(searchParams.get('owner'), address);
    assert.equal(options.authenticated, true);
    return { chain_id: 31337, deployment_id: deployment.id, offset, limit, items: items.slice(offset, offset + limit) };
  }, { ...context(), owner: address });
  assert.deepEqual(calls, [0, 25]);
  for (const search of [MAX_IMAGE_ID, 'TARGET', 'final title']) {
    assert.deepEqual(filterCatalog(images, { search }), [items[31]]);
  }
  assert.deepEqual(pageOf(images, 3).items, items.slice(24));
  assert.equal(pageOf([], 10).number, 1);
});

test('catalog filters access, exact on-chain status and RAM independently and rejects cross-scope pages', async () => {
  const locked = fixtureImage({ has_access: false, status: 'Suspended', in_ram_cache: true });
  const allowed = fixtureImage({ has_access: true });
  const anonymous = fixtureImage();
  assert.deepEqual(filterCatalog([locked, allowed, anonymous], { search: '', status: 'Suspended', cache: 'cached', access: 'locked' }), [locked]);
  assert.deepEqual(filterCatalog([locked, allowed, anonymous], { search: '', access: 'accessible' }), [allowed]);
  await assert.rejects(loadCatalog(async () => ({ chain_id: 31337, deployment_id: 'different' }), context()), /changed deployment/);
});

test('catalog discards a late response after the wallet scope aborts', async () => {
  const abort = new AbortController();
  const reply = Promise.withResolvers();
  const operation = loadCatalog(() => reply.promise, context({ signal: abort.signal }));
  abort.abort();
  reply.resolve({ chain_id: 31337, deployment_id: deployment.id, offset: 0, limit: 25, items: [fixtureImage()] });
  await assert.rejects(operation, { name: 'AbortError' });
});

test('client routes preserve uint256 IDs in details and owner action tabs', () => {
  assert.equal(matchRoute('#/images/' + MAX_IMAGE_ID + '?tab=access').imageId, MAX_IMAGE_ID);
  assert.equal(matchRoute('#/images/' + MAX_IMAGE_ID + '?tab=access').tab, 'access');
  assert.equal(matchRoute('#/images/' + (BigInt(MAX_IMAGE_ID) + 1n)).missing, true);
});

test('upload accepts JPEG, PNG and WebP, with exact 10 MiB limit and a title', () => {
  for (const type of ['image/jpeg', 'image/png', 'image/webp']) {
    assert.doesNotThrow(() => validateUpload({ size: 10 * 1024 * 1024, type }, 'Photo'));
  }
  assert.throws(() => validateUpload({ size: 10 * 1024 * 1024 + 1, type: 'image/png' }, 'Photo'), /10 MiB/);
  assert.throws(() => validateUpload({ size: 100, type: 'text/html' }, 'Invalid'), /JPEG, PNG, or WebP/);
  assert.throws(() => validateUpload(file, ' '), /title/);
});

test('upload prepares multipart data, journals the intent before sending, waits for a receipt and confirms once', async () => {
  const item = uploadFixture();
  const { image } = await item.flow.start(file, 'Original file');
  assert.equal(image.image_id, '1');
  assert.deepEqual(item.paths, ['/api/images/prepare', '/api/images/confirm']);
  assert.equal(item.registrations(), 1);
  assert.equal(item.submitted().txHash, null);
  assert.equal(item.submitted().fromBlock, 7);
  assert.equal(item.journal.read(), null);
  assert.equal(item.progress.find(([stage]) => stage === 'confirmed')[2], txHash);
});

test('a temporary confirm failure keeps the original transaction and retries only confirm', async () => {
  const item = uploadFixture({ confirmError: new ApiError(503) });
  await assert.rejects(item.flow.start(file, 'Original file'), { status: 503 });
  assert.equal(item.journal.read().txHash, txHash);
  assert.equal(uploadJournal(item.storage, context({ address: registry })).read(), null);
  assert.equal(uploadJournal(item.storage, context({ deployment: { ...deployment, id: 'another' } })).read(), null);
  assert.equal(uploadJournal(item.storage, context({ deployment: { ...deployment, chainId: '11155111' } })).read(), null);
  const { image } = await item.flow.retry();
  assert.equal(image.image_id, '1');
  assert.equal(item.registrations(), 1);
  assert.deepEqual(item.paths, ['/api/images/prepare', '/api/images/confirm', '/api/images/confirm']);
  assert.equal(item.journal.read(), null);
});

test('unknown registration outcome resolves from the matching event instead of resending', async () => {
  const item = uploadFixture({ register() { throw Object.assign(new Error(), { code: 'NETWORK_ERROR' }); } });
  await assert.rejects(item.flow.start(file, 'Original file'), { code: 'NETWORK_ERROR' });
  assert.equal(item.journal.read().txHash, null);
  await assert.rejects(item.flow.start(file, 'Original file'), /pending registration/);
  await item.flow.retry();
  assert.equal(item.registrations(), 1);
  assert.deepEqual(item.paths, ['/api/images/prepare', '/api/images/confirm']);
});

test('wallet rejection and mined revert do not run confirm', async () => {
  const rejected = uploadFixture({ register() { throw Object.assign(new Error(), { code: 4001 }); } });
  await assert.rejects(rejected.flow.start(file, 'Original file'), { code: 4001 });
  assert.equal(rejected.journal.read(), null);
  assert.deepEqual(rejected.paths, ['/api/images/prepare']);
  assert.match(actionMessage({ code: 4001 }), /declined/);
  const reverted = uploadFixture({ register() {
    return { hash: txHash, async wait() { throw Object.assign(new Error(), { receipt: { status: 0 } }); } };
  } });
  await assert.rejects(reverted.flow.start(file, 'Original file'));
  assert.equal(reverted.journal.read(), null);
  assert.deepEqual(reverted.paths, ['/api/images/prepare']);
});

test('a signalled account change preserves the original upload hash and prevents late confirmation', async () => {
  const abort = new AbortController();
  const ctx = context({ signal: abort.signal });
  const journal = uploadJournal(memoryStorage(), ctx);
  const signing = Promise.withResolvers();
  const entered = Promise.withResolvers();
  let confirms = 0;
  const flow = imageUpload(async (path) => {
    if (!path.endsWith('prepare')) confirms += 1;
    return { upload_id: 'upload-1', cid: 'bafy-ready', original_hash: hash,
      chain_id: 31337, deployment_id: deployment.id, registry_address: registry };
  }, {
    registryAddress: registry,
    async latestBlock() { return { number: 1 }; },
    async register(cid, originalHash, beforeSend) {
      beforeSend();
      entered.resolve();
      return signing.promise;
    },
  }, ctx, journal, () => {});
  const pending = flow.start(file, 'Original file');
  await entered.promise;
  abort.abort();
  signing.resolve({ hash: txHash, async wait() { return { status: 1, hash: txHash, blockNumber: 2 }; } });
  await assert.rejects(pending, { name: 'AbortError' });
  assert.equal(confirms, 0);
  assert.equal(journal.read().txHash, txHash);
});

test('wallet speed-up reports the actual mined replacement hash', async () => {
  const reported = [];
  const remembered = [];
  const receipt = { status: 1, hash, blockNumber: 9 };
  const result = await waitForTransaction({ hash: txHash, async wait() {
    throw Object.assign(new Error(), { code: 'TRANSACTION_REPLACED', cancelled: false, receipt, replacement: { hash } });
  } }, (...args) => reported.push(args), (value) => remembered.push(value));
  assert.equal(result.hash, hash);
  assert.deepEqual(remembered, [txHash, hash]);
  assert.equal(reported[1][0], 'confirmed');
});

test('locked wallets do not request any plaintext even when metadata is present', async () => {
  const attempts = [];
  const chain = { async hasAccess() { return false; } };
  await assert.rejects(downloadVerified((...args) => attempts.push(args), chain, { ...context(), imageId: MAX_IMAGE_ID }), /Access denied/);
  assert.equal(attempts.length, 0);
});

test('verified download checks the on-chain hash, response header, actual bytes and final access', async () => {
  const expected = await sha256(file);
  let checks = 0;
  const chain = { async hasAccess() { checks += 1; return true; }, async originalHash() { return expected; } };
  const api = async (path, options) => {
    assert.equal(path, '/api/images/' + MAX_IMAGE_ID + '/content');
    assert.equal(options.authenticated && options.binary, true);
    return { blob: file, originalSha256: expected, storageSource: 'ram_cache' };
  };
  const result = await downloadVerified(api, chain, { ...context(), imageId: MAX_IMAGE_ID });
  assert.equal(result.match, true);
  assert.equal(result.blob, file);
  assert.equal(result.storageSource, 'ram_cache');
  assert.equal(checks, 2);
  checks = 0;
  const revoked = { ...chain, async hasAccess() { checks += 1; return checks === 1; } };
  await assert.rejects(downloadVerified(api, revoked, { ...context(), imageId: MAX_IMAGE_ID }), /Access denied/);
});

test('Web Crypto rejects one changed byte and a mismatched or missing response SHA-256', async () => {
  const expected = await sha256(file);
  const changed = new File(['OriginAl'], 'modified.png', { type: 'image/png' });
  assert.equal(verifyHashes(await sha256(file), expected), true);
  assert.equal(verifyHashes(await sha256(changed), expected), false);
  const chain = { async hasAccess() { return true; }, async originalHash() { return expected; } };
  for (const [blob, originalSha256] of [[changed, expected], [file, hash], [file, null]]) {
    const result = await downloadVerified(async () => ({ blob, originalSha256, storageSource: 'ipfs' }),
      chain, { ...context(), imageId: '1' });
    assert.equal(result.match, false);
    assert.equal(result.blob, undefined);
  }
});

test('download discards a late protected response after the account changes', async () => {
  const abort = new AbortController();
  const entered = Promise.withResolvers();
  const response = Promise.withResolvers();
  const expected = await sha256(file);
  const chain = { async hasAccess() { return true; }, async originalHash() { return expected; } };
  const download = downloadVerified(() => { entered.resolve(); return response.promise; }, chain,
    { ...context({ signal: abort.signal }), imageId: '1' });
  await entered.promise;
  abort.abort();
  response.resolve({ blob: file, originalSha256: expected, storageSource: 'ipfs' });
  await assert.rejects(download, { name: 'AbortError' });
});

test('owner and purchase values remain exact and known Solidity errors specify the remedy', () => {
  const value = '340282366920938463463.374607431768211455';
  assert.equal(salePrice(value, true), (1n << 128n) - 1n);
  assert.equal(salePrice('', false), 0n);
  assert.throws(() => salePrice(value + '1', true), /contract range/);
  assert.throws(() => salePrice('0', true), /positive/);
  assert.equal(recipientAddress(address), address);
  assert.throws(() => recipientAddress('0x' + '0'.repeat(40)), /wallet address/);
  assert.match(actionMessage({ revert: { name: 'WrongPayment' } }), /price changed/);
  assert.match(actionMessage({ revert: { name: 'AlreadyHasAccess' } }), /already has access/);
});

test('access rights use actual chain order, preserve uint256 and reflect revoke then purchase', () => {
  const make = (eventName, index, args) => ({ eventName, blockNumber: 11, index, args: { imageId: BigInt(MAX_IMAGE_ID), ...args } });
  const events = [
    make('AccessPurchased', 3, { buyer: address }),
    make('AccessGranted', 0, { user: address }),
    make('AccessRevoked', 2, { user: address }),
    make('AccessGranted', 1, { user: registry }),
    make('AccessRevoked', 4, { user: registry }),
  ];
  assert.deepEqual(applyAccessEvents(events), [{ imageId: MAX_IMAGE_ID, address, purchased: true }]);
});

test('owner stats are requested once and preserve zero and unavailable values separately', async () => {
  const address = '0x' + '12'.repeat(20);
  const deployment = { id: 'scope', chainId: '31337' };
  const stats = [];
  const calls = [];
  const signal = new AbortController().signal;
  await loadCatalog(async (path, options) => {
    const query = new URLSearchParams(path.split('?')[1]);
    calls.push(query.get('include_owner_stats'));
    assert.equal(options.authenticated, true);
    const offset = Number(query.get('offset'));
    return { chain_id: 31337, deployment_id: 'scope', offset, limit: 25, owner_successful_downloads: '0',
      items: offset === 0 ? Array.from({ length: 25 }, (_, i) => ({ owner: address, image_id: String(i + 1) })) : [] };
  }, { deployment, address, owner: address, signal, onOwnerStats: (value) => stats.push(value) });
  await loadCatalog(async () => ({ chain_id: 31337, deployment_id: 'scope', offset: 0, limit: 25, items: [], owner_successful_downloads: null }),
    { deployment, address, owner: address, signal, onOwnerStats: (value) => stats.push(value) });
  assert.deepEqual(calls, ['true', null]);
  assert.deepEqual(stats, ['0', null]);
});
