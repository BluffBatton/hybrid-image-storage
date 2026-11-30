import { Contract } from 'ethers';
import { localReadProvider } from './image-contracts.js';
import { chainId } from './config.js';
import { sameAddress } from './images.js';
import { utcPeriod } from './ml.js';

export const txHashPattern = /^0x[0-9a-f]{64}$/i;
function sameHash(a, b) {
  const normalize = (value) => typeof value === 'string' ? value.toLowerCase().replace(/^0x/, '') : '';
  const lhs = normalize(a);
  return /^[0-9a-f]{64}$/.test(lhs) && lhs === normalize(b);
}

export function sameForecast(job, forecast) {
  return typeof job?.forecast_id === 'string' && job.forecast_id === forecast.forecast_id &&
    job.image_id === forecast.image_id && sameHash(job.model_sha256, forecast.model_sha256);
}

export function matchesAudit(record, job, forecast) {
  const period = utcPeriod(forecast);
  return Boolean(period && record && job.status === 'confirmed' && sameForecast(job, forecast) &&
    String(record.imageId) === forecast.image_id && sameHash(record.modelVersion, forecast.model_sha256) &&
    sameHash(record.reportHash, job.report_hash) && sameHash(record.inputDataHash, job.input_data_hash) &&
    record.reportURI === job.report_uri && record.shouldCache === forecast.should_cache &&
    BigInt(Date.parse(period.start) / 1000) === record.periodStart && BigInt(Date.parse(period.end) / 1000) === record.periodEnd &&
    Math.abs(Number(record.predictedRequestsScaled) / 100 - forecast.predicted_count) <= 0.005000001);
}

export function analysisChain(deployment, wallet) {
  const provider = deployment.chainId === '31337' ? localReadProvider : wallet.provider;
  const contract = (name) => {
    const entry = deployment.contracts.find((item) => item.name === name);
    return new Contract(entry.address, entry.abi, provider);
  };
  const audit = contract('CacheAuditRegistry');
  const registry = contract('ImageRegistry');

  async function check(signal) {
    signal.throwIfAborted();
    if (!provider || chainId((await provider.getNetwork()).chainId) !== deployment.chainId) throw new Error('Wrong RPC network');
    signal.throwIfAborted();
  }

  return {
    async registeredImages(signal) {
      await check(signal);
      const count = (await registry.totalImages()).toString();
      signal.throwIfAborted();
      return count;
    },
    async recentEvents(signal) {
      await check(signal);
      const last = await provider.getBlockNumber();
      // Read a bounded recent window instead of scanning the chain from genesis.
      const first = Math.max(0, last - 1023);
      const lists = await Promise.all([
        registry.queryFilter('ImageRegistered', first, last),
        registry.queryFilter('ImageStatusChanged', first, last),
        audit.queryFilter('AuditPublished', first, last),
      ]);
      signal.throwIfAborted();
      return lists.flat().toSorted((a, b) => b.blockNumber - a.blockNumber || b.index - a.index).slice(0, 5).map((event) => ({
        label: { ImageRegistered: 'Image registered', ImageStatusChanged: 'Image status changed', AuditPublished: 'Audit published' }[event.eventName],
        imageId: event.args.imageId.toString(), hash: event.transactionHash, block: event.blockNumber,
      }));
    },
    async modelRegistered(hash, signal) {
      await check(signal);
      if (!txHashPattern.test('0x' + hash)) throw new Error('Invalid model hash');
      const registered = await audit.isModelRegistered('0x' + hash);
      signal.throwIfAborted();
      return registered;
    },
    async verify(job, forecast, signal) {
      if (!sameForecast(job, forecast) || !job.audit_id || !txHashPattern.test(job.tx_hash ?? '')) return false;
      await check(signal);
      const [record, receipt] = await Promise.all([audit.getAudit(job.audit_id), provider.getTransactionReceipt(job.tx_hash)]);
      signal.throwIfAborted();
      if (!matchesAudit(record, job, forecast) || receipt?.status !== 1 || !sameAddress(receipt.to, audit.target)) return false;
      const event = receipt.logs.filter((log) => sameAddress(log.address, audit.target)).some((log) => {
        const event = audit.interface.parseLog(log);
        return event?.name === 'AuditPublished' && String(event.args.auditId) === job.audit_id &&
          String(event.args.imageId) === forecast.image_id && sameAddress(event.args.reportHash, record.reportHash) &&
          sameAddress(event.args.modelVersion, record.modelVersion);
      });
      await check(signal);
      return event;
    },
  };
}
