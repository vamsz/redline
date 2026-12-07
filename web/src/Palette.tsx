import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { api } from "./auth";
import { go } from "./lib";
import { LOGO } from "./Sources";

type Results = {
  programs: { id: string; name: string }[];
  runs: { id: string; name: string; status: string; tags: string[] }[];
  channels: { id: string; name: string; unit: string; run_id: string; run_name: string }[];
  assets: { id: string; name: string; kind: string; serial: string }[];
  items: { id: string; kind: string; title: string; url: string; snippet: string; author: string; container: string; source_kind: string; source_name: string }[];
};
type Item = { key: string; kind: string; title: string; sub: string; href: string; logo?: string; external?: boolean };

/** ⌘K / Ctrl+K: jump to any program, run, channel or asset. */
export function Palette() {
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const [debounced, setDebounced] = useState("");
  const [sel, setSel] = useState(0);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); setOpen((o) => !o); }
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  useEffect(() => { if (open) { setQ(""); setSel(0); setTimeout(() => input.current?.focus(), 0); } }, [open]);
  useEffect(() => { const t = setTimeout(() => setDebounced(q.trim()), 150); return () => clearTimeout(t); }, [q]);

  const res = useQuery({
    queryKey: ["search", debounced],
    enabled: open && debounced.length > 0,
    queryFn: () => api<Results>(`/search?q=${encodeURIComponent(debounced)}`),
  });
  const r = res.data;
  const items: Item[] = r ? [
    ...r.runs.map((x) => ({ key: "r" + x.id, kind: "Run", title: x.name, sub: [x.status, ...x.tags].join(" · "), href: `/runs/${x.id}` })),
    ...r.channels.map((x) => ({ key: "c" + x.id, kind: "Channel", title: x.name + (x.unit ? ` [${x.unit}]` : ""), sub: x.run_name, href: `/runs/${x.run_id}?ch=${x.id}` })),
    ...r.programs.map((x) => ({ key: "p" + x.id, kind: "Program", title: x.name, sub: "", href: `/programs/${x.id}` })),
    ...r.assets.map((x) => ({ key: "a" + x.id, kind: "Asset", title: x.name, sub: [x.kind, x.serial].filter(Boolean).join(" · "), href: `/assets?asset=${x.id}` })),
    ...(r.items ?? []).map((x) => ({ key: "s" + x.id, kind: x.kind.replace("_", " "), title: x.title, sub: [x.container, x.author].filter(Boolean).join(" · "), href: x.url, logo: LOGO[x.source_kind], external: true })),
  ] : [];

  const pick = (it?: Item) => {
    if (!it) return;
    if (it.external) window.open(it.href, "_blank", "noopener,noreferrer"); else go(it.href);
    setOpen(false);
  };
  if (!open) return null;
  return (
    <div className="palette-backdrop" onClick={() => setOpen(false)}>
      <div className="glass palette" onClick={(e) => e.stopPropagation()}>
        <input
          ref={input} value={q} placeholder="Search runs, channels, assets, chat, issues, code…"
          onChange={(e) => { setQ(e.target.value); setSel(0); }}
          onKeyDown={(e) => {
            if (e.key === "ArrowDown") { e.preventDefault(); setSel((s) => Math.min(s + 1, items.length - 1)); }
            if (e.key === "ArrowUp") { e.preventDefault(); setSel((s) => Math.max(s - 1, 0)); }
            if (e.key === "Enter") pick(items[sel]);
          }}
        />
        <div className="palette-list">
          {debounced && !res.isFetching && items.length === 0 && <div className="muted palette-empty">No matches for “{debounced}”.</div>}
          {items.map((it, i) => (
            <div key={it.key} className={i === sel ? "palette-item on" : "palette-item"} onMouseEnter={() => setSel(i)} onClick={() => pick(it)}>
              <span className="palette-kind">{it.logo && <img src={it.logo} alt="" className="palette-logo" />}{it.kind}</span>
              <span className="mono">{it.title}</span>
              <span className="muted small">{it.sub}</span>
            </div>
          ))}
        </div>
        <div className="palette-foot muted small"><kbd>↑</kbd><kbd>↓</kbd> navigate · <kbd>Enter</kbd> open · <kbd>Esc</kbd> close</div>
      </div>
    </div>
  );
}
