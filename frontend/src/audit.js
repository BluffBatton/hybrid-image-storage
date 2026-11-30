import { Contract } from 'ethers';
import { chainId } from './config.js';
import { localReadProvider } from './image-contracts.js';
import { sha256, verifyHashes } from './integrity.js';
import { txHashPattern } from './ml-chain.js';

export const auditPageSize = 8;
export const eventWindow = 512;

export function modelVersionLabel(value) {
  if (!txHashPattern.test(value)) return 'Unknown model version';
  const bytes = value.slice(2).match(/../g).map((pair) => parseInt(pair, 16));
  const end = bytes.indexOf(0);
  if (end > 0 && end <= 24 && bytes.slice(end).every((byte) => byte === 0) &&
      bytes.slice(0, end).every((byte) => byte >= 32 && byte <= 126)) return String.fromCharCode(...bytes.slice(0, end));
  return 'SHA-256 / binary model version';
}

export function auditWindow(total, before = total + 1n) {
  const start = before - 1n < total ? before - 1n : total;
  const ids = [];
  for (let id = start; id > 0n && ids.length < auditPageSize; id -= 1n) ids.push(id);
  return ids;
}

export function filterAudits(records, { image, model, auditId }) {
  return records.filter((record) => (!image || record.imageId.toString() === image) &&
    (!auditId || record.auditId === auditId) && (!model || record.modelVersion.toLowerCase() === model.toLowerCase() ||
      modelVersionLabel(record.modelVersion).toLowerCase() === model.toLowerCase() && modelVersionLabel(record.modelVersion) !== 'SHA-256 / binary model version'));
}

export function uniqueLogs(logs) {
  return [...new Map(logs.map((log) => [`${log.chain}:${log.address}:${log.blockHash}:${log.hash}:${log.index}`, log])).values()]
    .sort((a, b) => b.block - a.block || b.index - a.index);
}

export function txHref(network, hash) {
  return network === '11155111' && txHashPattern.test(hash ?? '') ? `https://sepolia.etherscan.io/tx/${hash}` : null;
}

export async function reportHashResult(readRecord, readBytes, signal) {
  const { reportHash } = await readRecord();
  signal.throwIfAborted();
  const blob = await readBytes();
  signal.throwIfAborted();
  const computed = await sha256(blob);
  signal.throwIfAborted();
  return { computed, onchain: reportHash, match: verifyHashes(computed, reportHash) };
}

export function auditReader(deployment, wallet) {
  const provider = deployment.chainId === '31337' ? localReadProvider : wallet.provider;
  const entries = deployment.contracts.map((item) => ({ ...item, contract: new Contract(item.address, item.abi, provider) }));
  const registry = entries.find((item) => item.name === 'CacheAuditRegistry');
  const audit = registry.contract;

  async function check(signal) {
    signal.throwIfAborted();
    if (!provider || chainId((await provider.getNetwork()).chainId) !== deployment.chainId) throw new Error('Active RPC is unavailable.');
    signal.throwIfAborted();
  }

  function eventRow(entry, log) {
    const args = Object.fromEntries(log.fragment.inputs.map((input, index) => [input.name || `arg${index + 1}`, String(log.args[index])]));
    return { chain: deployment.chainId, contract: entry.name, address: log.address.toLowerCase(), name: log.eventName,
      args, block: log.blockNumber, blockHash: log.blockHash, hash: log.transactionHash, index: log.index };
  }

  return {
    eventNames: Object.fromEntries(entries.map((entry) => [entry.name, entry.abi.filter((fragment) => fragment.type === 'event').map((event) => event.name)])),
    async summary(signal) {
      await check(signal);
      const [total, oracle, paused] = await Promise.all([audit.totalAudits(), audit.activeOracle(), audit.paused()]);
      signal.throwIfAborted();
      return { total, oracle, paused };
    },
    async records(ids, signal) {
      await check(signal);
      const rows = [];
      for (let index = 0; index < ids.length; index += 4) {
        rows.push(...await Promise.all(ids.slice(index, index + 4).map(async (id) => ({ auditId: String(id), record: await audit.getAudit(id) }))));
        signal.throwIfAborted();
      }
      return rows.map(({ auditId, record }) => ({ auditId, imageId: record.imageId, modelVersion: record.modelVersion,
        predictedRequestsScaled: record.predictedRequestsScaled, shouldCache: record.shouldCache, reportHash: record.reportHash,
        inputDataHash: record.inputDataHash, reportURI: record.reportURI, oracle: record.oracle, publishedAt: record.publishedAt,
        periodStart: record.periodStart, periodEnd: record.periodEnd }));
    },
    async registration(model, signal) {
      await check(signal);
      const registered = await audit.isModelRegistered(model);
      signal.throwIfAborted();
      return registered;
    },
    async eventTime(number, signal) {
      await check(signal);
      const block = await provider.getBlock(number);
      signal.throwIfAborted();
      return block ? new Date(block.timestamp * 1000).toISOString() : null;
    },
    async publication(record, signal) {
      await check(signal);
      let high = await provider.getBlockNumber();
      let low = registry.deploymentBlock;
      while (low < high) {
        const mid = Math.floor((low + high) / 2);
        const block = await provider.getBlock(mid);
        signal.throwIfAborted();
        if (!block) return null;
        if (BigInt(block.timestamp) < record.publishedAt) low = mid + 1;
        else high = mid;
      }
      const filter = audit.filters.AuditPublished(record.auditId);
      const logs = await audit.queryFilter(filter, low, low);
      signal.throwIfAborted();
      const match = logs.find((log) => log.args?.imageId === record.imageId && log.args?.reportHash === record.reportHash &&
        log.args?.modelVersion === record.modelVersion);
      return match ? eventRow(registry, match) : null;
    },
    async events({ contract, name, through }, signal) {
      await check(signal);
      const to = through ?? await provider.getBlockNumber();
      const selected = entries.filter((entry) => !contract || entry.name === contract);
      const floor = Math.min(...selected.map((entry) => entry.deploymentBlock));
      const from = Math.max(0, floor, to - eventWindow + 1);
      const logs = await Promise.all(selected.map(async (entry) => {
        if (to < entry.deploymentBlock || (name && !entry.contract.interface.hasEvent(name))) return [];
        const rangeStart = Math.max(from, entry.deploymentBlock);
        if (rangeStart > to) return [];
        const result = await entry.contract.queryFilter(name || '*', rangeStart, to);
        return result.filter((log) => log.fragment).map((log) => eventRow(entry, log));
      }));
      signal.throwIfAborted();
      return { items: uniqueLogs(logs.flat()), from, to, next: from > floor ? from - 1 : null };
    },
  };
}
