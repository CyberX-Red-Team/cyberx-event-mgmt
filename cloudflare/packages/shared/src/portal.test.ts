import { afterEach, describe, expect, it, vi } from "vitest";
import { portalRequest } from "./portal";

describe("portalRequest target (review finding 1)", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("PORTAL_URL wins over the service binding (pre-cutover: Render)", async () => {
    const fetchMock = vi.fn(async () => new Response("render"));
    vi.stubGlobal("fetch", fetchMock);
    const binding = { fetch: vi.fn(async () => new Response("cloudflare")) } as unknown as Fetcher;
    const resp = await portalRequest(
      { PORTAL: binding, PORTAL_URL: "https://staging.events.example.org", INTERNAL_API_SECRET: "s" },
      "/api/internal/jobs/x",
      { method: "POST" },
    );
    expect(await resp.text()).toBe("render");
    expect(fetchMock).toHaveBeenCalledWith("https://staging.events.example.org/api/internal/jobs/x", expect.anything());
    expect((binding.fetch as unknown as ReturnType<typeof vi.fn>)).not.toHaveBeenCalled();
  });

  it("uses the binding once PORTAL_URL is removed (post-cutover)", async () => {
    const binding = { fetch: vi.fn(async (r: Request) => new Response(r.headers.get("X-Internal-Auth"))) } as unknown as Fetcher;
    const resp = await portalRequest({ PORTAL: binding, INTERNAL_API_SECRET: "s" }, "/api/internal/jobs/x");
    expect(await resp.text()).toBe("s");
  });

  it("refuses to call without a secret or a target", () => {
    expect(() => portalRequest({ PORTAL_URL: "https://x" }, "/p")).toThrow(/INTERNAL_API_SECRET/);
    expect(() => portalRequest({ INTERNAL_API_SECRET: "s" }, "/p")).toThrow(/Neither/);
  });
});
