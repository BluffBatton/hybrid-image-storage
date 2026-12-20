import { IMAGE_TYPES } from './images.js';

const HASH = /^0x[0-9a-f]{64}$/i;
export const STORAGE_SOURCES = {
  ram_cache: 'RAM Cache', ipfs: 'IPFS', cold_storage: 'Cold Storage',
};

export async function sha256(file) {
  if (!globalThis.crypto?.subtle) throw new Error('SHA-256 verification requires a secure browser context.');
  const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
  return '0x' + Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

export function verifyHashes(computed, onChain, reported = onChain) {
  return [computed, onChain, reported].every((value) => typeof value === 'string' && HASH.test(value)) &&
    computed.toLowerCase() === onChain.toLowerCase() && onChain.toLowerCase() === reported.toLowerCase();
}

export async function downloadVerified(api, chain, { imageId, address, signal }) {
  signal.throwIfAborted();
  if (!address || !await chain.hasAccess(imageId, address)) throw new Error('Access denied. Your wallet cannot download this image.');
  signal.throwIfAborted();
  const onChain = await chain.originalHash(imageId);
  signal.throwIfAborted();
  const { blob, storageSource, originalSha256 } = await api(`/api/images/${imageId}/content`, {
    authenticated: true, binary: true, signal,
  });
  signal.throwIfAborted();
  const computed = await sha256(blob);
  signal.throwIfAborted();
  const match = verifyHashes(computed, onChain, originalSha256);
  const result = { match, computed, onChain, reported: originalSha256 ?? '', storageSource };
  if (!match) return result;
  if (!IMAGE_TYPES.includes(blob.type)) throw new Error('The verified response has an unsupported image type.');
  if (!await chain.hasAccess(imageId, address)) throw new Error('Access denied. Your wallet cannot download this image.');
  signal.throwIfAborted();
  return { ...result, blob };
}

