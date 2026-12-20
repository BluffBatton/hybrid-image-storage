const errorMessages = {
  401: 'Sign in again with your wallet.',
  403: 'Your wallet does not have access to this action.',
  404: 'The requested resource could not be found.',
  409: 'The request conflicts with the current state.',
  413: 'The request exceeds the allowed upload size.',
  422: 'The request contains invalid or missing information.',
  503: 'The service is temporarily unavailable.',
};

export class ApiError extends Error {
  constructor(status, message) {
    super(message ?? errorMessages[status] ?? 'The request could not be completed.');
    this.name = 'ApiError';
    this.status = status;
  }
}

// A newer request cancels only its predecessor. Leaving the page cancels both.
export function replaceRequest(previous, parent) {
  previous?.abort();
  const controller = new AbortController();
  return { signal: AbortSignal.any([parent, controller.signal]), abort: () => controller.abort() };
}

export function createApiClient(baseUrl, { getSession, onUnauthorized, fetcher = globalThis.fetch } = {}) {
  let base;
  try {
    const url = new URL(baseUrl);
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password && !url.search && !url.hash) {
      base = url.href.replace(/\/+$/, '');
    }
  } catch {
    // Keep the shell usable even when the configured API URL is invalid.
  }

  return async function request(path, {
    method = 'GET', json, body, binary = false, authenticated = false, token, signal, acceptUnavailable = false,
  } = {}) {
    if (!base || !path.startsWith('/api/')) throw new ApiError(0, 'The API URL is not configured correctly.');
    const current = authenticated ? getSession?.() : null;
    if (authenticated && !current) throw new ApiError(401);

    const cancellation = AbortSignal.any([signal, current?.signal, AbortSignal.timeout(15_000)].filter(Boolean));
    const headers = new Headers({ Accept: binary ? '*/*' : 'application/json' });
    const bearer = token ?? current?.token;
    if (bearer) headers.set('Authorization', `Bearer ${bearer}`);
    if (json !== undefined) {
      headers.set('Content-Type', 'application/json');
      body = JSON.stringify(json);
    }

    try {
      const response = await fetcher(base + path, {
        method, headers, body, signal: cancellation, credentials: 'omit', redirect: 'error', cache: 'no-store',
      });
      cancellation.throwIfAborted();
      if (!response.ok && !(acceptUnavailable && path === '/api/health' && response.status === 503)) {
        if (response.status === 401 && current) onUnauthorized?.(current);
        throw new ApiError(response.status);
      }
      if (binary) {
        const blob = await response.blob();
        cancellation.throwIfAborted();
        return {
          blob,
          storageSource: response.headers.get('X-Storage-Source'),
          originalSha256: response.headers.get('X-Original-SHA256'),
        };
      }
      const data = await response.json();
      cancellation.throwIfAborted();
      return data;
    } catch (error) {
      if (error instanceof ApiError) throw error;
      if (signal?.aborted || current?.signal.aborted) cancellation.throwIfAborted();
      if (error.name === 'TimeoutError') throw new ApiError(0, 'The API took too long to respond.');
      if (error instanceof SyntaxError) throw new ApiError(0, 'The API returned an unreadable response.');
      throw new ApiError(0, 'The API could not be reached.');
    }
  };
}
