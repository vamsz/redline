import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { api } from "./auth";
import { useRoute } from "./lib";
import { Ev, EvidenceList } from "./Evidence";
import { VerdictButtons, VerdictInfo } from "./Verdict";

type Trace = { tool: string; args: Record<string, unknown>; ok: boolean; preview: string };
type Citation = { type: "run" | "channel"; id: string; run_id?: string | null; label: string };
type Grounding = {
  verified_ids: string[];
  unverified_ids: string[];
  injection_flags: string[];
  grounded: boolean;
};
type SuggestedWorkbook = { name: string; program_id: string; channels: string[] };
type Reply = {
  session_id: string;
  reply: string;
  trace: Trace[];
  run_ids: string[];
  citations: Citation[];
  grounding: Grounding;
  suggested_workbook?: SuggestedWorkbook | null;
  model: string;
  evidence?: Ev[];
  seconds?: number;
};
type SessionSummary = {
  id: string;
  title: string;
  program_id: string | null;
  run_id: string | null;
  created_at: string;
  updated_at: string;
};
type SessionDetail = SessionSummary & {
  messages: {
    id: string;
    role: "user" | "assistant";
    content: string;
    tool_calls: Trace[];
    citations: Citation[];
    grounding: Grounding;
    evidence?: Ev[];
    seconds?: number | null;
    created_at: string;
  }[];
};
export type Problems = {
  hours: number;
  runs: number;
  quiet_runs: number;
  recurring_findings: number;
  needs_attention: {
    run_id: string;
    run: string;
    severity: "critical" | "warning";
    reviewed: boolean;
    findings: { fid: string; kind: string; severity: string; t: number | null; text: string;
      verdict?: VerdictInfo | null; known?: VerdictInfo | null }[];
    feedback?: { confirmed: number; dismissed: number } | null;
    changed: unknown[];
    similar_cases: { run: string; engineer_records: unknown[] }[];
    trends: { channel: string }[];
  }[];
};

/** Problems found automatically in every recent run - no question, no model; refreshed every minute. */
export function useProblems(hours = 24) {
  return useQuery({
    queryKey: ["analyst-problems", hours],
    queryFn: () => api<Problems>(`/analyst/problems?hours=${hours}`),
    refetchInterval: 60000,
  });
}

function ProblemsView() {
  const [hours, setHours] = useState(24);
  const p = useProblems(hours);
  return (
    <div className="analyst-body">
      <div className="row small" style={{ justifyContent: "space-between" }}>
        <span className="muted">
          Found automatically in every run, nothing to ask.
          {p.data && ` ${p.data.runs} runs checked, ${p.data.quiet_runs} clean.`}
        </span>
        <select aria-label="Time window" value={hours} onChange={(e) => setHours(Number(e.target.value))}>
          <option value={24}>Last 24 h</option>
          <option value={168}>Last 7 days</option>
          <option value={744}>Last 31 days</option>
        </select>
      </div>
      {p.isLoading && <div className="muted small">Checking runs…</div>}
      {p.error && <div className="notice small">{String(p.error)}</div>}
      {p.data && p.data.needs_attention.length === 0 && (
        <div className="muted small">No problems in this window.</div>
      )}
      {p.data?.needs_attention.map((r) => (
        <div key={r.run_id} className="turn assistant">
          <div className="row small">
            <span className={`pill ${r.severity === "critical" ? "badge-warn" : "badge-caution"}`}>{r.severity}</span>
            <a href={`#/runs/${r.run_id}`}><b>{r.run}</b></a>
            {r.reviewed ? <span className="pill badge-ok">reviewed</span> : <span className="muted">not reviewed</span>}
          </div>
          <ul className="small" style={{ margin: "6px 0 0 16px", padding: 0 }}>
            {r.findings.map((f) => (
              <li key={f.fid} style={{ marginBottom: 4 }}>
                {f.text}
                <div><VerdictButtons runId={r.run_id} fid={f.fid} verdict={f.verdict} known={f.known} /></div>
              </li>
            ))}
          </ul>
          {r.feedback && r.feedback.confirmed + r.feedback.dismissed > 0 && (
            <div className="muted small">AI track record on this asset: {r.feedback.confirmed} confirmed, {r.feedback.dismissed} dismissed by engineers</div>
          )}
          {r.trends.length > 0 && (
            <div className="muted small">Drifting run after run: {r.trends.map((t) => t.channel).join(", ")}</div>
          )}
          {r.similar_cases.length > 0 && (
            <div className="muted small">Similar past runs: {r.similar_cases.map((c) => c.run).join(", ")}</div>
          )}
          <button className="btn ghost small" onClick={() => window.dispatchEvent(new CustomEvent("redline:ask",
            { detail: `Investigate run ${r.run} (${r.run_id}): what is wrong, where did it start, and why?` }))}>
            ✦ Investigate
          </button>
        </div>
      ))}
    </div>
  );
}

type Turn = {
  role: "user" | "assistant";
  content: string;
  trace?: Trace[];
  run_ids?: string[];
  citations?: Citation[];
  grounding?: Grounding;
  suggested_workbook?: SuggestedWorkbook | null;
  evidence?: Ev[];
  seconds?: number | null;
};

const SUGGEST_RUN = [
  "Summarize this run: anything abnormal?",
  "Did any limit check fail? Where?",
  "What are the dominant vibration frequencies on the gyro?",
];
const SUGGEST_LIVE = [
  "What changed in the last minute?",
  "Is anything abnormal on this feed right now?",
  "Which channels stopped reporting?",
];
const SUGGEST_ANY = [
  "Which runs failed checks?",
  "Compare the last two runs on altitude",
  "Show the battery voltage trend across runs",
];

/** Slide-over AI analyst. Runs on the site's local model; every tool call is done as the signed-in user. */
type Status = { online: boolean; model: string | null; reason: string | null; provider: "local" | "claude";
  org_provider: "local" | "claude"; cloud_available: boolean; can_configure: boolean };

export function Analyst() {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [tab, setTab] = useState<"problems" | "chat">("problems");
  const [savedWorkbooks, setSavedWorkbooks] = useState<Record<number, string>>({});
  const route = useRoute();
  const runId = route[0] === "runs" || route[0] === "live" ? route[1] : undefined;
  const programId = route[0] === "programs" ? route[1] : undefined;
  const status = useQuery({
    queryKey: ["analyst-status"],
    enabled: open,
    queryFn: () => api<Status>("/analyst/status"),
    refetchInterval: open ? 30000 : false,
  });
  const setProvider = useMutation({
    mutationFn: (provider: "local" | "claude") => api("/analyst/provider", { method: "PUT", body: JSON.stringify({ provider }) }),
    onSettled: () => qc.invalidateQueries({ queryKey: ["analyst-status"] }),
  });
  const cloud = status.data?.provider === "claude";
  const sessions = useQuery({
    queryKey: ["analyst-sessions"],
    enabled: open,
    queryFn: () => api<SessionSummary[]>("/analyst/sessions"),
  });
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => {
    end.current?.scrollIntoView({ behavior: "smooth" });
  }, [turns]); // braces: never return the Promise

  const loadSession = async (id: string) => {
    if (!id) {
      setSessionId(null);
      setTurns([]);
      setSavedWorkbooks({});
      return;
    }
    const detail = await api<SessionDetail>(`/analyst/sessions/${id}`);
    setSessionId(detail.id);
    setSavedWorkbooks({});
    setTurns(
      detail.messages.map((m) => ({
        role: m.role,
        content: m.content,
        trace: m.tool_calls,
        citations: m.citations,
        grounding: m.grounding,
        evidence: m.evidence,
        seconds: m.seconds,
      }))
    );
  };

  const delSession = useMutation({
    mutationFn: (id: string) => api<void>(`/analyst/sessions/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      setSessionId(null);
      setTurns([]);
      setSavedWorkbooks({});
      qc.invalidateQueries({ queryKey: ["analyst-sessions"] });
    },
  });

  const saveWb = useMutation({
    mutationFn: async ({ idx, wb }: { idx: number; wb: SuggestedWorkbook }) => {
      await api(`/programs/${wb.program_id}/workbooks`, {
        method: "POST",
        body: JSON.stringify({ name: wb.name, channels: wb.channels }),
      });
      return { idx, wb };
    },
    onSuccess: ({ idx, wb }) => {
      setSavedWorkbooks((prev) => ({ ...prev, [idx]: `✓ Saved "${wb.name}"` }));
      qc.invalidateQueries({ queryKey: ["workbooks", wb.program_id] });
    },
    onError: (e, { idx }) => {
      setSavedWorkbooks((prev) => ({ ...prev, [idx]: `⚠ ${e.message}` }));
    },
  });

  const ask = useMutation({
    mutationFn: (question: string) =>
      api<Reply>("/analyst/ask", {
        method: "POST",
        body: JSON.stringify({
          session_id: sessionId,
          question,
          run_id: runId ?? null,
          program_id: programId ?? null,
        }),
      }),
    onSuccess: (r) => {
      setSessionId(r.session_id);
      qc.invalidateQueries({ queryKey: ["analyst-sessions"] });
      setTurns((t) => [
        ...t,
        {
          role: "assistant",
          content: r.reply || "(no answer)",
          trace: r.trace,
          run_ids: r.run_ids,
          citations: r.citations,
          grounding: r.grounding,
          suggested_workbook: r.suggested_workbook ?? null,
          evidence: r.evidence,
          seconds: r.seconds,
        },
      ]);
    },
    onError: (e) => setTurns((t) => [...t, { role: "assistant", content: `⚠ ${e.message}` }]),
  });

  const send = (text: string) => {
    const q = text.trim();
    if (!q || ask.isPending) return;
    setTurns((t) => [...t, { role: "user" as const, content: q }]);
    setInput("");
    ask.mutate(q);
  };
  const sendRef = useRef(send);
  sendRef.current = send;

  useEffect(() => {
    const toggle = () => setOpen((o) => !o);
    window.addEventListener("redline:ai", toggle);
    return () => window.removeEventListener("redline:ai", toggle);
  }, []);
  useEffect(() => {
    const onAsk = (e: Event) => {
      setOpen(true);
      setTab("chat");
      sendRef.current((e as CustomEvent<string>).detail);
    };
    window.addEventListener("redline:ask", onAsk);
    return () => window.removeEventListener("redline:ask", onAsk);
  }, []);

  return (
    <>
      {open && (
        <aside className="glass analyst">
          <div className="analyst-head">
            <div>
              <b>AI Analyst</b>{" "}
              <span className="muted small">
                {status.data?.online ? `${cloud ? "cloud" : "local"} · ${status.data.model}` : "offline"}
              </span>
            </div>
            {status.data?.can_configure && status.data.cloud_available && (
              <select aria-label="AI Analyst model provider" value={status.data.org_provider} disabled={setProvider.isPending}
                onChange={(e) => {
                  const v = e.target.value as "local" | "claude";
                  if (v === "local" || confirm("Use Claude (cloud)? Questions and the run data the Analyst reads will be sent to Anthropic's API. Only for unclassified data.")) setProvider.mutate(v);
                }}>
                <option value="local">Local model (air-gapped)</option>
                <option value="claude">Claude (cloud)</option>
              </select>
            )}
            <div className="row">
              {(turns.length > 0 || sessionId) && (
                <button
                  className="btn ghost small"
                  onClick={() => {
                    setSessionId(null);
                    setTurns([]);
                    setSavedWorkbooks({});
                  }}
                >
                  New
                </button>
              )}
              {sessionId && (
                <button
                  className="btn ghost small"
                  disabled={delSession.isPending}
                  onClick={() => delSession.mutate(sessionId)}
                  title="Delete session"
                >
                  Delete
                </button>
              )}
              <button className="btn ghost small" onClick={() => setOpen(false)}>
                ✕
              </button>
            </div>
          </div>

          {sessions.data && sessions.data.length > 0 && (
            <div className="analyst-sessions">
              <select
                aria-label="Analyst session history"
                value={sessionId ?? ""}
                onChange={(e) => loadSession(e.target.value)}
              >
                <option value="">New conversation…</option>
                {sessions.data.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.title || "Untitled session"}
                  </option>
                ))}
              </select>
            </div>
          )}

          {status.data && !status.data.online && (
            <div className="notice small" style={{ padding: "8px 12px" }}>
              Model offline: {status.data.reason}
            </div>
          )}

          <div className="row analyst-tabs" role="tablist">
            <button role="tab" aria-selected={tab === "problems"} className={`btn small ${tab === "problems" ? "primary" : "ghost"}`}
              onClick={() => setTab("problems")}>Problems</button>
            <button role="tab" aria-selected={tab === "chat"} className={`btn small ${tab === "chat" ? "primary" : "ghost"}`}
              onClick={() => setTab("chat")}>Chat</button>
          </div>

          {tab === "problems" && <ProblemsView />}
          {tab === "chat" && <>
          <div className="analyst-body">
            {turns.length === 0 && (
              <div className="muted small">
                <p>
                  Ask about your test data in plain language. Answers come from your data via tools,
                  {cloud ? " computed by Claude through Anthropic's API (enabled by your Org Admin)." : " computed on this site's local model. Nothing leaves your network."}
                </p>
                <p>
                  {runId
                    ? "Context: this run."
                    : programId
                      ? "Context: this program."
                      : "Context: all programs you can access."}
                </p>
                {(route[0] === "live" && runId ? SUGGEST_LIVE : runId ? SUGGEST_RUN : SUGGEST_ANY).map((s) => (
                  <button key={s} className="suggest" onClick={() => send(s)}>
                    {s}
                  </button>
                ))}
              </div>
            )}

            {turns.map((t, i) => (
              <div key={i} className={`turn ${t.role}`}>
                <div className="turn-text">{t.content}</div>

                {t.role === "assistant" && t.seconds != null && (
                  <div className="muted small">
                    Worked {t.seconds} s · {(t.trace?.length ?? 0) + (t.citations?.length ?? 0)} sources
                  </div>
                )}
                {t.role === "assistant" && <EvidenceList items={t.evidence} />}

                {t.role === "assistant" && t.grounding && (
                  <div className="grounding-row small">
                    {t.grounding.grounded === false || (t.grounding.unverified_ids?.length ?? 0) > 0 ? (
                      <span className="pill badge-warn">
                        ⚠ Unverified refs ({t.grounding.unverified_ids?.length ?? 0})
                      </span>
                    ) : (
                      ((t.grounding.verified_ids?.length ?? 0) > 0 || (t.trace?.length ?? 0) > 0) && (
                        <span className="pill badge-ok">✓ Verified against data</span>
                      )
                    )}
                    {(t.grounding.injection_flags?.length ?? 0) > 0 && (
                      <span className="pill badge-sec">🛡 Untrusted metadata sanitized</span>
                    )}
                  </div>
                )}

                {t.trace && t.trace.length > 0 && (
                  <details className="trace small">
                    <summary>
                      {t.trace.length} tool call{t.trace.length > 1 ? "s" : ""}:{" "}
                      {t.trace.map((x) => x.tool).join(", ")}
                    </summary>
                    {t.trace.map((x, j) => (
                      <div key={j} className="mono">
                        <span className={x.ok ? "ok" : "error"}>{x.ok ? "✓" : "✗"}</span> {x.tool}(
                        {JSON.stringify(x.args)})<div className="muted">{x.preview}</div>
                      </div>
                    ))}
                  </details>
                )}

                {((t.citations && t.citations.length > 0) || (t.run_ids && t.run_ids.length > 0)) && (
                  <div className="small run-links">
                    {t.citations && t.citations.length > 0
                      ? t.citations.map((c, ci) => {
                          const href = c.type === "run" ? `#/runs/${c.id}` : c.run_id ? `#/runs/${c.run_id}` : null;
                          return href ? (
                            <a key={`${c.type}-${c.id}-${ci}`} href={href} className="tag">
                              {c.type === "run" ? `run · ${c.label}` : `ch · ${c.label}`}
                            </a>
                          ) : (
                            <span key={`${c.type}-${c.id}-${ci}`} className="tag">
                              {c.label}
                            </span>
                          );
                        })
                      : t.run_ids?.map((r, ri) => (
                          <a key={r} href={`#/runs/${r}`} className="tag">
                            open run {t.run_ids!.length > 1 ? ri + 1 : ""}
                          </a>
                        ))}
                  </div>
                )}

                {t.suggested_workbook && (
                  <div className="wb-suggest small">
                    <div>
                      <b>Suggested workbook:</b> {t.suggested_workbook.name}
                    </div>
                    <div className="muted mono">{t.suggested_workbook.channels.join(", ")}</div>
                    <div className="row" style={{ marginTop: 6 }}>
                      <button
                        className="btn small primary"
                        disabled={saveWb.isPending || savedWorkbooks[i]?.startsWith("✓")}
                        onClick={() => saveWb.mutate({ idx: i, wb: t.suggested_workbook! })}
                      >
                        {savedWorkbooks[i]?.startsWith("✓") ? "Saved workbook" : "Save workbook"}
                      </button>
                      {savedWorkbooks[i] && <span className="muted">{savedWorkbooks[i]}</span>}
                    </div>
                  </div>
                )}
              </div>
            ))}

            {ask.isPending && <div className="turn assistant muted small">Analyzing your data…</div>}
            <div ref={end} />
          </div>

          <form
            className="analyst-input"
            onSubmit={(e) => {
              e.preventDefault();
              send(input);
            }}
          >
            <input
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="e.g. What was the max vertical speed?"
              maxLength={4000}
            />
            <button className="btn primary" disabled={ask.isPending}>
              Ask
            </button>
          </form>
          </>}
        </aside>
      )}
    </>
  );
}
