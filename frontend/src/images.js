import { formatEther } from 'ethers';
import { chainId } from './config.js';

export const IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/webp'];
const API_PAGE_SIZE = 25;
export const VIEW_PAGE_SIZE = 12;
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;

export class UploadInputError extends Error {}

export function sameAddress(a, b) {
  return typeof a === 'string' && typeof b === 'string' && a.toLowerCase() === b.toLowerCase();
}

export function matchesDeployment(response, deployment) {
  return chainId(response.chain_id) === deployment.chainId && response.deployment_id === deployment.id;
}

export async function loadCatalog(api, { deployment, address, owner, signal, onOwnerStats }) {
  const images = new Map();
  let offset = 0;
  for (;;) {
    const query = new URLSearchParams({ limit: String(API_PAGE_SIZE), offset: String(offset) });
    if (owner) query.set('owner', owner);
    if (!offset && onOwnerStats) query.set('include_owner_stats', 'true');
    const response = await api(`/api/images?${query}`, { authenticated: Boolean(address), signal });
    signal?.throwIfAborted();
    if (!matchesDeployment(response, deployment) || response.offset !== offset ||
        response.limit !== API_PAGE_SIZE || response.items.length > API_PAGE_SIZE) {
      throw new Error('The catalog changed deployment. Refresh and try again.');
    }
    if (!offset && onOwnerStats) {
      const count = response.owner_successful_downloads;
      onOwnerStats(typeof count === 'string' && /^\d+$/.test(count) ? count : null);
    }
    for (const image of response.items) {
      if (!owner || sameAddress(owner, image.owner)) images.set(image.image_id, image);
    }
    if (response.items.length < API_PAGE_SIZE) return [...images.values()];
    offset += API_PAGE_SIZE;
  }
}

export function filterCatalog(images, { search, status, cache, access }) {
  const query = search.trim().toLowerCase();
  return images.filter((image) =>
    (!query || [image.title, image.image_id, image.cid].some((value) => value.toLowerCase().includes(query))) &&
    (!status || image.status === status) &&
    (!cache || image.in_ram_cache === (cache === 'cached')) &&
    (!access || image.has_access === (access === 'accessible')));
}

export function validateUpload(file, title) {
  if (!file?.size) throw new UploadInputError('Choose a non-empty JPEG, PNG, or WebP image.');
  if (file.size > MAX_UPLOAD_BYTES) throw new UploadInputError('The file exceeds 10 MiB.');
  if (!IMAGE_TYPES.includes(file.type)) throw new UploadInputError('Choose a JPEG, PNG, or WebP image.');
  if (!title.trim() || title.trim().length > 200) throw new UploadInputError('Enter a title of 1 to 200 characters.');
}

export function imagePath(imageId, tab) {
  const path = `#/images/${imageId}`;
  return tab ? `${path}?tab=${tab}` : path;
}

export function eth(wei) {
  return `${formatEther(BigInt(wei))} ETH`;
}

export function fileSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / 1024 ** 2).toFixed(2)} MiB`;
}

export async function readImage(api, imageId, { address, signal }) {
  const image = await api(`/api/images/${imageId}`, { authenticated: Boolean(address), signal });
  signal.throwIfAborted();
  if (image.image_id !== imageId) throw new Error('The API returned a different image.');
  return image;
}

