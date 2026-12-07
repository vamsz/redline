import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { api } from "./auth";
import { ago, toast } from "./lib";
import confluence from "./logos/confluence.svg";
import gitlab from "./logos/gitlab.svg";
import jira from "./logos/jira.svg";
import mattermost from "./logos/mattermost.svg";
import sharepoint from "./logos/sharepoint.svg";
import slack from "./logos/slack.svg";
import teams from "./logos/teams.svg";

export const LOGO: Record<string, string> = { confluence, gitlab, jira, mattermost, sharepoint, slack, teams };

type Kind = { id: string; name: string; category: string; verified: boolean; cloud: boolean; token_help: string; available: boolean };
type Src = { id: string; kind: string; name: string; base_url: string; scope: string; status: string; error: string; items: number; last_sync_at: string | null };

const PLACEHOLDER: Record<string, [string, string]> = {
  mattermost: ["https://chat.range.lan", "town-square, flight-test"],
  gitlab: ["https://gitlab.range.lan", "avionics/fc-firmware, propulsion/ecu"],
};

/** Connected context systems: chat, tickets, wiki, code. Indexed so ⌘K and the Analyst find them next to runs. */
export function Sources({ programId, canAdmin }: { programId: string; canAdmin: boolean }) {
  const qc = useQueryClient();
  const cat = useQuery({ queryKey: ["source-catalog"], queryFn: () => api<{ internet: boolean; sources: Kind[] }>("/sources/catalog") });
  const list = useQuery({
    queryKey: ["sources", programId], queryFn: () => api<Src[]>(`/programs/${programId}/sources`),
    refetchInterval: (s) => (s.state.data?.some((x) => x.status === "queued" || x.status === "syncing") ? 1500 : 15000),
  });
  const [open, setOpen] = useState<Kind | null>(null);
  const refresh = () => qc.invalidateQueries({ queryKey: ["sources", programId] });
  const add = useMutation({
    mutationFn: (b: object) => api<Src & { connected_as: string }>(`/programs/${programId}/sources`, { method: "POST", body: JSON.stringify(b) }),
    onSuccess: (s) => { setOpen(null); refresh(); toast(`Connected as ${s.connected_as}: indexing…`); },
    onError: (e) => toast(e.message, "err"),
  });
  const sync = useMutation({ mutationFn: (id: string) => api(`/sources/${id}/sync`, { method: "POST" }), onSuccess: refresh });
  const del = useMutation({ mutationFn: (id: string) => api(`/sources/${id}`, { method: "DELETE" }), onSuccess: () => { refresh(); toast("Source removed, its index deleted"); } });
  const connected = list.data ?? [];

  return (
    <section className="glass card">
      <div className="section-head">
        <h3>Sources</h3>
        <span className="muted small">Chat, tickets, wiki and code your team already uses, searchable with ⌘K next to runs. Only titles, links and snippets are indexed; documents stay in the source.</span>
      </div>
      <div className="src-grid">
        {cat.data?.sources.map((k) => {
          const n = connected.filter((s) => s.kind === k.id).length;
          return (
            <button key={k.id} type="button" className={`src-tile ${k.available ? "" : "off"}`} disabled={!k.available || !canAdmin}
              title={k.available ? (canAdmin ? `Connect ${k.name}` : "Program leads connect sources") : k.verified ? "Needs internet (cloud service)" : "Coming next"}
              onClick={() => setOpen(k)}>
              <img src={LOGO[k.id]} alt="" />
              <span className="src-name">{k.name}</span>
              <span className="src-meta">{k.category} · {k.cloud ? "cloud" : "on-prem"}</span>
              <span className={`src-state ${n ? "on" : ""}`}>{n ? `${n} connected` : k.available ? "Connect" : k.verified ? "Internet off" : "Coming next"}</span>
            </button>
          );
        })}
      </div>

      {open && (
        <form className="src-form" onSubmit={(e) => {
          e.preventDefault(); const f = new FormData(e.currentTarget);
          add.mutate({ kind: open.id, name: f.get("name"), base_url: f.get("url"), token: f.get("token"), scope: f.get("scope") });
        }}>
          <div className="row"><img src={LOGO[open.id]} alt="" className="src-form-logo" /><strong>Connect {open.name}</strong><span className="muted small">{open.token_help}</span></div>
          <div className="row">
            <input name="name" placeholder="Name, e.g. Range chat" defaultValue={open.name} required maxLength={100} />
            <input name="url" type="url" placeholder={PLACEHOLDER[open.id]?.[0] ?? "https://…"} required style={{ flex: 2 }} />
          </div>
          <div className="row">
            <input name="token" type="password" placeholder="Access token (sealed with AES-GCM, never shown again)" required minLength={8} style={{ flex: 2 }} autoComplete="off" />
            <input name="scope" placeholder={`Only these (optional): ${PLACEHOLDER[open.id]?.[1] ?? ""}`} maxLength={1000} />
          </div>
          <div className="row">
            <button className="btn primary" disabled={add.isPending}>{add.isPending ? "Checking token…" : "Connect"}</button>
            <button type="button" className="btn ghost" onClick={() => setOpen(null)}>Cancel</button>
          </div>
        </form>
      )}

      {connected.length > 0 && (
        <div className="table-wrap" style={{ marginTop: 12 }}>
          <table>
            <tbody>
              {connected.map((s) => (
                <tr key={s.id}>
                  <td style={{ width: 28 }}><img src={LOGO[s.kind]} alt={s.kind} className="src-row-logo" /></td>
                  <td>{s.name}<div className="mono small muted clamp">{s.base_url}{s.scope ? ` · ${s.scope}` : ""}</div></td>
                  <td title={s.error}>
                    <span className={`pill ${s.status === "ok" ? "status-ready" : s.status === "failed" ? "status-failed" : "status-parsing"}`}>{s.status}</span>
                    {s.error && <div className="error small clamp">{s.error}</div>}
                  </td>
                  <td className="mono small">{s.items.toLocaleString()} items</td>
                  <td className="mono small muted">{s.last_sync_at ? `synced ${ago(s.last_sync_at)}` : "—"}</td>
                  <td className="right" style={{ whiteSpace: "nowrap" }}>
                    {canAdmin && <>
                      <button className="btn ghost small" disabled={s.status === "syncing" || s.status === "queued"} onClick={() => sync.mutate(s.id)}>Sync</button>{" "}
                      <button className="btn danger small" onClick={() => { if (confirm(`Disconnect ${s.name}? Its index is deleted; nothing changes in ${s.kind}.`)) del.mutate(s.id); }}>Disconnect</button>
                    </>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
