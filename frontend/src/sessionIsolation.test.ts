// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const TOPIC = 7;

function b64url(value: object): string {
  return btoa(JSON.stringify(value)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** Unsigned structure only: the client never verifies tokens, it just reads `exp`. */
function jwt(label: string, expiresInSeconds = 3600): string {
  const exp = Math.floor(Date.now() / 1000) + expiresInSeconds;
  return `${b64url({alg: "HS256", typ: "JWT"})}.${b64url({sub: label, exp})}.sig-${label}`;
}

type Deferred = {promise: Promise<Response>; resolve: (r: Response) => void};
function deferred(): Deferred {
  let resolve!: (r: Response) => void;
  const promise = new Promise<Response>((res) => { resolve = res; });
  return {promise, resolve};
}

function pkg(owner: string) {
  return new Response(
    JSON.stringify({topic: {id: TOPIC}, lessons: [], archetypes: [], solved_examples: [{owner}]}),
    {status: 200, headers: {"Content-Type": "application/json"}},
  );
}

function ownerOf(init: RequestInit | undefined): string {
  const auth = new Headers(init?.headers).get("Authorization") ?? "";
  return auth.replace("Bearer ", "");
}

let fetchMock: ReturnType<typeof vi.fn>;
let queue: Deferred[];

// Each test re-imports the app modules, and every import registers its own
// window/document listeners. Remove whatever a test registered so that earlier
// module instances cannot react to later tests' events (production loads once).
const registered: Array<[EventTarget, string, EventListenerOrEventListenerObject]> = [];
function trackListeners(target: EventTarget) {
  const original = target.addEventListener.bind(target);
  vi.spyOn(target, "addEventListener").mockImplementation(
    (type: string, listener: EventListenerOrEventListenerObject | null, options?: unknown) => {
      if (listener) registered.push([target, type, listener]);
      original(type, listener as EventListenerOrEventListenerObject, options as AddEventListenerOptions);
    },
  );
}

async function load() {
  vi.resetModules();
  const auth = await import("./auth");
  const api = await import("./api");
  const session = await import("./session");
  session.resetSessionExpiryState();
  return {auth, api, session};
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  queue = [];
  trackListeners(window);
  trackListeners(document);
  // Default: answer immediately with content labelled by the requesting token.
  // Tests that need a request to stay "in flight" push a Deferred onto `queue`.
  fetchMock = vi.fn().mockImplementation((_url: string, init?: RequestInit) => {
    const next = queue.shift();
    return next ? next.promise : Promise.resolve(pkg(ownerOf(init)));
  });
  window.fetch = fetchMock as unknown as typeof window.fetch;
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  while (registered.length) {
    const [target, type, listener] = registered.pop()!;
    target.removeEventListener(type, listener);
  }
});

function expiredEvents(session: { SESSION_EXPIRED_EVENT: string }) {
  const handler = vi.fn();
  window.addEventListener(session.SESSION_EXPIRED_EVENT, handler);
  return handler;
}

describe("in-flight requests across a session change", () => {
  it("logout while a lesson request is in flight: the old response is discarded, never returned or cached", async () => {
    const {auth, api} = await load();
    const tokenA = jwt("A");
    auth.setToken(tokenA);
    const slow = deferred();
    queue.push(slow);

    const pending = api.fetchTopicPackage(TOPIC);
    const outcome = pending.then(() => "resolved", () => "rejected");
    auth.clearToken();                       // user logs out mid-request
    slow.resolve(pkg("A"));                  // the old response arrives afterwards

    expect(await outcome).toBe("rejected");

    // Signing in again must trigger a fresh request, not reuse anything from A.
    const tokenB = jwt("B");
    auth.setToken(tokenB);
    const result = await api.fetchTopicPackage(TOPIC);
    expect(result.solved_examples[0]).toEqual({owner: tokenB});
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("account switch while a request is in flight: account B never receives account A's content", async () => {
    const {auth, api} = await load();
    const tokenA = jwt("A");
    const tokenB = jwt("B");
    auth.setToken(tokenA);
    const slow = deferred();
    queue.push(slow);

    const pendingA = api.fetchTopicPackage(TOPIC);
    const outcomeA = pendingA.then(() => "resolved", () => "rejected");
    auth.setToken(tokenB);                   // switch straight to B, no explicit logout
    const forB = await api.fetchTopicPackage(TOPIC);
    slow.resolve(pkg("A"));

    expect(await outcomeA).toBe("rejected");
    expect(forB.solved_examples[0]).toEqual({owner: tokenB});
    // B's later visit is served from B's own cache only.
    const again = await api.fetchTopicPackage(TOPIC);
    expect(again.solved_examples[0]).toEqual({owner: tokenB});
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("a late 401 for the OLD token must not sign out the NEW account", async () => {
    const {auth, api, session} = await load();
    const expired = expiredEvents(session);
    const tokenA = jwt("A");
    const tokenB = jwt("B");
    auth.setToken(tokenA);
    const slow = deferred();
    queue.push(slow);

    const pendingA = api.fetchTopicPackage(TOPIC).catch(() => "rejected");
    auth.setToken(tokenB);
    slow.resolve(new Response("{}", {status: 401}));
    await pendingA;

    expect(auth.getToken()).toBe(tokenB);
    expect(expired).not.toHaveBeenCalled();
  });

  it("an unrelated successful write does not abort or discard a read in flight (regression guard)", async () => {
    const {auth, api} = await load();
    auth.setToken(jwt("A"));
    const slow = deferred();
    queue.push(slow);

    const pending = api.fetchTopicPackage(TOPIC);
    api.invalidatePrivateDataCache();        // what any successful POST does
    slow.resolve(pkg("A"));

    await expect(pending).resolves.toBeTruthy();
    await api.fetchTopicPackage(TOPIC);      // not cached after the invalidation
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("cross-tab and time-based session end without any API request", () => {
  function crossTab(key: string | null, oldValue: string | null, newValue: string | null) {
    window.dispatchEvent(new StorageEvent("storage", {key, oldValue, newValue}));
  }

  it("logout in another tab drops this tab's private cache and sends the user to sign in", async () => {
    const {auth, api, session} = await load();
    const expired = expiredEvents(session);
    const tokenA = jwt("A");
    auth.setToken(tokenA);
    sessionStorage.setItem("ssc_topic_package_v3_7", "{\"legacy\":true}");
    await api.fetchTopicPackage(TOPIC);      // cached in RAM

    localStorage.removeItem("ssc_prep_token");
    crossTab("ssc_prep_token", tokenA, null); // the other tab signed out

    expect(expired).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem("ssc_topic_package_v3_7")).toBeNull();
    // Even if the very same token reappears (storage restored), nothing cached survives.
    localStorage.setItem("ssc_prep_token", tokenA);
    await api.fetchTopicPackage(TOPIC);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("a different account signing in from another tab drops this tab's cache", async () => {
    const {auth, api} = await load();
    const tokenA = jwt("A");
    const tokenB = jwt("B");
    auth.setToken(tokenA);
    await api.fetchTopicPackage(TOPIC);

    localStorage.setItem("ssc_prep_token", tokenB);
    crossTab("ssc_prep_token", tokenA, tokenB);
    localStorage.setItem("ssc_prep_token", tokenA);   // contrived: restore A without an event
    await api.fetchTopicPackage(TOPIC);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("storage events for unrelated keys are ignored", async () => {
    const {auth, api, session} = await load();
    const expired = expiredEvents(session);
    auth.setToken(jwt("A"));
    await api.fetchTopicPackage(TOPIC);
    crossTab("some_other_key", null, "x");
    await api.fetchTopicPackage(TOPIC);
    expect(expired).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("token expiry ends the session when the timer fires, with no API request", async () => {
    vi.useFakeTimers({now: new Date("2026-12-05T10:00:00Z")});
    const {auth, api, session} = await load();
    const expired = expiredEvents(session);
    auth.setToken(jwt("A", 60));             // expires in 60 s
    await api.fetchTopicPackage(TOPIC);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    vi.advanceTimersByTime(61_000);

    expect(expired).toHaveBeenCalledTimes(1);
    expect(auth.getToken()).toBeNull();
    await expect(api.fetchTopicPackage(TOPIC)).rejects.toThrow(/sign in|expired/i);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("an expired token is never served from cache even if the timer was throttled (sleeping laptop)", async () => {
    vi.useFakeTimers({now: new Date("2026-12-05T10:00:00Z")});
    const {auth, api} = await load();
    auth.setToken(jwt("A", 60));
    await api.fetchTopicPackage(TOPIC);

    vi.setSystemTime(new Date("2026-12-05T11:00:00Z"));   // clock jumps; no timer ran
    await expect(api.fetchTopicPackage(TOPIC)).rejects.toThrow(/expired|sign in/i);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(auth.getToken()).toBeNull();
  });

  it("a token without a readable expiry is left alone (the server stays the authority)", async () => {
    vi.useFakeTimers({now: new Date("2026-12-05T10:00:00Z")});
    const {auth, api, session} = await load();
    const expired = expiredEvents(session);
    auth.setToken("opaque-token-without-claims");
    await api.fetchTopicPackage(TOPIC);
    vi.advanceTimersByTime(24 * 3600 * 1000);
    expect(expired).not.toHaveBeenCalled();
    expect(auth.getToken()).toBe("opaque-token-without-claims");
  });
});
