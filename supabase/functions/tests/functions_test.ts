// The two functions with a stand-in for the database's API and for Apple. No network.
//   deno test --allow-env supabase/functions/tests
const SECRET = "sb_secret_test", PUBLIC = "sb_publishable_test";
const pair = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
const der = new Uint8Array(await crypto.subtle.exportKey("pkcs8", pair.privateKey));
for (const [k, v] of Object.entries({
  SUPABASE_URL: "https://project.test", SUPABASE_SECRET_KEYS: JSON.stringify({ default: SECRET }),
  SUPABASE_PUBLISHABLE_KEYS: JSON.stringify({ default: PUBLIC }), APNS_KEY_ID: "K", APNS_TEAM_ID: "T", APNS_BUNDLE_ID: "com.example.Vantage",
  APNS_PRIVATE_KEY: `-----BEGIN PRIVATE KEY-----\n${btoa(String.fromCharCode(...der))}\n-----END PRIVATE KEY-----`,
})) Deno.env.set(k, v);

// deno-lint-ignore no-explicit-any
type Any = any;
type Call = { url: URL; method: string; key: string | null; topic: string | null; priority: string | null; body: Any };
let calls: Call[] = [];
let answer: (c: Call) => [number, unknown] = () => [200, []];
globalThis.fetch = (async (input: Any, init?: Any) => {
  const r = new Request(input, init);
  const text = await r.text();
  const c = { url: new URL(r.url), method: r.method, key: r.headers.get("apikey"), topic: r.headers.get("apns-topic"),
    priority: r.headers.get("apns-priority"), body: text ? JSON.parse(text) : null };
  calls.push(c);
  const [status, body] = answer(c);
  return new Response(body === null ? null : JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}) as typeof fetch;

const push = (await import("../push-notification/index.ts")).default.fetch as (r: Request) => Promise<Response>;
const live = (await import("../live-activity/index.ts")).default.fetch as (r: Request) => Promise<Response>;
const call = (f: typeof push, key: string | null, body: unknown) => {
  calls = [];
  return f(new Request("https://project.test/f", { method: "POST", headers: key ? { apikey: key } : {}, body: JSON.stringify(body) }));
};
const same = (a: unknown, b: unknown) => {
  if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(`${JSON.stringify(a)} is not ${JSON.stringify(b)}`);
};
const apple = () => calls.filter((c) => c.url.host.endsWith("push.apple.com"));

const ROW = { id: "n1", user_id: "owner", ticker: "MSFT", notification_type: "bridge_proposal", kind: null, title: "Real: 1 order", body: "x".repeat(700),
  subtitle: null, priority: "high", silent: false, action: { category: "ORDER", id: "p1", version: "v1", symbol: "MSFT" } };

Deno.test("only the secret key can ring the phone", async () => {
  for (const key of [null, PUBLIC, "wrong"]) {
    same((await call(push, key, { id: "n1" })).status, 401);
    same(calls.length, 0);
  }
});

Deno.test("a push carries the exact order, goes to the owner's phones, and a dead phone is removed", async () => {
  answer = (c) => {
    if (c.url.pathname.endsWith("/trade_notifications")) return [200, [ROW]];
    if (c.url.pathname.endsWith("/device_tokens")) return c.method === "DELETE" ? [204, null] : [200, [{ token: "good" }, { token: "old" }]];
    return c.url.pathname.endsWith("good") ? [200, {}] : [400, { reason: "BadDeviceToken" }];
  };
  const r = await call(push, SECRET, { id: "n1", title: "a text the caller chose" });
  same(await r.json(), { sent: 1, removed: 1, errors: [] });
  const phones = calls.find((c) => c.url.pathname.endsWith("/device_tokens"))!;
  same([phones.url.searchParams.get("user_id"), phones.key], ["eq.owner", SECRET]);
  const sent = apple()[0];
  same([sent.topic, sent.body.aps.alert.title, sent.body.aps.alert.body.length, sent.body.aps.category], ["com.example.Vantage", ROW.title, 598, "ORDER"]);
  same([sent.body.nid, sent.body.pid, sent.body.pver], ["n1", "p1", "v1"]);
  same(calls.find((c) => c.method === "DELETE")!.url.searchParams.get("token"), "in.(old)");
});

Deno.test("a refused key is reported, and no phone is removed", async () => {
  answer = (c) => c.url.pathname.endsWith("/trade_notifications") ? [200, [ROW]]
    : c.url.pathname.endsWith("/device_tokens") ? [200, [{ token: "good" }]] : [403, { reason: "InvalidProviderToken" }];
  const out = await (await call(push, SECRET, { id: "n1" })).json();
  same([out.sent, out.removed, out.errors.length], [0, 0, 1]);
});

Deno.test("a silent message doesn't ring", async () => {
  answer = () => [200, [{ ...ROW, silent: true }]];
  same((await (await call(push, SECRET, { id: "n1" })).json()).sent, 0);
  same(apple().length, 0);
});

Deno.test("the Lock Screen needs the bridge secret", async () => {
  answer = () => [403, { message: "bridge: bad secret", code: "28000" }];
  same((await call(live, PUBLIC, { secret: "wrong", states: { MSFT: {} } })).status, 401);
  same(apple().length, 0);
  same((await call(live, null, { secret: "right" })).status, 401);
  same(calls.length, 0);
});

Deno.test("a followed position is updated, an ended one is closed and forgotten", async () => {
  answer = (c) => c.url.pathname.endsWith("bridge_live_activity_tokens")
    ? [200, [{ token: "aaaaaaa", symbol: "MSFT" }, { token: "bbbbbbb", symbol: "AMD" }, { token: "ccccccc", symbol: "NVDA" }]] : [200, {}];
  const r = await (await call(live, PUBLIC, { secret: "s", states: { MSFT: { stopDist: 0.005 }, AMD: { stopDist: 0.2 } }, ended: ["AMD"] })).json();
  same(r.sent, 2);
  const by = (t: string) => apple().find((c) => c.url.pathname.endsWith(t))!;
  same([by("aaaaaaa").priority, by("aaaaaaa").body.aps.event, by("bbbbbbb").body.aps.event], ["10", "update", "end"]);
  same(by("aaaaaaa").topic, "com.example.Vantage.push-type.liveactivity");
  same(calls.filter((c) => c.url.pathname.endsWith("_drop")).map((c) => c.body), [{ p_secret: "s", p_token: "bbbbbbb" }]);
});
