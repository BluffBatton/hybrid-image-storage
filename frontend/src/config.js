export const API_BASE_URL = import.meta.env?.VITE_API_BASE_URL || 'http://127.0.0.1:8000';
export const HEALTH_INTERVAL_MS = 20_000;

export function chainId(value) {
  if (typeof value === 'number' && !Number.isSafeInteger(value)) return null;
  if (typeof value === 'string' && !/^(?:[0-9]+|0x[0-9a-f]+)$/i.test(value)) return null;
  if (!['number', 'string', 'bigint'].includes(typeof value)) return null;
  const id = BigInt(value);
  return id > 0n ? id.toString() : null;
}

export function sameAddress(a, b) {
  return typeof a === 'string' && typeof b === 'string' && a.toLowerCase() === b.toLowerCase();
}

export function matchesWallet(account, address, expectedChain) {
  return sameAddress(account?.address, address) && account.chainId === expectedChain;
}

export function validRecordId(value) {
  return /^[1-9][0-9]{0,77}$/.test(value) && BigInt(value) < 2n ** 256n;
}

export function networkName(id) {
  if (id === '31337') return 'Hardhat Local';
  if (id === '11155111') return 'Sepolia';
  return id ? `Chain ${id}` : 'Network unknown';
}
