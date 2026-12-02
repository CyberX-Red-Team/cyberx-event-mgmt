/** Served when the portal container is unreachable or MAINTENANCE_MODE is on. */

const HTML = `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CyberX Events — back shortly</title>
<style>
:root{--bg:#0b0f14;--fg:#e6edf3;--muted:#9aa7b4;--accent:#e5484d}
@media (prefers-color-scheme: light){:root{--bg:#f6f8fa;--fg:#1f2328;--muted:#59636e}}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);
font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:16px;box-sizing:border-box}
main{max-width:32rem;text-align:center}h1{font-size:1.5rem;margin:0 0 .5rem}
p{color:var(--muted);margin:.25rem 0}span{color:var(--accent)}
</style></head><body><main>
<h1>The event portal is <span>temporarily unavailable</span></h1>
<p>We're restarting or updating the service. Please try again in a minute or two.</p>
<p>If this persists, contact the CyberX staff on Discord.</p>
</main></body></html>`;

export function maintenanceResponse(request: Request): Response {
  const headers = { "Retry-After": "60", "Cache-Control": "no-store" };
  const wantsHtml = (request.headers.get("Accept") ?? "").includes("text/html");
  const isApi = new URL(request.url).pathname.startsWith("/api/");
  if (wantsHtml && !isApi) {
    return new Response(HTML, { status: 503, headers: { ...headers, "Content-Type": "text/html; charset=utf-8" } });
  }
  return new Response(JSON.stringify({ detail: "Service temporarily unavailable" }), {
    status: 503,
    headers: { ...headers, "Content-Type": "application/json" },
  });
}
