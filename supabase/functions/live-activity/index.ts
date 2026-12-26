// live-activity: keeps the followed positions on the Lock Screen up to date.
//
// The server (ibkr_bridge/liveact.py) posts { secret, states: {SYMBOL: state}, ended: [SYMBOL] } about once a minute while
// the market is open. The publishable key only says which project; the bridge secret says who. The database checks it and
// returns that owner's tokens. Priority is 10 within 1% of the stop, else 5, so iOS doesn't run out of its update budget.
import { withSupabase } from "npm:@supabase/server@1.5.3";
import { bundleId, isSetUp, send } from "../_shared/apns.ts";

type Token = { token: string; symbol: string };

// deno-lint-ignore no-explicit-any -- the tables are described in supabase/migrations, not in generated types
type Database = any;

export default {
  fetch: withSupabase<Database>({ auth: "publishable" }, async (req, ctx) => {
    const { secret, states = {}, ended = [] } = await req.json().catch(() => ({}));
    const { data, error } = await ctx.supabase.rpc("bridge_live_activity_tokens", { p_secret: String(secret ?? "") });
    if (error) return Response.json({ error: "bad secret" }, { status: 401 });
    if (!isSetUp()) return Response.json({ sent: 0, reason: "APNs is not set up" }, { status: 503 });

    const now = Math.floor(Date.now() / 1000);
    const results: Record<string, string> = {};
    await Promise.all(((data ?? []) as Token[]).map(async ({ token, symbol }) => {
      const state = states[symbol.toUpperCase()];
      const end = ended.includes(symbol.toUpperCase());
      if (!state && !end) return;
      const aps = {
        timestamp: now,
        event: end ? "end" : "update",
        "content-state": state,
        ...(end ? { "dismissal-date": now + 3600 } : { "stale-date": now + 15 * 60 }),
      };
      const near = typeof state?.stopDist === "number" && state.stopDist < 0.01;
      const r = await send(token, { aps }, {
        type: "liveactivity", topic: `${bundleId()}.push-type.liveactivity`, priority: near || end ? "10" : "5",
      });
      results[`${symbol}:${token.slice(0, 6)}`] = r.status;
      if (r.status === "fail") console.error(`live-activity ${symbol}: ${r.detail}`);
      if (r.status === "dead" || end) await ctx.supabase.rpc("bridge_live_activity_drop", { p_secret: secret, p_token: token });
    }));
    return Response.json({ sent: Object.values(results).filter((s) => s === "ok").length, results });
  }),
};
