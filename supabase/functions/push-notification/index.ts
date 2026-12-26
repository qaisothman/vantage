// push-notification: rings the owner's phones for one row of trade_notifications.
//
// Only the database may call it (trigger `push`, with the project's secret key). It gets the row's id and reads the row
// itself, so a caller can't choose the text or the receiver.
//  - `action` {category, id, symbol, ...} gives the push its buttons: ORDER = Approve / Skip, HOLDING = Sell / Open
//    (Vantage/Services/PushActions.swift).
//  - `pver` is the version of the exact order in the push; Approve sends it back.
//  - The text is cut at 600 characters. The app's inbox has all of it.
import { withSupabase } from "npm:@supabase/server@1.5.3";
import { bundleId, isSetUp, send } from "../_shared/apns.ts";

const CATEGORIES = ["ORDER", "ORDERS", "HOLDING"];

// deno-lint-ignore no-explicit-any -- the tables are described in supabase/migrations, not in generated types
type Database = any;

export default {
  fetch: withSupabase<Database>({ auth: "secret" }, async (req, ctx) => {
    const { id } = await req.json().catch(() => ({}));
    if (typeof id !== "string") return Response.json({ error: "no id" }, { status: 400 });
    if (!isSetUp()) return Response.json({ sent: 0, reason: "APNs is not set up" }, { status: 503 });
    const db = ctx.supabaseAdmin;

    const { data: n, error } = await db.from("trade_notifications").select().eq("id", id).maybeSingle();
    if (error) return Response.json({ error: error.message }, { status: 500 });
    if (!n || n.silent) return Response.json({ sent: 0, reason: "nothing to send" });

    const { data: phones, error: failed } = await db.from("device_tokens").select("token").eq("user_id", n.user_id).eq("platform", "ios");
    if (failed) return Response.json({ error: failed.message }, { status: 500 });

    const act = n.action && typeof n.action === "object" ? n.action : {};
    const text = (v: unknown) => v == null ? undefined : String(v);
    const payload = {
      aps: {
        alert: { title: n.title, body: n.body.length > 600 ? n.body.slice(0, 597) + "…" : n.body, subtitle: n.subtitle ?? undefined },
        sound: "default",
        "thread-id": `${n.kind ?? "vantage"}-${n.ticker}`,
        "interruption-level": n.priority === "critical" ? "time-sensitive" : "active",
        category: CATEGORIES.includes(act.category) ? act.category : undefined,
      },
      nid: n.id, ntype: n.notification_type, kind: n.kind ?? undefined, ticker: n.ticker,
      pid: text(act.id), pver: text(act.version), psym: text(act.symbol), pqty: text(act.qty), pcon: text(act.contract),
      pclose: act.close ? "1" : undefined,
    };

    const tokens = (phones ?? []).map((p: { token: string }) => p.token);
    const results = await Promise.all(tokens.map((t: string) => send(t, payload, { type: "alert", topic: bundleId(), priority: "10" })));
    const dead = tokens.filter((_: string, i: number) => results[i].status === "dead");
    if (dead.length) await db.from("device_tokens").delete().in("token", dead);
    const errors = results.filter((r) => r.status === "fail").map((r) => r.detail);
    if (errors.length) console.error(`push ${n.id}:`, errors.join(" || "));
    return Response.json({ sent: results.filter((r) => r.status === "ok").length, removed: dead.length, errors });
  }),
};
