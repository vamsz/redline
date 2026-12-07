import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FormEvent, useState } from "react";

import { api } from "./auth";
import { ago, fmtBytes, label, toast } from "./lib";
import { Sources } from "./Sources";

type Connector = { id: string; name: string; kind: string; available: boolean; description: string };
type Catalog = { internet: boolean; events: string[]; sources: Connector[] };
type Px4 = { log_id: string; date: string; vehicle: string; airframe: string; hardware: string; software: string; duration: string; modes: string; url: string };
type Imp = { id: string; source: string; ref: string; name: string; status: string; error: string; bytes: number; run_id: string | null; created_at: string };
type Key = { id: string; name: string; prefix: string; role: string; created_at: string; expires_at: string | null; last_used_at: string | null; revoked: boolean; token?: string };
type Hook = { id: string; name: string; url: string; events: string[]; format: string; active: boolean; created_at: string; secret?: string };
type Delivery = { id: string; event: string; status: string; attempts: number; response_code: number | null; error: string; created_at: string };

const KIND = { pull: "Data source", push: "Push API", out: "Outbound" } as Record<string, string>;

export function Connections({ programId, canWrite, canAdmin }: { programId: string; canWrite: boolean; canAdmin: boolean }) {
  const catalog = useQuery({ queryKey: ["connectors"], queryFn: () => api<Catalog>("/connectors") });
  return (
    <>
      <Sources programId={programId} canAdmin={canAdmin} />
      <div className="connectors">
        {catalog.data?.sources.map((c) => (
          <div key={c.id} className={`glass connector ${c.available ? "" : "off"}`}>
            <span className="kind">{KIND[c.kind]}{c.available ? "" : " · disabled (air-gapped)"}</span>
            <span className="name">{c.name}</span>
            <span className="muted small">{c.description}</span>
          </div>
        ))}
      </div>
      {canWrite && <Imports programId={programId} internet={!!catalog.data?.internet} />}
      {canAdmin ? (
        <div className="two-col">
          <ApiKeys programId={programId} />
          <Webhooks programId={programId} events={catalog.data?.events ?? []} />
        </div>
      ) : <p className="muted small">API keys and webhooks are managed by the program lead.</p>}
    </>
  );
}

function Imports({ programId, internet }: { programId: string; internet: boolean }) {
  const qc = useQueryClient();
  const [q, setQ] = useState("");
  const [query, setQuery] = useState<string | null>(null);
  const results = useQuery({ queryKey: ["px4", query], enabled: internet && query !== null, queryFn: () => api<Px4[]>(`/connectors/px4/search?q=${encodeURIComponent(query ?? "")}&limit=25`) });
  const imports = useQuery({
    queryKey: ["imports", programId], queryFn: () => api<Imp[]>(`/programs/${programId}/imports`),
    refetchInterval: (s) => (s.state.data?.some((i) => i.status === "queued" || i.status === "downloading") ? 1500 : 10000),
  });
  const start = useMutation({
    mutationFn: (b: { source: string; ref: string; name?: string }) => api<Imp>(`/programs/${programId}/imports`, { method: "POST", body: JSON.stringify(b) }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["imports", programId] }); toast("Import started: the run appears under Runs when ready"); },
    onError: (e) => toast(e.message, "err"),
  });
  const imported = new Set(imports.data?.map((i) => i.ref));

  return (
    <section className="glass card">
      <div className="section-head"><h3>Import real flight data</h3><span className="muted small">Raw file kept immutable, with provenance (source, URL, time)</span></div>
      {internet ? (
        <form className="row" onSubmit={(e) => { e.preventDefault(); setQuery(q.trim()); }}>
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search PX4 Flight Review: e.g. hexarotor, V6X, mission, VTOL (empty = latest)" />
          <button className="btn primary">Search</button>
        </form>
      ) : <p className="muted small">Internet connectors are disabled on this installation.</p>}
      {results.isFetching && <p className="muted small">Searching review.px4.io…</p>}
      {results.data && (
        <div className="table-wrap">
          <table>
            <thead><tr><th>Date</th><th>Vehicle</th><th>Hardware</th><th>Firmware</th><th>Duration</th><th>Modes</th><th /></tr></thead>
            <tbody>
              {results.data.map((r) => (
                <tr key={r.log_id}>
                  <td className="mono small">{r.date}</td>
                  <td>{r.vehicle}<div className="muted small">{r.airframe}</div></td>
                  <td className="mono small">{r.hardware}</td>
                  <td className="mono small">{r.software}</td>
                  <td className="mono small">{r.duration}</td>
                  <td className="small muted">{r.modes}</td>
                  <td className="right" style={{ whiteSpace: "nowrap" }}>
                    <a className="btn ghost small" href={r.url} target="_blank" rel="noreferrer">View</a>{" "}
                    <button className="btn primary small" disabled={imported.has(r.log_id) || start.isPending}
                      onClick={() => start.mutate({ source: "px4_review", ref: r.log_id, name: `${r.vehicle} ${r.airframe} ${r.date} (${r.duration})` })}>
                      {imported.has(r.log_id) ? "Imported" : "Import"}
                    </button>
                  </td>
                </tr>
              ))}
              {results.data.length === 0 && <tr><td colSpan={7} className="muted">No public logs match.</td></tr>}
            </tbody>
          </table>
        </div>
      )}
      <form className="row" style={{ marginTop: 14 }} onSubmit={(e: FormEvent<HTMLFormElement>) => {
        e.preventDefault(); const url = String(new FormData(e.currentTarget).get("url")); start.mutate({ source: "url", ref: url }); e.currentTarget.reset();
      }}>
        <input name="url" type="url" placeholder="Or import from a URL: S3 presigned link, file server, CI artifact (https://…/flight.ulg)" required />
        <button className="btn ghost">Import URL</button>
      </form>
      {imports.data && imports.data.length > 0 && (
        <div className="table-wrap" style={{ marginTop: 12 }}>
          <table>
            <thead><tr><th>Import</th><th>Source</th><th>Status</th><th>Size</th><th className="right">When</th></tr></thead>
            <tbody>
              {imports.data.map((i) => (
                <tr key={i.id} className={i.run_id ? "clickable" : ""} onClick={() => { if (i.run_id) window.location.hash = `/runs/${i.run_id}`; }}>
                  <td>{i.name || i.ref}<div className="muted mono small clamp">{i.ref}</div></td>
                  <td className="mono small">{i.source === "px4_review" ? "PX4 Flight Review" : "URL"}</td>
                  <td title={i.error}><span className={`pill ${i.status === "done" ? "status-ready" : i.status === "failed" ? "status-failed" : "status-parsing"}`}>{i.status}</span>
                    {i.error && <div className="error small clamp">{i.error}</div>}</td>
                  <td className="mono small">{i.bytes ? fmtBytes(i.bytes) : "—"}</td>
                  <td className="mono small muted right">{ago(i.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function ApiKeys({ programId }: { programId: string }) {
  const qc = useQueryClient();
  const keys = useQuery({ queryKey: ["keys", programId], queryFn: () => api<Key[]>(`/programs/${programId}/api-keys`) });
  const [fresh, setFresh] = useState<Key | null>(null);
  const create = useMutation({
    mutationFn: (b: object) => api<Key>(`/programs/${programId}/api-keys`, { method: "POST", body: JSON.stringify(b) }),
    onSuccess: (k) => { setFresh(k); qc.invalidateQueries({ queryKey: ["keys", programId] }); },
    onError: (e) => toast(e.message, "err"),
  });
  const revoke = useMutation({
    mutationFn: (id: string) => api(`/api-keys/${id}`, { method: "DELETE" }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["keys", programId] }); toast("Key revoked"); },
  });
  const origin = window.location.origin;
  return (
    <section className="glass card">
      <h3>API keys</h3>
      <p className="muted small">For test rigs, CI, scripts, LabVIEW/MATLAB bridges. A key acts as a member of this program only.</p>
      <form className="row" onSubmit={(e) => {
        e.preventDefault(); const f = new FormData(e.currentTarget);
        create.mutate({ name: f.get("name"), role: f.get("role"), expires_days: f.get("exp") ? Number(f.get("exp")) : null }); e.currentTarget.reset();
      }}>
        <input name="name" placeholder="Name, e.g. thrust-stand-B" required maxLength={100} />
        <select name="role" defaultValue="test_engineer"><option value="test_engineer">can upload</option><option value="analyst">read only</option></select>
        <select name="exp" defaultValue="90"><option value="30">30 days</option><option value="90">90 days</option><option value="365">1 year</option><option value="">never</option></select>
        <button className="btn primary">Create key</button>
      </form>
      {fresh?.token && (
        <div className="notice" style={{ margin: "12px 0" }}>
          <span className="small">Copy now. This is the only time the key is shown.</span>
          <div className="row"><code className="secret">{fresh.token}</code><button className="btn ghost small" onClick={() => navigator.clipboard.writeText(fresh.token!)}>Copy</button></div>
          <pre className="code">{`# upload from any machine / test rig
curl -H "Authorization: Bearer ${fresh.token}" \\
     -F file=@flight.ulg ${origin}/api/programs/${programId}/runs

# Python SDK
import redline
rl = redline.Client("${origin}/api", "${fresh.token}")
run = rl.upload("${programId}", "flight.ulg")
print(rl.checks(run["id"]))`}</pre>
        </div>
      )}
      <div className="table-wrap">
        <table>
          <tbody>
            {keys.data?.map((k) => (
              <tr key={k.id}>
                <td>{k.name}<div className="mono small muted">rlk_{k.prefix}_••••</div></td>
                <td><span className="pill">{k.role === "analyst" ? "read only" : "upload"}</span></td>
                <td className="small muted">{k.revoked ? "revoked" : k.last_used_at ? `used ${ago(k.last_used_at)}` : "never used"}{k.expires_at && !k.revoked ? ` · expires ${new Date(k.expires_at).toLocaleDateString()}` : ""}</td>
                <td className="right">{!k.revoked && <button className="btn danger small" onClick={() => revoke.mutate(k.id)}>Revoke</button>}</td>
              </tr>
            ))}
            {keys.data?.length === 0 && <tr><td className="muted small">No keys yet.</td></tr>}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Webhooks({ programId, events }: { programId: string; events: string[] }) {
  const qc = useQueryClient();
  const hooks = useQuery({ queryKey: ["hooks", programId], queryFn: () => api<Hook[]>(`/programs/${programId}/webhooks`) });
  const [fresh, setFresh] = useState<Hook | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const create = useMutation({
    mutationFn: (b: object) => api<Hook>(`/programs/${programId}/webhooks`, { method: "POST", body: JSON.stringify(b) }),
    onSuccess: (h) => { setFresh(h); qc.invalidateQueries({ queryKey: ["hooks", programId] }); },
    onError: (e) => toast(e.message, "err"),
  });
  const test = useMutation({ mutationFn: (id: string) => api(`/webhooks/${id}/test`, { method: "POST" }), onSuccess: (_d, id) => { setOpen(id); toast("Test event sent"); } });
  const del = useMutation({ mutationFn: (id: string) => api(`/webhooks/${id}`, { method: "DELETE" }), onSuccess: () => qc.invalidateQueries({ queryKey: ["hooks", programId] }) });
  return (
    <section className="glass card">
      <h3>Webhooks</h3>
      <p className="muted small">Signed events (X-Redline-Signature: HMAC-SHA256) to Slack, Jira automation, n8n or your own service. Retried with backoff.</p>
      <form onSubmit={(e) => {
        e.preventDefault(); const f = new FormData(e.currentTarget);
        create.mutate({ name: f.get("name"), url: f.get("url"), format: f.get("format"), events: f.getAll("events") }); e.currentTarget.reset();
      }}>
        <div className="row">
          <input name="name" placeholder="Name, e.g. #flight-test Slack" required maxLength={100} />
          <select name="format" defaultValue="json"><option value="json">JSON</option><option value="slack">Slack</option></select>
        </div>
        <input name="url" type="url" placeholder="https://hooks.slack.com/services/… or https://jira.local/rest/…" required style={{ width: "100%", margin: "8px 0" }} />
        <div className="ev-pick">{events.map((ev) => <label key={ev}><input type="checkbox" name="events" value={ev} defaultChecked={ev === "checks.failed"} />{ev}</label>)}</div>
        <button className="btn primary" style={{ marginTop: 10 }}>Add webhook</button>
      </form>
      {fresh?.secret && (
        <div className="notice" style={{ margin: "12px 0" }}>
          <span className="small">Signing secret, shown once. Verify: <span className="mono">hmac_sha256(secret, body) == X-Redline-Signature</span></span>
          <code className="secret">{fresh.secret}</code>
        </div>
      )}
      <div className="table-wrap">
        <table>
          <tbody>
            {hooks.data?.map((h) => (
              <tr key={h.id}>
                <td>{h.name} <span className="pill">{h.format}</span><div className="mono small muted clamp">{h.url}</div>
                  <div>{h.events.map((e) => <span key={e} className="tag">{e}</span>)}</div>
                  {open === h.id && <Deliveries id={h.id} />}</td>
                <td className="right" style={{ whiteSpace: "nowrap" }}>
                  <button className="btn ghost small" onClick={() => test.mutate(h.id)}>Test</button>{" "}
                  <button className="btn ghost small" onClick={() => setOpen(open === h.id ? null : h.id)}>Log</button>{" "}
                  <button className="btn danger small" onClick={() => del.mutate(h.id)}>Delete</button>
                </td>
              </tr>
            ))}
            {hooks.data?.length === 0 && <tr><td className="muted small">No webhooks yet.</td></tr>}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Deliveries({ id }: { id: string }) {
  const d = useQuery({ queryKey: ["deliveries", id], queryFn: () => api<Delivery[]>(`/webhooks/${id}/deliveries`), refetchInterval: 3000 });
  return (
    <div style={{ marginTop: 8 }}>
      {d.data?.slice(0, 8).map((x) => (
        <div key={x.id} className="mono small" style={{ display: "flex", gap: 10 }}>
          <span className={x.status === "failed" ? "error" : x.status === "ok" ? "" : "muted"}>{x.status === "ok" ? "✓" : x.status === "failed" ? "✗" : "…"}</span>
          <span>{x.event}</span><span className="muted">{x.response_code ?? ""} {x.error} · try {x.attempts} · {ago(x.created_at)}</span>
        </div>
      ))}
      {d.data?.length === 0 && <span className="muted small">No deliveries yet.</span>}
    </div>
  );
}

export const roleLabel = label;
