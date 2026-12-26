// Apple's push service (APNs), with a token signed by the owner's key.
//
// Settings: APNS_KEY_ID, APNS_TEAM_ID, APNS_PRIVATE_KEY (the .p8 text) and APNS_BUNDLE_ID (the app's identifier, case-sensitive).
// A build from Xcode has a sandbox token, one from TestFlight a production token, and the token doesn't say which. So both
// hosts are tried, and the one that worked is tried first next time.

const HOSTS = ["https://api.push.apple.com", "https://api.sandbox.push.apple.com"];
const GONE = ["BadDeviceToken", "Unregistered", "ExpiredToken"];
const OUR_KEY = ["InvalidProviderToken", "ExpiredProviderToken", "MissingProviderToken"];

export type Sent = { status: "ok" | "dead" | "fail"; detail?: string };
export type Kind = { type: "alert" | "liveactivity"; topic: string; priority: "5" | "10" };

let lastHost: string | null = null;
let cached: { jwt: string; at: number } | null = null;

const setting = (name: string) => Deno.env.get(name) ?? "";
export const bundleId = () => setting("APNS_BUNDLE_ID");
export const isSetUp = () => ["APNS_KEY_ID", "APNS_TEAM_ID", "APNS_PRIVATE_KEY", "APNS_BUNDLE_ID"].every((n) => setting(n) !== "");

function base64url(data: Uint8Array | string): string {
  const bytes = typeof data === "string" ? new TextEncoder().encode(data) : data;
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function providerToken(): Promise<string> {
  if (cached && Date.now() - cached.at < 50 * 60_000) return cached.jwt;      // Apple accepts one for an hour
  const pem = setting("APNS_PRIVATE_KEY").replace(/-----[A-Z ]+-----|\\n|\s/g, "");
  const der = Uint8Array.from(atob(pem), (c) => c.charCodeAt(0));
  const key = await crypto.subtle.importKey("pkcs8", der, { name: "ECDSA", namedCurve: "P-256" }, false, ["sign"]);
  const input = base64url(JSON.stringify({ alg: "ES256", kid: setting("APNS_KEY_ID") })) + "." +
    base64url(JSON.stringify({ iss: setting("APNS_TEAM_ID"), iat: Math.floor(Date.now() / 1000) }));
  const sig = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, key, new TextEncoder().encode(input));
  cached = { jwt: `${input}.${base64url(new Uint8Array(sig))}`, at: Date.now() };
  return cached.jwt;
}

async function post(host: string, token: string, payload: unknown, kind: Kind): Promise<{ code: number; reason: string }> {
  try {
    const res = await fetch(`${host}/3/device/${token}`, {
      method: "POST",
      headers: {
        authorization: `bearer ${await providerToken()}`,
        "apns-topic": kind.topic,
        "apns-push-type": kind.type,
        "apns-priority": kind.priority,
        "content-type": "application/json",
      },
      body: JSON.stringify(payload),
    });
    const text = await res.text();
    if (res.ok) return { code: 200, reason: "" };
    try {
      return { code: res.status, reason: JSON.parse(text).reason ?? text };
    } catch {
      return { code: res.status, reason: text };
    }
  } catch (e) {
    return { code: 0, reason: String(e) };
  }
}

/** A token is dead only when both hosts say so. */
export async function send(token: string, payload: unknown, kind: Kind): Promise<Sent> {
  const tried: string[] = [];
  let dead = true;
  for (const host of lastHost ? [lastHost, ...HOSTS.filter((h) => h !== lastHost)] : HOSTS) {
    const { code, reason } = await post(host, token, payload, kind);
    if (code === 200) {
      lastHost = host;
      return { status: "ok" };
    }
    tried.push(`${host.includes("sandbox") ? "sandbox" : "production"} ${code} ${reason}`);
    if (code !== 410 && !GONE.includes(reason)) dead = false;
    if (OUR_KEY.includes(reason)) break;                                    // the other host would say the same
  }
  return { status: dead ? "dead" : "fail", detail: tried.join(" | ") };
}
