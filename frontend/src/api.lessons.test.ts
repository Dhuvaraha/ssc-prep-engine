// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import appSource from "./App.tsx?raw";

const PACKAGE = {topic: {id: 7, name: "Synthetic topic"}, lessons: [], archetypes: [], solved_examples: []};

type FetchMock = ReturnType<typeof vi.fn>;
let fetchMock: FetchMock;

function ok(body: unknown = PACKAGE): Response {
  return new Response(JSON.stringify(body), {status: 200, headers: {"Content-Type": "application/json"}});
}

async function load() {
  vi.resetModules();
  const auth = await import("./auth");
  const api = await import("./api");
  return {auth, api};
}

function authHeader(call: number): string | null {
  const init = fetchMock.mock.calls[call][1] as RequestInit | undefined;
  return new Headers(init?.headers).get("Authorization");
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  fetchMock = vi.fn().mockImplementation(async () => ok());
  window.fetch = fetchMock as unknown as typeof window.fetch;
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("lesson package access", () => {
  it("sends the bearer token and never writes the package to browser storage", async () => {
    const {auth, api} = await load();
    auth.setToken("token-a");
    const result = await api.fetchTopicPackage(7);

    expect(result.topic.name).toBe("Synthetic topic");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(authHeader(0)).toBe("Bearer token-a");
    const stored = [...Object.keys(sessionStorage), ...Object.keys(localStorage)];
    expect(stored.filter((key) => key !== "ssc_prep_token")).toEqual([]);
  });

  it("does not call the network without a token", async () => {
    const {api} = await load();
    await expect(api.fetchTopicPackage(7)).rejects.toThrow(/sign in/i);
    api.prefetchTopicPackage(7);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("reuses the in-memory copy for the same signed-in owner", async () => {
    const {auth, api} = await load();
    auth.setToken("token-a");
    await api.fetchTopicPackage(7);
    await api.fetchTopicPackage(7);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("drops cached content on logout so it cannot be served afterwards", async () => {
    const {auth, api} = await load();
    auth.setToken("token-a");
    await api.fetchTopicPackage(7);
    auth.clearToken();
    await expect(api.fetchTopicPackage(7)).rejects.toThrow(/sign in/i);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("does not serve one account's cached content to the next account", async () => {
    const {auth, api} = await load();
    auth.setToken("token-a");
    await api.fetchTopicPackage(7);
    auth.clearToken();
    auth.setToken("token-b");
    await api.fetchTopicPackage(7);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(authHeader(1)).toBe("Bearer token-b");
  });

  it("treats a 401 as session expiry: clears the token, drops the cache and signals the app", async () => {
    const {auth, api} = await load();
    const session = await import("./session");
    session.resetSessionExpiryState();
    const expired = vi.fn();
    window.addEventListener(session.SESSION_EXPIRED_EVENT, expired);
    auth.setToken("token-expired");
    fetchMock.mockImplementationOnce(async () => new Response("{}", {status: 401}));

    await expect(api.fetchTopicPackage(7)).rejects.toThrow();
    window.removeEventListener(session.SESSION_EXPIRED_EVENT, expired);

    expect(auth.getToken()).toBeNull();
    expect(expired).toHaveBeenCalledTimes(1);
    await expect(api.fetchTopicPackage(7)).rejects.toThrow(/sign in/i);
  });

  it("purges answer-bearing packages left in storage by earlier releases, and only those", async () => {
    sessionStorage.setItem("ssc_topic_package_v3_28", "{\"legacy\":true}");
    localStorage.setItem("ssc_topic_package_v3_5", "{\"legacy\":true}");
    sessionStorage.setItem("ssc_content_tree_v2", "{\"public\":true}");
    const {auth} = await load();

    expect(sessionStorage.getItem("ssc_topic_package_v3_28")).toBeNull();
    expect(localStorage.getItem("ssc_topic_package_v3_5")).toBeNull();
    expect(sessionStorage.getItem("ssc_content_tree_v2")).not.toBeNull();

    sessionStorage.setItem("ssc_topic_package_v3_9", "{\"legacy\":true}");
    auth.clearToken();
    expect(sessionStorage.getItem("ssc_topic_package_v3_9")).toBeNull();
  });
});

describe("lesson list access", () => {
  it("sends the bearer token", async () => {
    const {auth, api} = await load();
    auth.setToken("token-a");
    fetchMock.mockImplementationOnce(async () => ok([]));
    await api.fetchTopicLessons(7);
    expect(authHeader(0)).toBe("Bearer token-a");
  });

  it("refuses to call the network without a token", async () => {
    const {api} = await load();
    await expect(api.fetchTopicLessons(7)).rejects.toThrow(/sign in/i);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("route guard contract", () => {
  const app = appSource;

  it("requires authentication for lesson topic pages", () => {
    expect(app).toMatch(/path="\/learn\/topic\/:topicId"\s+element=\{<RequireAuth><LessonPage \/><\/RequireAuth>\}/);
  });

  it("keeps the public Learn landing page public", () => {
    expect(app).toMatch(/path="\/learn"\s+element=\{<LearnPage \/>\}/);
  });
});
