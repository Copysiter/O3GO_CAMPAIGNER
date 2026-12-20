import { afterEach, describe, expect, it, vi } from "vitest";
import { GET } from "../src/app/health/[probe]/route";

const request = () => new Request("http://web/health/ready?target=http://untrusted", {
  headers: { authorization: "Bearer private", cookie: "private=value" },
});
const get = (probe: string) => GET(request(), { params: Promise.resolve({ probe }) });

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("health routes", () => {
  it("checks the web process without calling the API", async () => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    const response = await get("web");
    expect(await response.json()).toEqual({ service: "o3go-campaigner-web", status: "ok", checks: { web: "ok" } });
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(fetch).not.toHaveBeenCalled();
    expect((await get("unknown")).status).toBe(404);
    expect(fetch).not.toHaveBeenCalled();
  });

  it.each(["live", "ready"])("proxies %s only to the configured API without credentials", async (probe) => {
    vi.stubEnv("API_ORIGIN", "http://test-api:8000");
    const payload = { service: "o3go-campaigner", status: "ok", checks: {} };
    const fetch = vi.fn().mockResolvedValue(Response.json(payload));
    vi.stubGlobal("fetch", fetch);
    const response = await get(probe);
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual(payload);
    expect(response.headers.get("cache-control")).toBe("no-store");
    const [target, options] = fetch.mock.calls[0];
    expect(String(target)).toBe(`http://test-api:8000/health/${probe}`);
    expect(options.headers).toBeUndefined();
    expect(options.cache).toBe("no-store");
    expect(options.redirect).toBe("error");
    expect(options.signal).toBeInstanceOf(AbortSignal);
  });

  it("preserves readiness failure and recovery", async () => {
    const payload = { service: "o3go-campaigner", status: "error", checks: { postgres: "error", redis: "ok" } };
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json(payload, { status: 503 }))
      .mockResolvedValueOnce(Response.json({ ...payload, status: "ok", checks: { postgres: "ok", redis: "ok" } }));
    vi.stubGlobal("fetch", fetch);
    const response = await get("ready");
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual(payload);
    expect((await get("ready")).status).toBe(200);
  });

  it.each(["timeout", "network", "html", "wrong-service", "wrong-status"])("sanitizes %s failures", async (failure) => {
    const fetch = vi.fn();
    if (["timeout", "network"].includes(failure)) fetch.mockRejectedValue(new Error("secret private host"));
    else if (failure === "html") fetch.mockResolvedValue(new Response("private error", { status: 500 }));
    else fetch.mockResolvedValue(Response.json({ service: failure === "wrong-service" ? "other" : "o3go-campaigner", status: "error" }));
    vi.stubGlobal("fetch", fetch);
    const response = await get("ready");
    expect(response.status).toBe(502);
    expect(await response.json()).toEqual({ service: "o3go-campaigner", status: "error", checks: { api: "error" } });
  });
});
