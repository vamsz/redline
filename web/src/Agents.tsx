import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { api } from "./auth";
import { Ev, EvidenceList } from "./Evidence";
import { ago, toast } from "./lib";

type Trace = { tool: string; args: Record<string, unknown>; ok: boolean; preview: string };
export type AgentRun = {
  id: string; agent_id: string; run_id: string | null; status: "queued" | "running" | "done" | "failed"; reply: string;
  trace: Trace[]; citations: unknown[]; evidence: Ev[]; provider: string; model: string; error: string;
  seconds: number | null; created_at: string; agent?: string;
};
type Agent = {
  id: string; name: string; instruction: string; trigger: "run" | "daily"; hour_utc: number; only_flagged: boolean;
  notify: boolean; enabled: boolean; created_at: string; last: AgentRun | null;
};
type Run = { id: string; name: string; created_at: string };

/** Starting points; the lead edits the instruction freely. */
const PRESETS = [
  { name: "Investigator", trigger: "run", instruction:
    "Review every new run that has findings or failed checks. Explain what broke, when, by how much, how it compares " +
    "with earlier runs of the same asset, and what the team already said about it." },
  { name: "Morning brief", trigger: "daily", instruction:
    "Every morning, list what needs attention in this program from the last 24 hours: failed checks, new or recurring " +
    "findings, and runs that look different from their history. Worst first." },
  { name: "Static fire reviewer", trigger: "run", instruction:
    "Review each static fire: chamber pressure and thrust against limits, burn time, ignition and tail-off shape, " +
    "pressure oscillations, and how this motor compares with the previous firings." },
] as const;

export function AgentsTab({ programId, canPlan }: { programId: string; canPlan: boolean }) {
  const qc = useQueryClient();
  const agents = useQuery({
    queryKey: ["agents", programId], queryFn: () => api<Agent[]>(`/programs/${programId}/agents`),
    refetchInterval: (q) => (q.state.data?.some((a) => a.last && ["queued", "running"].includes(a.last.status)) ? 3000 : false),
  });
  const [open, setOpen] = useState<string | null>(null);
  const [draft, setDraft] = useState<{ name: string; trigger: string; instruction: string; hour_utc: number } | null>(null);
  const refresh = () => qc.invalidateQueries({ queryKey: ["agents", programId] });
  const create = useMutation({
    mutationFn: (b: typeof draft) => api<Agent>(`/programs/${programId}/agents`, { method: "POST", body: JSON.stringify(b) }),
    onSuccess: (a) => { refresh(); setDraft(null); setOpen(a.id); toast(`${a.name} is on`); },
    onError: (e) => toast(e.message, "err"),
  });
  const patch = useMutation({
    mutationFn: ({ id, ...b }: { id: string; enabled: boolean }) => api(`/agents/${id}`, { method: "PATCH", body: JSON.stringify(b) }),
    onSuccess: refresh, onError: (e) => toast(e.message, "err"),
  });
  const del = useMutation({
    mutationFn: (id: string) => api(`/agents/${id}`, { method: "DELETE" }),
    onSuccess: () => { refresh(); setOpen(null); }, onError: (e) => toast(e.message, "err"),
  });
  const sel = agents.data?.find((a) => a.id === open);

  return (
    <div className="two-col wide-left">
      <section className="glass card">
        <h3>Agents</h3>
        <p className="muted small">The AI analyst working on its own: it reviews every flagged run, or briefs the team once a day, using
          the data, the limit checks and what was said in connected sources. Each agent is a read-only member of this program
          and uses the org's AI provider. Reports go to the program's webhooks.</p>
        {canPlan && !draft && (
          <div className="row">
            {PRESETS.map((p) => <button key={p.name} className="btn ghost small" onClick={() => setDraft({ ...p, hour_utc: 6 })}>+ {p.name}</button>)}
          </div>
        )}
        {draft && (
          <form className="agent-form" onSubmit={(e) => { e.preventDefault(); create.mutate(draft); }}>
            <input value={draft.name} onChange={(e) => setDraft({ ...draft, name: e.target.value })} required maxLength={100} aria-label="Agent name" />
            <textarea value={draft.instruction} onChange={(e) => setDraft({ ...draft, instruction: e.target.value })} rows={4}
              minLength={10} maxLength={4000} required aria-label="Instruction" />
            <div className="row">
              <select value={draft.trigger} onChange={(e) => setDraft({ ...draft, trigger: e.target.value })} aria-label="Trigger">
                <option value="run">On every flagged run</option><option value="daily">Once a day</option>
              </select>
              {draft.trigger === "daily" && (
                <label className="small">at <input type="number" min={0} max={23} value={draft.hour_utc} style={{ width: 60 }}
                  onChange={(e) => setDraft({ ...draft, hour_utc: Number(e.target.value) })} /> UTC</label>
              )}
              <button className="btn primary" disabled={create.isPending}>Turn on</button>
              <button type="button" className="btn ghost" onClick={() => setDraft(null)}>Cancel</button>
            </div>
          </form>
        )}
        <table>
          <tbody>
            {agents.data?.map((a) => (
              <tr key={a.id} className={open === a.id ? "selected" : "clickable"} onClick={() => setOpen(a.id)}>
                <td><b>{a.name}</b><div className="muted small">{a.trigger === "run" ? "Every flagged run" : `Daily at ${a.hour_utc}:00 UTC`}</div></td>
                <td className="small">{a.last ? <><Status s={a.last.status} /> {ago(a.last.created_at)}</> : <span className="muted">no reports yet</span>}</td>
                <td className="right" onClick={(e) => e.stopPropagation()}>
                  <label className="small"><input type="checkbox" checked={a.enabled} disabled={!canPlan}
                    onChange={(e) => patch.mutate({ id: a.id, enabled: e.target.checked })} /> on</label>
                </td>
              </tr>
            ))}
            {agents.data?.length === 0 && <tr><td className="muted">No agents yet.{canPlan ? " Start from one of the presets above." : ""}</td></tr>}
          </tbody>
        </table>
      </section>
      {sel ? <AgentDetail agent={sel} programId={programId} canPlan={canPlan} onDelete={() => del.mutate(sel.id)} />
        : <section className="glass card muted empty">Select an agent to see its reports.</section>}
    </div>
  );
}

function Status({ s }: { s: AgentRun["status"] }) {
  const cls = { done: "status-ready", failed: "status-failed", queued: "status-queued", running: "status-queued" }[s];
  return <span className={`pill ${cls}`}>{s}</span>;
}

function AgentDetail({ agent, programId, canPlan, onDelete }: { agent: Agent; programId: string; canPlan: boolean; onDelete: () => void }) {
  const qc = useQueryClient();
  const runs = useQuery({
    queryKey: ["agent-runs", agent.id], queryFn: () => api<AgentRun[]>(`/agents/${agent.id}/runs`),
    refetchInterval: (q) => (q.state.data?.some((r) => ["queued", "running"].includes(r.status)) ? 3000 : false),
  });
  const programRuns = useQuery({
    queryKey: ["runs", programId], enabled: canPlan && agent.trigger === "run",
    queryFn: () => api<Run[]>(`/programs/${programId}/runs`),
  });
  const [runId, setRunId] = useState("");
  const now = useMutation({
    mutationFn: () => api(`/agents/${agent.id}/run`, { method: "POST", body: JSON.stringify(runId ? { run_id: runId } : {}) }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["agent-runs", agent.id] }); qc.invalidateQueries({ queryKey: ["agents", programId] }); },
    onError: (e) => toast(e.message, "err"),
  });
  return (
    <section className="glass card">
      <div className="section-head">
        <h3>{agent.name}</h3>
        {canPlan && <button className="btn ghost small" onClick={() => confirm(`Delete ${agent.name}? Its reports stay in the audit log.`) && onDelete()}>Delete</button>}
      </div>
      <p className="small">{agent.instruction}</p>
      {canPlan && (
        <div className="row">
          {agent.trigger === "run" && (
            <select value={runId} onChange={(e) => setRunId(e.target.value)} aria-label="Run to review">
              <option value="">Pick a run…</option>
              {programRuns.data?.map((r) => <option key={r.id} value={r.id}>{r.name}</option>)}
            </select>
          )}
          <button className="btn primary small" disabled={now.isPending || (agent.trigger === "run" && !runId)} onClick={() => now.mutate()}>Run now</button>
        </div>
      )}
      {runs.data?.map((r) => <AgentReport key={r.id} r={r} />)}
      {runs.data?.length === 0 && <p className="muted small">No reports yet.</p>}
    </section>
  );
}

export function AgentReport({ r }: { r: AgentRun }) {
  return (
    <div className="agent-report">
      <div className="muted small">
        <Status s={r.status} /> {r.agent && <b>{r.agent} · </b>}{ago(r.created_at)}
        {r.run_id && <> · <a href={`#/runs/${r.run_id}`}>run</a></>}
        {r.seconds != null && <> · worked {r.seconds} s · {r.trace.length + r.citations.length} sources</>}
        {r.model && <> · {r.model}</>}
      </div>
      {r.status === "failed" && <p className="error small">{r.error}</p>}
      {r.reply && <div className="turn-text">{r.reply}</div>}
      <EvidenceList items={r.evidence} />
      {r.trace.length > 0 && (
        <details className="trace small">
          <summary>{r.trace.length} tool call{r.trace.length > 1 ? "s" : ""}: {r.trace.map((x) => x.tool).join(", ")}</summary>
          {r.trace.map((x, j) => (
            <div key={j} className="mono"><span className={x.ok ? "ok" : "error"}>{x.ok ? "✓" : "✗"}</span> {x.tool}({JSON.stringify(x.args)})
              <div className="muted">{x.preview}</div></div>
          ))}
        </details>
      )}
    </div>
  );
}

/** On a run page: what the program's agents said about this run. */
export function RunAgentReports({ runId }: { runId: string }) {
  const q = useQuery({
    queryKey: ["agent-reports", runId], queryFn: () => api<AgentRun[]>(`/runs/${runId}/agent-reports`),
    refetchInterval: (q) => (q.state.data?.some((r) => ["queued", "running"].includes(r.status)) ? 3000 : false),
  });
  if (!q.data?.length) return null;
  return (
    <section className="glass card">
      <h3>Agent reports</h3>
      {q.data.map((r) => <AgentReport key={r.id} r={r} />)}
    </section>
  );
}
