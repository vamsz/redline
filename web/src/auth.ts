import { UserManager, WebStorageStateStore } from "oidc-client-ts";

export const oidc = new UserManager({
  authority: import.meta.env.VITE_OIDC_AUTHORITY ?? `${window.location.origin}/realms/redline`, // Keycloak, same origin via nginx
  client_id: "redline-web",
  redirect_uri: window.location.origin + "/",
  post_logout_redirect_uri: window.location.origin + "/",
  response_type: "code",
  scope: "openid profile email",
  userStore: new WebStorageStateStore({ store: window.sessionStorage }),
  automaticSilentRenew: true,
});

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const user = await oidc.getUser();
  const res = await fetch("/api" + path, {
    ...init,
    headers: { ...(init.body instanceof FormData ? {} : { "content-type": "application/json" }), // multipart sets its own
      authorization: `Bearer ${user?.access_token}`, accept: `application/json, ${SERIES}`, ...init.headers },
  });
  if (res.status === 401) {
    await oidc.signinRedirect();
  }
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail ?? res.statusText);
  if (res.status === 204) return undefined as T;
  return res.headers.get("content-type")?.startsWith(SERIES) ? (decodeSeries(await res.arrayBuffer()) as T) : res.json();
}

// Plot data in binary (api/app/access.py series_response): ~6 ms less server CPU per plot than JSON floats.
const SERIES = "application/x-redline-series";
export function decodeSeries(buf: ArrayBuffer) {
  const n = new DataView(buf).getUint32(0, true);
  const head = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, 4, n)));
  const channels: Record<string, { t: number[]; min: number[]; max: number[] }> = {};
  let off = 4 + n;
  const take = (k: number) => { const a = Array.from(new Float64Array(buf, off, k)); off += k * 8; return a; };
  for (const [id, k] of head.channels as [string, number][]) channels[id] = { t: take(k), min: take(k), max: take(k) };
  return { t0: head.t0 as number, t1: head.t1 as number, channels };
}
