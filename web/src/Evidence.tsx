import { useQuery } from "@tanstack/react-query";

import { api } from "./auth";
import { Band, envelope, Line, Panel } from "./Views";

export type Ev = {
  run_id: string; run_name: string; channel_id: string; channel: string; unit: string;
  t0: number | null; t1: number | null; mark: number | null; band: [number, number] | null; why: string;
  lo: number | null; hi: number | null;
};
type Series = { t: number[]; min: number[]; max: number[] };

/** The chart behind an AI answer: the channel the tools looked at, its limit lines, the broken window shaded. */
export function EvidenceChart({ ev }: { ev: Ev }) {
  const q = useQuery({
    queryKey: ["evidence", ev.run_id, ev.channel_id, ev.t0, ev.t1],
    queryFn: () => {
      const p = new URLSearchParams({ channels: ev.channel_id, max_points: "600" });
      if (ev.t0 != null) p.set("t0", String(ev.t0));
      if (ev.t1 != null) p.set("t1", String(ev.t1));
      return api<{ t0: number; t1: number; channels: Record<string, Series> }>(`/runs/${ev.run_id}/data?${p}`);
    },
  });
  if (q.isError) return <div className="muted small">Chart unavailable: {(q.error as Error).message}</div>;
  if (!q.data) return <div className="wb-panel skeleton" style={{ height: 180 }} />;
  const s = q.data.channels[ev.channel_id];
  const data = s ? envelope(s) : { t: [], v: [] };
  const x: [number, number] = [ev.t0 ?? q.data.t0, ev.t1 ?? q.data.t1];
  const flat = (v: number, label: string): Line => ({ label, t: [x[0], x[1]], v: [v, v], step: true });
  const lines: Line[] = [{ label: ev.channel, ...data },
    ...(ev.hi != null ? [flat(ev.hi, `limit ${ev.hi}`)] : []), ...(ev.lo != null ? [flat(ev.lo, `limit ${ev.lo}`)] : [])];
  const bands: Band[] = ev.band ? [{ t0: ev.band[0], t1: ev.band[1], label: "limit broken", color: "rgba(229,72,77,0.16)" }] : [];
  const events = ev.mark != null && !ev.band ? [{ t: ev.mark, level: "warning", text: ev.why }] : undefined;
  return (
    <div className="evidence">
      <Panel title={`${ev.channel} · ${ev.run_name}`} unit={ev.unit} lines={lines} x={x} bands={bands} events={events}
        height={130} caption={ev.why} actions={<a className="btn ghost small" href={`#/runs/${ev.run_id}`}>Open run</a>} />
    </div>
  );
}

export function EvidenceList({ items }: { items?: Ev[] }) {
  if (!items?.length) return null;
  return <div className="evidence-list">{items.map((e) => <EvidenceChart key={`${e.run_id}:${e.channel_id}`} ev={e} />)}</div>;
}
