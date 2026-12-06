const TOKEN_KEY = "ssc_prep_token";

// Earlier releases persisted answer-bearing lesson packages in sessionStorage
// under these key prefixes. They are purged on every sign-in, sign-out and
// session expiry, and once at start-up (see api.ts), so private lesson content
// cannot survive a logout, an expired session or an account switch.
const LEGACY_PRIVATE_KEY_PREFIXES = ["ssc_topic_package_"];

type TokenListener = () => void;
const tokenListeners = new Set<TokenListener>();

function purgeStore(store: Storage): void {
  const doomed: string[] = [];
  for (let index = 0; index < store.length; index += 1) {
    const key = store.key(index);
    if (key && LEGACY_PRIVATE_KEY_PREFIXES.some((prefix) => key.startsWith(prefix))) {
      doomed.push(key);
    }
  }
  doomed.forEach((key) => store.removeItem(key));
}

export function purgeLegacyPrivateStorage(): void {
  for (const getStore of [() => window.sessionStorage, () => window.localStorage]) {
    try {
      purgeStore(getStore());
    } catch {
      // Storage may be unavailable (private mode); there is nothing to purge then.
    }
  }
}

/** Runs the listener after every token change. Returns an unsubscribe function. */
export function subscribeTokenChange(listener: TokenListener): () => void {
  tokenListeners.add(listener);
  return () => tokenListeners.delete(listener);
}

function notifyTokenChange(): void {
  purgeLegacyPrivateStorage();
  tokenListeners.forEach((listener) => {
    try {
      listener();
    } catch {
      // A failing listener must never block sign-in or sign-out.
    }
  });
}

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token);
  notifyTokenChange();
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY);
  notifyTokenChange();
}

/**
 * Reads the `exp` claim (milliseconds since the epoch) without verifying the
 * signature. This is only used to end the session in the browser on time; the
 * server remains the authority. Returns null when no readable expiry exists.
 */
export function tokenExpiresAt(token: string | null): number | null {
  if (!token) return null;
  const parts = token.split(".");
  if (parts.length !== 3) return null;
  try {
    const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const claims = JSON.parse(atob(base64 + "=".repeat((4 - (base64.length % 4)) % 4)));
    return typeof claims.exp === "number" && Number.isFinite(claims.exp) ? claims.exp * 1000 : null;
  } catch {
    return null;
  }
}

export function isTokenExpired(token: string | null, now: number = Date.now()): boolean {
  const expiresAt = tokenExpiresAt(token);
  return expiresAt !== null && now >= expiresAt;
}

export function isAuthenticated(): boolean {
  return Boolean(getToken());
}
