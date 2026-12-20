const headers = { "Cache-Control": "no-store" };

export function webHealth() {
  return Response.json({
    service: "o3go-campaigner-web", status: "ok", checks: { web: "ok" },
  }, { headers });
}

export async function apiHealth(request: Request, probe: "live" | "ready") {
  try {
    const target = new URL(`/health/${probe}`, process.env.API_ORIGIN || "http://127.0.0.1:5001");
    const upstream = await fetch(target, {
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.any([request.signal, AbortSignal.timeout(4000)]),
    });
    const payload = await upstream.json();
    if (![200, 503].includes(upstream.status)
      || payload.service !== "o3go-campaigner"
      || payload.status !== (upstream.status === 200 ? "ok" : "error")) {
      throw new Error("Unexpected health response");
    }
    return Response.json(payload, { status: upstream.status, headers });
  } catch {
    return Response.json({
      service: "o3go-campaigner", status: "error", checks: { api: "error" },
    }, { status: 502, headers });
  }
}
