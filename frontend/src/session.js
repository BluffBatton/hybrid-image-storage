import { chainId } from './config.js';
import { ApiError } from './api.js';
import { isWalletRejection } from './wallet.js';

function sameAddress(a, b) {
  return typeof a === 'string' && typeof b === 'string' && a.toLowerCase() === b.toLowerCase();
}

function matchesScope(record, wallet, deployment) {
  return sameAddress(record?.address, wallet.address) && chainId(record?.chain_id) === deployment.chainId &&
    record?.deployment_id === deployment.id;
}

function deploymentKey(deployment) {
  return deployment && JSON.stringify([deployment.chainId, deployment.id, ...deployment.contracts.map((item) => item.address)]);
}

export function createSession({ wallet, api, onChange }) {
  const state = { account: null, deployment: null, profile: null, busy: null, message: null };
  let scope = new AbortController();
  let token = null;
  let expiresAt = 0;
  let expiryTimer;
  let watchAccount = true;
  let walletRevision = 0;
  let unwatch;
  let refreshing = false;

  function snapshot() {
    return { ...state, wrongNetwork: Boolean(state.account && state.deployment &&
      state.account.chainId !== state.deployment.chainId) };
  }

  function notify() {
    onChange?.(snapshot());
  }

  function invalidate(message = null) {
    scope.abort();
    scope = new AbortController();
    clearTimeout(expiryTimer);
    token = null;
    expiresAt = 0;
    state.profile = null;
    state.busy = null;
    state.message = message;
  }

  async function updateWallet() {
    if (!watchAccount) return;
    const revision = ++walletRevision;
    invalidate();
    state.account = null;
    notify();
    try {
      const account = await wallet.read();
      if (revision === walletRevision) state.account = account;
    } catch {
      if (revision === walletRevision) state.message = 'Could not read the wallet connection.';
    }
    if (revision === walletRevision) notify();
  }

  async function walletAction(action, pending, rejected) {
    const revision = ++walletRevision;
    invalidate();
    state.busy = pending;
    notify();
    try {
      const account = await action();
      if (revision === walletRevision) state.account = account;
    } catch (error) {
      if (revision === walletRevision) {
        state.message = isWalletRejection(error) ? rejected :
          [error, error?.error, error?.info?.error].some((cause) => cause?.code === 4902) ?
            'Add the expected network in your wallet, then try switching again.' : 'The wallet could not complete this request.';
      }
    } finally {
      if (revision === walletRevision) {
        state.busy = null;
        notify();
      }
    }
  }

  function scheduleExpiry() {
    clearTimeout(expiryTimer);
    expiryTimer = setTimeout(() => {
      invalidate('Your session expired. Sign in again to continue.');
      notify();
    }, Math.max(0, expiresAt - Date.now()));
  }

  function setProfile(profile) {
    const profileExpiry = Date.parse(profile.session_expires_at);
    if (!Number.isFinite(profileExpiry) || profileExpiry <= Date.now() || !Array.isArray(profile.roles)) {
      throw new Error('Invalid session profile');
    }
    expiresAt = Math.min(expiresAt, profileExpiry);
    state.profile = { address: profile.address, roles: profile.roles.filter((role) => ['user', 'owner', 'operator'].includes(role)) };
    scheduleExpiry();
  }

  return {
    snapshot,
    async start() {
      if (unwatch) return;
      unwatch = wallet.watch(updateWallet, () => {
        walletRevision += 1;
        invalidate('The wallet disconnected.');
        state.account = null;
        notify();
      });
      if (wallet.available) await updateWallet();
    },
    stop() {
      walletRevision += 1;
      unwatch?.();
      unwatch = null;
      invalidate();
    },
    setDeployment(deployment) {
      if (deploymentKey(state.deployment) === deploymentKey(deployment)) return;
      // A health refresh can finish while the wallet connection prompt is open.
      if (state.busy !== 'Connecting' && state.busy !== 'Switching network') invalidate();
      state.deployment = deployment;
      notify();
    },
    async connect() {
      if (state.busy) return;
      if (!wallet.available) {
        state.message = 'No Ethereum wallet detected. Install or enable an EIP-1193 wallet, then reload the page.';
        notify();
        return;
      }
      watchAccount = true;
      await walletAction(wallet.connect, 'Connecting', 'You declined the wallet connection.');
    },
    async switchNetwork() {
      if (state.busy || !state.account || !state.deployment || !snapshot().wrongNetwork) return;
      const expected = state.deployment.chainId;
      await walletAction(async () => {
        await wallet.switchNetwork(expected);
        return wallet.read();
      }, 'Switching network', 'You declined the network switch.');
    },
    disconnect() {
      walletRevision += 1;
      watchAccount = false;
      invalidate();
      state.account = null;
      notify();
    },
    async signIn() {
      const { account, deployment } = state;
      if (state.busy || state.profile || !account || !deployment || snapshot().wrongNetwork) return;
      invalidate();
      const { signal } = scope;
      state.busy = 'Signing in';
      notify();
      try {
        const nonce = await api(`/api/auth/nonce?${new URLSearchParams({ address: account.address })}`, { signal });
        if (!matchesScope(nonce, account, deployment) || typeof nonce.message !== 'string' || typeof nonce.nonce !== 'string') {
          throw new ApiError(0, 'The sign-in challenge does not match the active deployment.');
        }
        signal.throwIfAborted();
        const signature = await wallet.signMessage(account.address, nonce.message);
        signal.throwIfAborted();
        const current = await wallet.read();
        signal.throwIfAborted();
        if (!sameAddress(current?.address, account.address) || current?.chainId !== account.chainId) {
          await updateWallet();
          return;
        }
        const verified = await api('/api/auth/verify', {
          method: 'POST', json: { address: account.address, signature, nonce: nonce.nonce }, signal,
        });
        if (!matchesScope(verified, account, deployment) || verified.token_type !== 'bearer' || !verified.access_token) {
          throw new ApiError(0, 'The sign-in response does not match the active deployment.');
        }
        const profile = await api('/api/auth/me', { token: verified.access_token, signal });
        signal.throwIfAborted();
        const latest = await wallet.read();
        signal.throwIfAborted();
        if (!sameAddress(latest?.address, account.address) || latest?.chainId !== account.chainId) {
          await updateWallet();
          return;
        }
        const deadline = Date.parse(verified.expires_at);
        if (!matchesScope(profile, account, deployment) || !Number.isFinite(deadline) || deadline <= Date.now()) {
          throw new ApiError(0, 'The session does not match the active wallet.');
        }
        expiresAt = deadline;
        setProfile(profile);
        token = verified.access_token;
      } catch (error) {
        if (!signal.aborted) {
          state.message = isWalletRejection(error) ? 'You declined the signature. You can try signing in again.' :
            error instanceof ApiError ? error.message : 'Wallet sign-in failed. Please try again.';
        }
      } finally {
        if (!signal.aborted) {
          state.busy = null;
          notify();
        }
      }
    },
    credentials() {
      return token && expiresAt > Date.now() ? { token, signal: scope.signal } : null;
    },
    unauthorized(credentials) {
      if (credentials.signal !== scope.signal || credentials.token !== token) return;
      invalidate('Your session ended. Sign in again to continue.');
      notify();
    },
    async refreshProfile() {
      if (refreshing || !token || !state.profile) return;
      refreshing = true;
      const { signal } = scope;
      try {
        const profile = await api('/api/auth/me', { authenticated: true, signal });
        signal.throwIfAborted();
        if (!matchesScope(profile, state.account, state.deployment)) throw new Error('Invalid session scope');
        setProfile(profile);
        notify();
      } catch {
        if (!signal.aborted) {
          invalidate('Could not refresh the session. Sign in again to continue.');
          notify();
        }
      } finally {
        refreshing = false;
      }
    },
  };
}
