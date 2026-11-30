import { getAddress, isAddress } from 'ethers';
import { chainId } from './config.js';
import { chainId as sepoliaId, contracts as sepoliaContracts } from '../../contracts/deployments/sepolia.json';
import { abi as imageRegistryAbi } from '../../contracts/artifacts/contracts/ImageRegistry.sol/ImageRegistry.json';
import { abi as accessPaymentAbi } from '../../contracts/artifacts/contracts/AccessPayment.sol/AccessPayment.json';
import { abi as cacheAuditRegistryAbi } from '../../contracts/artifacts/contracts/CacheAuditRegistry.sol/CacheAuditRegistry.json';

const contracts = {
  ImageRegistry: { label: 'Image Registry', abi: imageRegistryAbi },
  AccessPayment: { label: 'Access Payment', abi: accessPaymentAbi },
  CacheAuditRegistry: { label: 'Cache Audit Registry', abi: cacheAuditRegistryAbi },
};

export function deploymentFromHealth(health) {
  const id = chainId(health?.chain_id);
  const rpc = health?.components?.ethereum_rpc;
  if (!['31337', String(sepoliaId)].includes(id) || chainId(rpc?.expected_chain_id) !== id ||
      typeof health.deployment_id !== 'string' || !health.deployment_id || rpc.deployment_id !== health.deployment_id) return null;

  const entries = [];
  for (const [name, definition] of Object.entries(contracts)) {
    const address = rpc.contracts?.[name];
    if (!isAddress(address ?? '') || (id === String(sepoliaId) &&
        address.toLowerCase() !== sepoliaContracts[name].address.toLowerCase())) return null;
    const deploymentTx = id === String(sepoliaId) ? sepoliaContracts[name].txHash : undefined;
    const deploymentBlock = id === String(sepoliaId) ? sepoliaContracts[name].blockNumber : 0;
    entries.push({ ...definition, name, address: getAddress(address), deploymentTx, deploymentBlock });
  }
  return { id: health.deployment_id, chainId: id, contracts: entries };
}
