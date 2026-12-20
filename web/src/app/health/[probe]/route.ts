import { apiHealth, webHealth } from "../../../lib/health";

export const dynamic = "force-dynamic";

export async function GET(request: Request, context: { params: Promise<{ probe: string }> }) {
  const { probe } = await context.params;
  if (probe === "web") return webHealth();
  if (probe === "live" || probe === "ready") return apiHealth(request, probe);
  return new Response(null, { status: 404, headers: { "Cache-Control": "no-store" } });
}
