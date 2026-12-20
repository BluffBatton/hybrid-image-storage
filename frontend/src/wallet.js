import { BrowserProvider, getAddress, isAddress } from 'ethers';
import { chainId } from './config.js';

export function isWalletRejection(error) {
  return [error, error?.error, error?.info?.error].some(
    (cause) => cause?.code === 4001 || cause?.code === 'ACTION_REJECTED',
  );
}

export function createWallet(transport) {
  const available = typeof transport?.request === 'function';
  const provider = available ? new BrowserProvider(transport, 'any', { cacheTimeout: -1 }) : null;

  async function read(accounts) {
    if (!available) return null;
    const [addresses, id] = await Promise.all([
      accounts ?? transport.request({ method: 'eth_accounts' }),
      transport.request({ method: 'eth_chainId' }),
    ]);
    const address = addresses?.[0];
    return isAddress(address ?? '') ? { address: getAddress(address), chainId: chainId(id) } : null;
  }

  return {
    available,
    provider,
    read,
    async connect() {
      return read(await transport.request({ method: 'eth_requestAccounts' }));
    },
    async switchNetwork(expected) {
      await transport.request({
        method: 'wallet_switchEthereumChain', params: [{ chainId: `0x${BigInt(expected).toString(16)}` }],
      });
    },
    async signMessage(address, message) {
      return (await provider.getSigner(address)).signMessage(message);
    },
    watch(onChange, onDisconnect) {
      const handlers = [['accountsChanged', onChange], ['chainChanged', onChange], ['disconnect', onDisconnect]];
      for (const [event, handler] of handlers) transport?.on?.(event, handler);
      return () => {
        for (const [event, handler] of handlers) transport?.removeListener?.(event, handler);
      };
    },
  };
}
