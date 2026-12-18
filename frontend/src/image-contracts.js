import { Contract, isAddress, JsonRpcProvider, parseEther, ZeroAddress } from 'ethers';
import { chainId } from './config.js';
import { sameAddress, UploadInputError } from './images.js';
import { isWalletRejection } from './wallet.js';

const MAX_UINT128 = (1n << 128n) - 1n;
const LOG_BLOCKS = 5_000;
const PURCHASE_SECONDS = 300n;
const RECEIPT_TIMEOUT_MS = 90_000;
export const txHashPattern = /^0x[0-9a-f]{64}$/i;

export const localReadProvider = new JsonRpcProvider(
  import.meta.env?.VITE_LOCAL_RPC_URL || 'http://127.0.0.1:8545',
  undefined, { batchMaxCount: 1, cacheTimeout: -1 },
);

const messages = {
  AlreadyHasAccess: 'This wallet already has access.',
  SaleDisabled: 'This image is not for sale.',
  WrongPayment: 'The price changed. Review the current price and try again.',
  DeadlineExpired: 'The purchase deadline passed. Request a new quote.',
  ImageNotActive: 'This image is suspended or its registry is paused.',
  ImageNotFound: 'The image was not found on this network.',
  NotOwner: 'Only the current on-chain owner can do this.',
  AccessNotGranted: 'This wallet has no grant to revoke.',
  InvalidImageTransition: 'The image status changed. Refresh and try again.',
  InvalidParameters: 'The contract rejected these values.',
  EnforcedPause: 'The contract is paused.',
  InsufficientBalance: 'The withdrawable balance has changed.',
  TransferFailed: 'The withdrawal transfer failed.',
  CALL_EXCEPTION: 'The transaction reverted.',
  INSUFFICIENT_FUNDS: 'The wallet has insufficient funds for the price and network fee.',
  NETWORK_ERROR: 'The wallet network or RPC connection changed.',
  TIMEOUT: 'The transaction status is unknown. Check your wallet before trying again.',
  SERVER_ERROR: 'The RPC service could not complete the request.',
  UNKNOWN_ERROR: 'The wallet could not confirm this request. Check its activity before trying again.',
};

export class ImageActionError extends Error {}

export function actionMessage(error, contracts = []) {
  if (isWalletRejection(error)) return 'You declined the wallet transaction.';
  if (error?.code === 'TRANSACTION_REPLACED' && error.cancelled) return 'The wallet transaction was cancelled or replaced.';
  if (error instanceof ImageActionError || error instanceof UploadInputError || error?.name === 'ApiError') return error.message;
  const data = [error?.data, error?.info?.error?.data?.data, error?.info?.error?.data]
    .find((value) => typeof value === 'string');
  let reason = error?.revert?.name;
  if (!reason && data) {
    for (const contract of contracts) {
      try {
        reason = contract.interface.parseError(data)?.name;
        if (reason) break;
      } catch {
        // Another ABI may define this custom error.
      }
    }
  }
  return messages[reason] ?? messages[error?.code] ?? 'The operation could not be completed. Try again after checking the current state.';
}

export function salePrice(value, enabled) {
  try {
    const price = parseEther(value.trim() || '0');
    if (price < 0n || price > MAX_UINT128 || (enabled && price === 0n)) throw new Error();
    return price;
  } catch {
    throw new ImageActionError('Enter an ETH price within the contract range, with up to 18 decimal places. A listed price must be positive.');
  }
}

export function recipientAddress(value) {
  const address = value.trim();
  if (!isAddress(address) || sameAddress(address, ZeroAddress)) {
    throw new ImageActionError('Enter a valid Ethereum wallet address.');
  }
  return address;
}

export function readProvider(deployment, wallet) {
  return deployment.chainId === '31337' ? localReadProvider : wallet.provider;
}

export async function checkReadNetwork(provider, expected, signal, message, ErrorType = Error) {
  signal.throwIfAborted();
  if (!provider || chainId((await provider.getNetwork()).chainId) !== expected) {
    throw new ErrorType(message);
  }
  signal.throwIfAborted();
}

export function applyAccessEvents(events) {
  const rights = new Map();
  for (const event of events.toSorted((a, b) => a.blockNumber - b.blockNumber || a.index - b.index)) {
    const { imageId, user, buyer } = event.args;
    const address = buyer ?? user;
    const key = `${imageId}:${address.toLowerCase()}`;
    if (event.eventName === 'AccessRevoked') rights.delete(key);
    else rights.set(key, { imageId: imageId.toString(), address, purchased: event.eventName === 'AccessPurchased' });
  }
  return [...rights.values()];
}

async function queryLogs(provider, contract, topics, fromBlock, toBlock, signal) {
  const events = [];
  for (let start = fromBlock; start <= toBlock; start += LOG_BLOCKS) {
    signal?.throwIfAborted();
    const end = Math.min(start + LOG_BLOCKS - 1, toBlock);
    const logs = await provider.getLogs({ address: contract.target, fromBlock: start, toBlock: end, topics });
    for (const log of logs) {
      const decoded = contract.interface.parseLog(log);
      if (decoded) events.push({ ...log, eventName: decoded.name, args: decoded.args });
    }
  }
  signal?.throwIfAborted();
  return events;
}

export function imageChain(deployment, wallet, { address, signal, isAuthorized }) {
  const local = deployment.chainId === '31337';
  const provider = readProvider(deployment, wallet);
  const imageEntry = deployment.contracts.find((entry) => entry.name === 'ImageRegistry');
  const paymentEntry = deployment.contracts.find((entry) => entry.name === 'AccessPayment');
  const registry = new Contract(imageEntry.address, imageEntry.abi, provider);
  const payment = new Contract(paymentEntry.address, paymentEntry.abi, provider);
  const contracts = [registry, payment];

  const checkRead = () => checkReadNetwork(provider, deployment.chainId, signal,
    'Connect a wallet on the active network to continue.', ImageActionError);

  async function writer(contract, ownerImage) {
    signal.throwIfAborted();
    if (!isAuthorized() || !wallet.provider) throw new ImageActionError('Sign in with your wallet to continue.');
    const connected = await wallet.read();
    if (!sameAddress(connected?.address, address) || connected?.chainId !== deployment.chainId) {
      throw new ImageActionError('The account or network changed. Sign in again.');
    }
    await checkRead();
    if (local) {
      const [actual, expected] = await Promise.all([wallet.provider.getBlock(0), provider.getBlock(0)]);
      if (!actual || actual.hash !== expected?.hash) {
        throw new ImageActionError('Your wallet is connected to a different Hardhat instance. Select this deployment’s RPC URL.');
      }
    }
    if (ownerImage && !sameAddress(await registry.ownerOf(ownerImage), address)) {
      throw new ImageActionError('Only the current on-chain owner can do this.');
    }
    const signer = await wallet.provider.getSigner(address);
    signal.throwIfAborted();
    if (!isAuthorized()) throw new ImageActionError('Your wallet session ended. Sign in again.');
    return contract.connect(signer);
  }

  async function quote(id) {
    await checkRead();
    const [terms, access, active, paused] = await Promise.all([
      payment.getSale(id), payment.hasAccess(id, address), registry.isImageActive(id), payment.paused(),
    ]);
    signal.throwIfAborted();
    if (access) throw new ImageActionError('This wallet already has access.');
    if (!active || paused || !terms.enabled || !terms.priceWei) throw new ImageActionError('This image is not currently for sale.');
    return terms.priceWei;
  }

  return {
    contracts,
    registryAddress: registry.target,
    async read(id) {
      await checkRead();
      const [image, terms, access, registryPaused, paymentPaused] = await Promise.all([
        registry.getImage(id), payment.getSale(id), address ? payment.hasAccess(id, address) : null,
        registry.paused(), payment.paused(),
      ]);
      signal.throwIfAborted();
      return {
        owner: image.owner, cid: image.cid, originalHash: image.originalHash,
        status: image.status === 1n ? 'Active' : 'Suspended',
        registeredAt: image.registeredAt,
        price: terms.priceWei, sale: terms.enabled, access, registryPaused, paymentPaused,
      };
    },
    async hasAccess(id, viewer) {
      await checkRead();
      return payment.hasAccess(id, viewer);
    },
    async originalHash(id) {
      await checkRead();
      return (await registry.getImage(id)).originalHash;
    },
    async latestBlock() {
      await checkRead();
      const block = await provider.getBlock('latest');
      if (!block) throw new ImageActionError('The latest block could not be read.');
      return block;
    },
    async receipt(hash) {
      await checkRead();
      return provider.getTransactionReceipt(hash);
    },
    async findRegistration({ cid, originalHash, fromBlock }) {
      const block = await this.latestBlock();
      const topic = registry.interface.encodeFilterTopics('ImageRegistered', [null, address, originalHash]);
      const events = (await queryLogs(provider, registry, topic, fromBlock, block.number, signal))
        .filter((event) => event.args.cid === cid);
      if (events.length > 1) throw new ImageActionError('More than one matching registration was found. Check your wallet activity.');
      return events[0]?.transactionHash ?? null;
    },
    async register(cid, originalHash, beforeSend) {
      const contract = await writer(registry);
      await contract.registerImage.staticCall(cid, originalHash);
      signal.throwIfAborted();
      if (!isAuthorized()) throw new ImageActionError('Your wallet session ended. Sign in again.');
      beforeSend();
      return contract.registerImage(cid, originalHash);
    },
    quote,
    async purchase(id, quotedPrice) {
      const contract = await writer(payment);
      if (await quote(id) !== quotedPrice) throw new ImageActionError('The price changed. Review the current price and try again.');
      const block = await this.latestBlock();
      signal.throwIfAborted();
      if (!isAuthorized()) throw new ImageActionError('Your wallet session ended. Sign in again.');
      return contract.buyAccess(id, BigInt(block.timestamp) + PURCHASE_SECONDS, { value: quotedPrice });
    },
    async ownerAction(method, id, ...args) {
      const contract = await writer(['suspendImage', 'activateImage'].includes(method) ? registry : payment, id);
      return contract[method](id, ...args);
    },
    async balance() {
      await checkRead();
      const [amount, paused] = await Promise.all([payment.balanceOf(address), payment.paused()]);
      return { amount, paused };
    },
    async withdraw() {
      const contract = await writer(payment);
      const amount = await payment.balanceOf(address);
      if (amount === 0n) throw new ImageActionError('There is no balance to withdraw.');
      signal.throwIfAborted();
      if (!isAuthorized()) throw new ImageActionError('Your wallet session ended. Sign in again.');
      return contract.withdraw(amount);
    },
    async accessRights(images) {
      if (!images.length) return [];
      const head = await this.latestBlock();
      const from = paymentEntry.deploymentTx;
      const block = txHashPattern.test(from ?? '') ? await provider.getTransactionReceipt(from) : null;
      if (!local && !block) throw new ImageActionError('The contract deployment block could not be verified.');
      const ids = images.map((image) => image.image_id);
      const topics = ['AccessGranted', 'AccessPurchased', 'AccessRevoked'].map((name) => payment.interface.getEvent(name).topicHash);
      const rights = [];
      for (let index = 0; index < ids.length; index += 25) {
        const idsAsTopics = ids.slice(index, index + 25)
          .map((id) => payment.interface.encodeFilterTopics('AccessGranted', [id])[1]);
        const logs = await queryLogs(provider, payment, [topics, idsAsTopics], block?.blockNumber ?? 0, head.number, signal);
        rights.push(...applyAccessEvents(logs));
      }
      const result = [];
      for (const right of rights) {
        signal.throwIfAborted();
        const [owner, active] = await Promise.all([
          registry.ownerOf(right.imageId, { blockTag: head.number }),
          payment.hasAccess(right.imageId, right.address, { blockTag: head.number }),
        ]);
        if (sameAddress(owner, address)) result.push({ ...right, active });
      }
      signal.throwIfAborted();
      return result;
    },
  };
}

export async function waitForTransaction(tx, report, remember = () => {}) {
  remember(tx.hash);
  report('pending', 'Transaction pending', tx.hash);
  let receipt;
  try {
    receipt = await tx.wait(1, RECEIPT_TIMEOUT_MS);
  } catch (error) {
    if (error.code !== 'TRANSACTION_REPLACED' || error.cancelled) throw error;
    receipt = error.receipt;
    remember(error.replacement.hash);
  }
  if (receipt?.status !== 1) throw new ImageActionError('The transaction did not confirm successfully.');
  const hash = receipt.hash ?? tx.hash;
  report('confirmed', `Confirmed in block #${receipt.blockNumber}`, hash);
  return { receipt, hash };
}

