/**
 * Benchmarks page — native /api/benchmarks/* over the hal0.bench store.
 *
 * Tabs (slot-tabs pattern, matches models.jsx):
 *   Roster — the model board: hal0 roster (measured + unmeasured) with
 *            decode/prefill/accept, expandable per-model detail (lane×depth
 *            matrix, history sparkline, run chips) and a queue button.
 *   Runs   — run records newest-first with the full-detail drawer (identity
 *            chips, per-rep table, telemetry, artifacts).
 *   Evals  — agentic-eval leaderboard (model × task scores).
 *   Run    — worker control (Start/Pause/Stop + exclusive), the queue, and
 *            the staleness plan.
 *
 * Data: GET  /api/benchmarks/roster|cells|history|runs|runs/{id}|evals|plan|queue
 *       POST /api/benchmarks/queue {model|suite, lanes?, configs?, kind?}
 *       POST /control {action,exclusive} · DELETE /api/benchmarks/queue/{id}
 */

import { copyTextToClipboard } from '@/lib/clipboard';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { apiDelete, apiGet, apiPost } from '../api/client';
import { useUpdateState } from '../api/hooks/useUpdates';
import { revealActiveTab } from './mobile/revealActiveTab.js';

/* ── types ── */

interface RosterModel {
  id: string;
  gguf?: string;
  name?: string | null;
  hf_repo?: string | null;
  decode_ts: number | null;
  prefill_ts: number | null;
  accept: number | null;
  caps: string[];
  spec: string | null;
  kv: string | null;
  size_gb: number | null;
  detail: {
    run_id?: string; measured?: string; lane?: string;
    image?: string; llamacpp_build?: string;
    depth?: number; sampler?: string; reps?: number;
    stddev?: number; ttft_ms_p50?: number | null;
  } | null;
  runs: number;
  last_run: string | null;
  measured?: boolean;
}

interface RosterResponse {
  schema: number;
  host: { gpu: string; mem_gb: number; hal0: string };
  models: RosterModel[];
}

interface CellRow {
  lane: string; depth: number; kind: string;
  cell_key?: string; trigger?: string; config?: string; run_id?: string;
  decode_ts_med?: number | null;
  record?: {
    summary?: {
      decode_ts_med?: number | null; prefill_ts_med?: number | null;
      accept_med?: number | null; ttft_ms_p50?: number | null; decode_ts_stddev?: number | null;
    };
    config?: string;
    reps?: unknown[];
  };
}

interface HistoryPoint {
  ts: string; decode_ts_med?: number | null; prefill_ts_med?: number | null;
  config?: string; lane?: string; depth?: number; trigger?: string; cell_key?: string;
}

interface RegressionFlag {
  cell_key: string; model_id: string; delta_pct: number;
  newest_ts: string | null; trailing_median: number | null; run_ids: string[];
}

interface RunSummary {
  run_id: string; suite: string; trigger: string; model: string | null;
  lane: string; kind: string; depth: number | null; outcome: string;
  decode_ts_med: number | null; prefill_ts_med?: number | null; reps: number; config: string;
}

interface QueueItem {
  id: string; label: string; suite?: string | null; model?: string | null; enqueued?: string;
}

/** A queued item the worker could not run: the queue item plus the fields
 *  control.fail() adds (src/hal0/bench/control.py, #2387). */
interface FailedQueueItem extends QueueItem {
  outcome: string; note: string; failed_at: string;
}

interface QueueState {
  control: { state: string; exclusive: boolean };
  active: any;
  updated: string | null;
  items: QueueItem[];
  failed: FailedQueueItem[];
}

/* ── helpers ── */

const toast = (msg: string, kind: string = 'info') => (window as any).__hal0Toast?.(msg, kind);

const fmt = (v: number): string => (Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(1));
const cleanName = (id: string): string =>
  id && id.includes('/') ? id.split('/').pop()!.replace(/\.gguf$/i, '') : (id || '?');
const laneLabel = (l: string): string => ({ rocm: 'ROCM', vulkan_radv: 'VULK' } as any)[l] || String(l || '?').toUpperCase();
const runDate = (rid: string): string => (rid || '').slice(0, 10);
const runTime = (rid: string): string => (rid || '').slice(11, 16);

const OUTCOME_COLOR: Record<string, string> = {
  ok: 'var(--ok)',
  'skipped-contended': 'var(--warn)',
  failed: 'var(--err)',
  oom: 'var(--dev-vulkan, var(--info))',
};
const outcomeColor = (o: string): string => OUTCOME_COLOR[o] || 'var(--fg-4)';

const TRIGGER_COLOR: Record<string, string> = {
  manual: 'var(--fg-3)', scheduled: 'var(--info)', queue: 'var(--accent)',
};
const triggerColor = (t: string): string => TRIGGER_COLOR[t] || 'var(--fg-4)';

function TriggerChip({ t }: { t?: string | null }) {
  if (!t) return <Dash />;
  return (
    <span style={{ ...chipStyle, fontSize: 9, padding: '0.08rem 0.4rem', color: triggerColor(t), background: 'transparent' }}>
      {t}
    </span>
  );
}

const laneColor = (l: string): string =>
  l === 'rocm' ? 'var(--dev-rocm, var(--err))' : l === 'vulkan_radv' ? 'var(--dev-vulkan, var(--info))' : 'var(--fg-3)';

const mono = 'var(--jbm, monospace)';

const cellTd: React.CSSProperties = { padding: '0.5rem 0.7rem', borderBottom: '1px solid var(--line-soft)' };
const numTd: React.CSSProperties = { ...cellTd, textAlign: 'right', fontFamily: mono, fontVariantNumeric: 'tabular-nums' as any };
const thStyle = (align: 'left' | 'right'): React.CSSProperties => ({
  position: 'sticky', top: 0, zIndex: 2, background: 'var(--bg-1)',
  fontFamily: mono, fontSize: 9, letterSpacing: '0.07em',
  textTransform: 'uppercase' as const, color: 'var(--fg-4)',
  fontWeight: 600, textAlign: align,
  padding: '0.45rem 0.7rem', borderBottom: '1px solid var(--line)',
});
const h4Style: React.CSSProperties = {
  margin: '0 0 0.5rem', fontFamily: mono, fontSize: 9, letterSpacing: '0.08em',
  textTransform: 'uppercase', color: 'var(--fg-4)', fontWeight: 600,
};
const chipStyle: React.CSSProperties = {
  fontFamily: mono, fontSize: 10, padding: '0.15rem 0.5rem',
  border: '1px solid var(--line)', borderRadius: '0.3rem', background: 'var(--bg-2)',
  display: 'inline-flex', alignItems: 'center', gap: 4,
};

const Dash = () => <span style={{ color: 'var(--fg-4)' }}>{'—'}</span>;

/* ── bench menu (the queue dropdown) ── */

interface BenchOption {
  key: string;
  label: string;
  desc: string;
  body: Record<string, unknown>; // merged into POST /api/benchmarks/queue {model, ...body}
}

// Flag grid for Tune Bench — every flag must be in the planner's _TUNE_FLAGS
// whitelist or the plan step rejects the variant.
const TUNE_CONFIGS = [
  { label: 'default', flags: {} },
  { label: 'b512-ub256', flags: { '-b': '512', '-ub': '256' } },
  { label: 'b1024-ub512', flags: { '-b': '1024', '-ub': '512' } },
  { label: 'fa-on', flags: { '-fa': '1' } },
  { label: 'kv-q8', flags: { '-ctk': 'q8_0', '-ctv': 'q8_0' } },
];

const BENCH_OPTIONS: BenchOption[] = [
  { key: 'vulkan', label: 'Vulkan Bench', desc: 'pp + tg on the vulkan_radv lane', body: { lanes: ['vulkan_radv'] } },
  { key: 'rocm', label: 'ROCm Bench', desc: 'pp + tg on the rocm lane', body: { lanes: ['rocm'] } },
  { key: 'compare', label: 'Comparison of Both', desc: 'same cells on rocm + vulkan_radv', body: { lanes: ['rocm', 'vulkan_radv'] } },
  { key: 'tools', label: 'Tool Bench', desc: 'agentic tool-calling eval (live endpoint)', body: { kind: 'eval' } },
  { key: 'tune', label: 'Tune Bench', desc: `flag-tuning grid — ${TUNE_CONFIGS.length} configs`, body: { configs: TUNE_CONFIGS } },
];

function QueueMenu({ onPick, label = '+ queue', disabled = false, title }: {
  onPick: (opt: BenchOption) => void;
  label?: string;
  disabled?: boolean;
  title?: string;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  return (
    <div ref={ref} style={{ position: 'relative', display: 'inline-block' }} onClick={e => e.stopPropagation()}>
      <button
        className="btn ghost sm"
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={disabled}
        title={title || 'Queue a benchmark run for this model'}
        onClick={() => setOpen(o => !o)}
        style={{ fontSize: 10, padding: '2px 8px' }}
      >
        {label} <span style={{ fontSize: 8, opacity: 0.7 }}>{'▾'}</span>
      </button>
      {open && (
        <div role="menu" style={{
          position: 'absolute', top: 'calc(100% + 4px)', right: 0, zIndex: 30,
          minWidth: 220, padding: 4,
          background: 'var(--bg-1)', border: '1px solid var(--line)',
          borderRadius: 'var(--rad-lg, 8px)', boxShadow: '0 8px 24px rgba(0, 0, 0, 0.35)',
        }}>
          {BENCH_OPTIONS.map(opt => (
            <button
              key={opt.key}
              role="menuitem"
              onClick={() => { setOpen(false); onPick(opt); }}
              style={{
                display: 'block', width: '100%', textAlign: 'left', padding: '6px 9px',
                background: 'transparent', border: 'none', borderRadius: '0.3rem',
                cursor: 'pointer', color: 'var(--fg)',
              }}
              onMouseEnter={e => { e.currentTarget.style.background = 'var(--bg-2)'; }}
              onMouseLeave={e => { e.currentTarget.style.background = 'transparent'; }}
            >
              <div style={{ fontFamily: mono, fontSize: 11 }}>{opt.label}</div>
              <div style={{ fontFamily: mono, fontSize: 9, color: 'var(--fg-4)', marginTop: 1 }}>{opt.desc}</div>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function Num({ v, unit }: { v: number | null | undefined; unit?: string }) {
  if (v == null) return <Dash />;
  return (
    <span style={{ fontFamily: mono, fontVariantNumeric: 'tabular-nums' as any }}>
      {fmt(v)}{unit && <span style={{ fontSize: 9, color: 'var(--fg-4)', marginLeft: 2 }}>{unit}</span>}
    </span>
  );
}

/* ── decode-speed bucket: 3-bar meter + number, never colour alone ──
 * fast >=60 t/s, mid >=25 t/s, slow <25 t/s — wording/thresholds match the
 * hal0.dev roster idiom (design handoff bench-app.jsx BucketLegend/Decode). */
type Bucket = 'fast' | 'mid' | 'slow';
const BUCKET_COLOR: Record<Bucket, string> = { fast: 'var(--ok)', mid: 'var(--accent)', slow: 'var(--err)' };
const bucketOf = (v: number): Bucket => (v >= 60 ? 'fast' : v >= 25 ? 'mid' : 'slow');

function DecodeMeter({ v, sd }: { v: number | null | undefined; sd?: number | null }) {
  if (v == null) return <Dash />;
  const b = bucketOf(v);
  const color = BUCKET_COLOR[b];
  const fill = { fast: 3, mid: 2, slow: 1 }[b];
  return (
    <span title={`${b} · ${fmt(v)} t/s`} style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
      <span aria-hidden="true" style={{ display: 'inline-flex', gap: 1.5 }}>
        {[0, 1, 2].map(i => (
          <i key={i} style={{ display: 'inline-block', width: 3, height: 11, borderRadius: 1, background: i < fill ? color : 'var(--fg-5)' }} />
        ))}
      </span>
      <span style={{ fontFamily: mono, fontSize: 13, fontVariantNumeric: 'tabular-nums' as any, color: b === 'fast' ? color : b === 'slow' ? color : 'var(--fg)', fontWeight: b === 'fast' ? 600 : 400 }}>
        {fmt(v)}
      </span>
      <span style={{ fontSize: 9, color: 'var(--fg-4)' }}>t/s</span>
      {sd != null && <span style={{ fontSize: 9, color: 'var(--fg-4)' }}>±{fmt(sd)}</span>}
    </span>
  );
}

function BucketLegend() {
  return (
    <div style={{
      display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '5px 16px',
      padding: '6px 2px 12px', fontFamily: mono, fontSize: 10.5, color: 'var(--fg-3)',
    }}>
      <span><span style={{ display: 'inline-block', width: 8, height: 8, borderRadius: 2, marginRight: 5, verticalAlign: 'middle', background: BUCKET_COLOR.fast }} />&ge;60 t/s</span>
      <span><span style={{ display: 'inline-block', width: 8, height: 8, borderRadius: 2, marginRight: 5, verticalAlign: 'middle', background: BUCKET_COLOR.mid }} />25&ndash;60</span>
      <span><span style={{ display: 'inline-block', width: 8, height: 8, borderRadius: 2, marginRight: 5, verticalAlign: 'middle', background: BUCKET_COLOR.slow }} />&lt;25</span>
      <span style={{ color: 'var(--fg-5)' }}>&middot;</span>
      <span><CapIconLegendEntry k="mtp" /></span>
      <span><CapIconLegendEntry k="tools" /></span>
      <span><CapIconLegendEntry k="coding" /></span>
      <span><CapIconLegendEntry k="vision" /></span>
      <span><CapIconLegendEntry k="chat" /></span>
    </div>
  );
}

const CAP_LABEL: Record<string, string> = { mtp: 'MTP speculative', vision: 'Vision', tools: 'Tool-calling', coding: 'Coding', chat: 'Chat' };
function CapIconLegendEntry({ k }: { k: string }) {
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
      <span style={{ display: 'inline-flex', width: '0.9rem', height: '0.9rem', color: CAP_COLOR[k] || 'var(--fg-3)' }}>{CAP_SVG[k]}</span>
      {CAP_LABEL[k]}
    </span>
  );
}

const CAP_ALIAS: Record<string, string> = { mtp: 'mtp', vision: 'vision', tools: 'tools', 'tool-calling': 'tools', agent: 'tools', coder: 'coding', coding: 'coding', chat: 'chat' };
const CAP_COLOR: Record<string, string> = { mtp: 'var(--accent)', vision: 'var(--info)', tools: 'var(--ok)', coding: 'var(--ok)', chat: 'var(--fg-2)' };
const CAP_SVG: Record<string, React.ReactNode> = {
  mtp: <svg viewBox="0 0 16 16" fill="currentColor"><path d="M8.7 1 3 9h3.6l-1 6 6.4-8H9.1z" /></svg>,
  vision: <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4"><path d="M1 8s2.6-4.6 7-4.6S15 8 15 8s-2.6 4.6-7 4.6S1 8 1 8z" /><circle cx="8" cy="8" r="1.9" /></svg>,
  tools: <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round"><path d="M10.3 1.6a3.4 3.4 0 0 0-3.2 4.5L1.7 11.4 4 13.7l5.3-5.4a3.4 3.4 0 0 0 4.5-3.2l-2 2-2-2z" /></svg>,
  coding: <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round"><polyline points="5 4 1.6 8 5 12" /><polyline points="11 4 14.4 8 11 12" /></svg>,
  chat: <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round"><path d="M2 3.5h12v7H6.5L3.5 13V10.5H2z" /></svg>,
};

function CapIcons({ caps }: { caps: string[] }) {
  const keys: string[] = [];
  for (const c of caps || []) {
    const k = CAP_ALIAS[String(c).toLowerCase()];
    if (k && !keys.includes(k)) keys.push(k);
  }
  if (!keys.length) return <Dash />;
  return (
    <>
      {keys.map(k => (
        <span key={k} title={k} style={{
          display: 'inline-flex', width: '1.05rem', height: '1.05rem', marginRight: '0.15rem',
          color: CAP_COLOR[k] || 'var(--fg-3)', verticalAlign: 'middle',
        }}>{CAP_SVG[k]}</span>
      ))}
    </>
  );
}

/* ── sparkline ── */

// Single-lane sparkline: decode (solid) + prefill (dashed), both in the
// lane's colour with the lane's marker shape — colour is a lane signal
// everywhere now, not a generic "accent decode" convention. `lane` is
// optional only for the one truly-unscoped fallback (a model with no lane
// data at all, rendering the pooled /history?model= series) — falls back to
// the old accent/circle look there.
function Sparkline({ points, lane }: { points: HistoryPoint[]; lane?: string }) {
  const W = 260, H = 54, pad = 6;
  const color = lane ? laneColor(lane) : 'var(--accent)';
  const shape = lane ? laneMarkerFor(lane) : ('circle' as const);
  const decodePts = points.map((p, i) => ({ i, v: p.decode_ts_med })).filter(p => typeof p.v === 'number') as { i: number; v: number }[];
  const prefillPts = points.map((p, i) => ({ i, v: p.prefill_ts_med })).filter(p => typeof p.v === 'number') as { i: number; v: number }[];

  if (decodePts.length === 0 && prefillPts.length === 0) {
    return (
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" height={H} data-testid="bench-sparkline">
        <text x={W / 2} y={H / 2 + 3} textAnchor="middle" fill="var(--fg-4)" fontSize={9}>no series yet</text>
      </svg>
    );
  }
  if (points.length === 1) {
    // A single sweep still gets PLOTTED (centered marker + value), not a
    // placeholder sentence — the next sweep extends it into a line. Decode
    // is filled; prefill (if this sweep has it) is a hollow ring at the same
    // spot — a dashed LINE has no point analogue, so fill state carries the
    // metric signal here.
    return (
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" height={H} data-testid="bench-sparkline">
        {prefillPts.length === 1 && (
          <Marker lane={lane} metric="prefill" shape={shape} cx={W / 2} cy={H / 2} r={4} fill="none" stroke={color} title={`prefill ${fmt(prefillPts[0].v)} t/s`} />
        )}
        {decodePts.length === 1 && (
          <>
            <Marker lane={lane} metric="decode" shape={shape} cx={W / 2} cy={H / 2} r={2.5} fill={color} title={`decode ${fmt(decodePts[0].v)} t/s`} />
            <text x={W / 2} y={H / 2 - 9} textAnchor="middle" fill="var(--fg-3)" fontSize={9} fontFamily="var(--mono)">
              {decodePts[0].v.toFixed(1)}
            </text>
          </>
        )}
      </svg>
    );
  }

  const N = points.length;
  const x = (i: number) => pad + (i * (W - 2 * pad)) / (N - 1);
  const decodeScale = metricScale(decodePts.map(p => p.v), H, pad);
  const prefillScale = metricScale(prefillPts.map(p => p.v), H, pad);

  // Regression-dip highlighting (decode only): a >10% drop against the prior
  // point turns the line + that point's marker to the warn colour.
  const dipIdx = decodePts.findIndex((p, k) => k > 0 && p.v < decodePts[k - 1].v * 0.9);

  const decodePath = decodeScale ? decodePts.map((p, k) => `${k ? 'L' : 'M'}${x(p.i).toFixed(1)},${decodeScale.y(p.v).toFixed(1)}`).join(' ') : '';
  const prefillPath = prefillScale && prefillPts.length >= 2
    ? prefillPts.map((p, k) => `${k ? 'L' : 'M'}${x(p.i).toFixed(1)},${prefillScale.y(p.v).toFixed(1)}`).join(' ')
    : '';

  return (
    <svg viewBox={`0 0 ${W} ${H}`} width="100%" height={H} data-testid="bench-sparkline">
      {prefillPath && (
        <path data-lane={lane} data-metric="prefill" d={prefillPath} fill="none" stroke={color} strokeWidth={1.5} strokeDasharray="4 3" opacity={0.75} />
      )}
      {prefillScale && prefillPts.length === 1 && (
        <Marker lane={lane} metric="prefill" shape={shape} cx={x(prefillPts[0].i)} cy={prefillScale.y(prefillPts[0].v)} r={2.4} fill="none" stroke={color} title={`prefill ${fmt(prefillPts[0].v)} t/s`} />
      )}
      {decodePath && (
        <path data-lane={lane} data-metric="decode" d={decodePath} fill="none" stroke={dipIdx > -1 ? 'var(--warn)' : color} strokeWidth={1.5} />
      )}
      {decodeScale && decodePts.map((p, k) => (
        <Marker
          key={p.i} lane={lane} metric="decode" shape={shape}
          cx={x(p.i)} cy={decodeScale.y(p.v)} r={k === dipIdx ? 2.4 : 1.7}
          fill={k === dipIdx ? 'var(--warn)' : color}
          title={`${fmt(p.v)} t/s${k === dipIdx ? ' — regression dip' : ''}`}
        />
      ))}
      {decodeScale && <text x={pad} y={10} fill="var(--fg-4)" fontSize={8}>{fmt(decodeScale.max)}</text>}
      {decodeScale && <text x={pad} y={H - 1} fill="var(--fg-4)" fontSize={8}>{fmt(decodeScale.min)}</text>}
    </svg>
  );
}

/* ── root ── */

type BenchTab = 'roster' | 'runs' | 'evals' | 'queue';
const BENCH_TABS: BenchTab[] = ['roster', 'runs', 'evals', 'queue'];
const benchTabFromParam = (param?: string | null): BenchTab =>
  BENCH_TABS.includes(param as BenchTab) ? (param as BenchTab) : 'roster';

// Tabs are hash-routed (#benchmarks/<tab>) so the sidebar sub-links track
// them; bare #benchmarks or an unknown param shows the Roster.
const Benchmarks: React.FC<{ param?: string | null }> = ({ param = null }) => {
  const tab = benchTabFromParam(param);
  const setTab = (id: BenchTab) => { window.location.hash = '#benchmarks/' + id; };
  const [roster, setRoster] = useState<RosterModel[]>([]);
  const [host, setHost] = useState<RosterResponse['host'] | null>(null);
  const [rosterErr, setRosterErr] = useState<string | null>(null);
  const [rosterLoading, setRosterLoading] = useState(true);
  const [queue, setQueue] = useState<QueueState | null>(null);
  const [queueErr, setQueueErr] = useState<string | null>(null);
  const [regressions, setRegressions] = useState<RegressionFlag[]>([]);

  const loadRoster = useCallback(() => {
    setRosterLoading(true);
    apiGet<RosterResponse>('/api/benchmarks/roster')
      .then(d => { setRoster(d.models || []); setHost(d.host || null); setRosterErr(null); })
      .catch(e => setRosterErr(e.message))
      .finally(() => setRosterLoading(false));
    apiGet<{ count: number; flags: RegressionFlag[] }>('/api/benchmarks/regressions')
      .then(d => setRegressions(d.flags || []))
      .catch(() => setRegressions([]));
  }, []);

  // One queue request at a time: the 3 s poll, a Retry pressed repeatedly and the refresh after
  // an action all come through here, and none may stack behind a slow answer.
  // A request older than QUEUE_BUSY_MAX_MS no longer holds the others back, so one that never
  // answers cannot stop the page from refreshing for good.
  const queueBusySince = useRef<number | null>(null);
  const loadQueue = useCallback(() => {
    const now = Date.now();
    if (queueBusySince.current !== null && now - queueBusySince.current < QUEUE_BUSY_MAX_MS) return;
    queueBusySince.current = now;
    const mine = now;
    apiGet<QueueState>('/api/benchmarks/queue')
      .then(d => { setQueue(d); setQueueErr(null); })
      // Keep the last good queue on screen; say that the refresh failed.
      .catch(e => setQueueErr(errText(e)))
      .finally(() => { if (queueBusySince.current === mine) queueBusySince.current = null; });
  }, []);

  useEffect(() => { loadRoster(); }, [loadRoster]);
  useEffect(() => {
    loadQueue();
    const t = setInterval(loadQueue, 3000);
    return () => clearInterval(t);
  }, [loadQueue]);

  const enqueueBench = useCallback(async (id: string, opt: BenchOption) => {
    try {
      await apiPost('/api/benchmarks/queue', { model: id, ...opt.body });
      toast(`Queued ${opt.label} for ${cleanName(id)} — start the worker on the Run Queue tab`, 'ok');
      loadQueue();
    } catch (e: any) { toast(`Queue failed: ${e.message}`, 'err'); }
  }, [loadQueue]);

  const measured = roster.filter(m => m.measured !== false).length;
  // #1797(1): `control.state` is the operator-armed intent ("running" only
  // after Start is pressed — SAFE BY DEFAULT, bench/control.py) — it says
  // nothing about whether the `hal0-bench-worker` systemd poller is even
  // alive. The badge collapsed both into one word, so an armed-off-but-alive
  // worker rendered "worker: stopped" indistinguishably from a dead unit,
  // which is what the validator read as contradicting `systemctl
  // is-active`. GET /queue already returns `updated` — the worker's own
  // heartbeat (bench/cli.py cmd_worker writes it every poll tick, alive or
  // idle) — so use its recency as the real liveness signal instead of
  // inferring it from the armed state.
  const workerState = queue?.control?.state || 'stopped';
  const workerHeartbeatAgeMs = queue?.updated ? Date.now() - Date.parse(queue.updated) : null;
  const workerAlive = workerHeartbeatAgeMs != null && workerHeartbeatAgeMs >= 0 && workerHeartbeatAgeMs < 30_000;
  const workerLabel = workerAlive
    ? (workerState === 'running' ? 'running' : workerState === 'paused' ? 'paused (worker alive)' : 'idle (worker alive)')
    : 'not reporting';
  // #1797(4): `host` is derived from a records.jsonl scan (publish.py
  // _default_host) — on a fresh install with no runs yet it's
  // {gpu: null, mem_gb: null, hal0: null}, which rendered the literal
  // "· GB · hal0 v" with both figures empty. Render only the segments that
  // have a value, and fall back to the live running version (same
  // hal0.__version__ GET /api/health serves) when the store hasn't
  // recorded one yet.
  const { data: updateState } = useUpdateState();
  const hal0Version = host?.hal0 || updateState?.hal0?.current || null;
  const headerBits = [
    host?.gpu || null,
    host?.mem_gb != null ? `${host.mem_gb} GB` : null,
    hal0Version ? `hal0 v${hal0Version}` : null,
  ].filter(Boolean);

  return (
    <div className="view" data-testid="benchmarks-view">
      <div className="vh">
        <span className="vh-eye mono">Performance</span>
        <h1>Benchmarks</h1>
        <span className="vh-spacer" />
        {headerBits.length > 0 && (
          <span style={{ fontFamily: mono, fontSize: 11, color: 'var(--fg-4)' }}>
            {headerBits.join(' · ')}
          </span>
        )}
        <button className="btn ghost sm" onClick={loadRoster}>Refresh</button>
      </div>

      {/* ── Tab bar (matches slot-tabs pattern) ── */}
      <div className="slot-tabs" role="tablist" style={{ marginBottom: 0 }} ref={revealActiveTab}>
        {([
          ['roster', 'Roster', `${measured}/${roster.length}`],
          ['runs', 'Runs', null],
          ['evals', 'Evals', null],
          ['queue', 'Run Queue', queue ? String(queue.items?.length ?? 0) : queueErr ? '!' : '…'],
        ] as [typeof tab, string, string | null][]).map(([id, label, ct]) => (
          <button
            key={id}
            role="tab"
            aria-selected={tab === id}
            className={'slot-tab' + (tab === id ? ' on' : '')}
            onClick={() => setTab(id)}
          >
            <span>{label}</span>
            {ct != null && <span className="slot-tab-ct num">{ct}</span>}
            {id === 'queue' && (
              <span title={`worker: ${workerLabel}`} style={{
                width: 7, height: 7, borderRadius: '50%',
                background: workerState === 'running' ? 'var(--ok)'
                  : workerState === 'paused' ? 'var(--warn)'
                  : workerAlive ? 'var(--fg-4)' : 'var(--fg-5)',
              }} />
            )}
          </button>
        ))}
      </div>

      <div style={{ marginTop: 18 }}>
        {tab === 'roster' && (
          <RosterTab roster={roster} loading={rosterLoading} error={rosterErr} onQueue={enqueueBench} regressions={regressions} />
        )}
        {tab === 'runs' && <RunsTab regressions={regressions} />}
        {tab === 'evals' && <EvalsTab />}
        {tab === 'queue' && (
          <QueueTab queue={queue} queueError={queueErr} roster={roster} refresh={loadQueue} onQueueModel={enqueueBench} />
        )}
      </div>
    </div>
  );
};

/* ── Roster tab ── */

function RosterTab({ roster, loading, error, onQueue, regressions }: {
  roster: RosterModel[]; loading: boolean; error: string | null;
  onQueue: (id: string, opt: BenchOption) => void;
  regressions: RegressionFlag[];
}) {
  const [expanded, setExpanded] = useState<string | null>(null);
  const [detailCache, setDetailCache] = useState<Record<string, { cells: CellRow[]; points: HistoryPoint[]; runs: RunSummary[] }>>({});
  const [sortKey, setSortKey] = useState<string | null>(null);
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc');

  const onSortClick = useCallback((key: string) => {
    if (sortKey === key) {
      setSortDir(d => (d === 'asc' ? 'desc' : 'asc'));
    } else {
      setSortKey(key);
      setSortDir('asc');
    }
  }, [sortKey]);

  const toggleExpand = useCallback(async (id: string) => {
    if (expanded === id) { setExpanded(null); return; }
    setExpanded(id);
    if (detailCache[id]) return;
    const q = encodeURIComponent(id);
    const [cellsR, histR, runsR] = await Promise.all([
      apiGet<{ cells: CellRow[] }>(`/api/benchmarks/cells?model=${q}`).catch(() => ({ cells: [] })),
      apiGet<{ points: HistoryPoint[] }>(`/api/benchmarks/history?model=${q}`).catch(() => ({ points: [] })),
      // Fetch the model's FULL run history: the trend sparkline needs every
      // sweep (a limit-5 fetch fed it ~2.5 sweeps — each sweep is a pp row
      // AND a tg row — which silently truncated the graph). The displayed
      // run list caps itself to the latest 5 sweeps client-side.
      apiGet<{ runs: RunSummary[] }>(`/api/benchmarks/runs?model=${q}&limit=200`).catch(() => ({ runs: [] })),
    ]);
    setDetailCache(prev => ({
      ...prev,
      [id]: { cells: cellsR.cells || [], points: histR.points || [], runs: runsR.runs || [] },
    }));
  }, [expanded, detailCache]);

  if (loading) return <div style={{ color: 'var(--fg-3)' }}>Loading benchmarks&hellip;</div>;
  if (error) return <div style={{ color: 'var(--warn)' }}>Error: {error}</div>;

  const regByModel = new Map<string, RegressionFlag[]>();
  for (const f of regressions) {
    if (!regByModel.has(f.model_id)) regByModel.set(f.model_id, []);
    regByModel.get(f.model_id)!.push(f);
  }

  // Sortable roster columns — "Click any header to sort" (bucket legend
  // wording). Null/undefined values always sort to the bottom regardless of
  // direction so an empty column doesn't dominate either end.
  const ROSTER_COLUMNS: { key: string; label: string; align: 'left' | 'right'; get: (m: RosterModel) => string | number | null }[] = [
    { key: 'model', label: 'model', align: 'left', get: m => (m.name || cleanName(m.id)).toLowerCase() },
    { key: 'decode', label: 'decode', align: 'right', get: m => m.decode_ts },
    { key: 'prefill', label: 'prefill', align: 'right', get: m => m.prefill_ts },
    { key: 'acc', label: 'acc', align: 'right', get: m => m.accept },
    { key: 'caps', label: 'caps', align: 'left', get: m => (m.caps || []).length },
    { key: 'spec_kv', label: 'spec / kv', align: 'left', get: m => [m.spec, m.kv].filter(Boolean).join(' / ') || null },
    { key: 'size', label: 'size', align: 'right', get: m => m.size_gb },
    { key: 'last_run', label: 'last run', align: 'right', get: m => m.last_run || null },
    { key: 'runs', label: 'runs', align: 'right', get: m => m.runs ?? 0 },
  ];

  const sortedRoster = (() => {
    if (!sortKey) return roster;
    const col = ROSTER_COLUMNS.find(c => c.key === sortKey);
    if (!col) return roster;
    const dirMul = sortDir === 'asc' ? 1 : -1;
    return [...roster].sort((a, b) => {
      const av = col.get(a), bv = col.get(b);
      if (av == null && bv == null) return 0;
      if (av == null) return 1; // nulls last, always
      if (bv == null) return -1;
      if (typeof av === 'string' || typeof bv === 'string') {
        return dirMul * String(av).localeCompare(String(bv));
      }
      return dirMul * (av < bv ? -1 : av > bv ? 1 : 0);
    });
  })();

  return (
    <>
    <BucketLegend />
    <div className="bench-scroll">
    <table style={{ borderCollapse: 'separate', borderSpacing: 0, width: '100%', fontFamily: mono, fontSize: 12 }}>
      <colgroup>
        <col />
        <col style={{ width: '5.5rem' }} />
        <col style={{ width: '5.5rem' }} />
        <col style={{ width: '3.4rem' }} />
        <col style={{ width: '5rem' }} />
        <col style={{ width: '5.5rem' }} />
        <col style={{ width: '4rem' }} />
        <col style={{ width: '5.6rem' }} />
        <col style={{ width: '3.2rem' }} />
        <col style={{ width: '4.2rem' }} />
      </colgroup>
      <thead>
        <tr>
          {ROSTER_COLUMNS.map(col => {
            const active = sortKey === col.key;
            return (
              <th
                key={col.key}
                style={{ ...thStyle(col.align), cursor: 'pointer', userSelect: 'none', color: active ? 'var(--fg-2)' : thStyle(col.align).color }}
                onClick={() => onSortClick(col.key)}
                title={`sort by ${col.label}`}
                aria-sort={active ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none'}
              >
                {col.label}
                <span style={{ display: 'inline-block', width: '0.9em', marginLeft: 3, color: active ? 'var(--accent)' : 'var(--fg-5)' }}>
                  {active ? (sortDir === 'asc' ? '▲' : '▼') : ''}
                </span>
              </th>
            );
          })}
          <th style={thStyle('right')} />
        </tr>
      </thead>
      <tbody>
        {sortedRoster.map(m => (
          <ModelRow
            key={m.id}
            model={m}
            expanded={expanded === m.id}
            onToggle={() => toggleExpand(m.id)}
            onQueue={opt => onQueue(m.id, opt)}
            detail={detailCache[m.id]}
            flags={regByModel.get(m.id)}
          />
        ))}
      </tbody>
    </table>
    </div>
    </>
  );
}

function ModelRow({ model: m, expanded, onToggle, onQueue, detail, flags }: {
  model: RosterModel;
  expanded: boolean;
  onToggle: () => void;
  onQueue: (opt: BenchOption) => void;
  detail?: { cells: CellRow[]; points: HistoryPoint[]; runs: RunSummary[] };
  flags?: RegressionFlag[];
}) {
  const specKv = [m.spec, m.kv].filter(Boolean).join(' / ') || '—';
  const worstFlag = flags && flags.length
    ? flags.reduce((worst, f) => f.delta_pct < worst.delta_pct ? f : worst, flags[0])
    : null;
  return (
    <>
      <tr
        onClick={onToggle}
        data-testid={`bench-model-row-${m.id}`}
        style={{ cursor: 'pointer', background: expanded ? 'var(--bg-2)' : undefined, opacity: m.measured === false ? 0.55 : 1 }}
      >
        <td style={cellTd}>
          <span style={{
            display: 'inline-block', width: '0.7rem', color: expanded ? 'var(--accent)' : 'var(--fg-4)',
            transition: 'transform 0.15s', transform: expanded ? 'rotate(90deg)' : undefined,
          }}>{'▸'}</span>
          {' '}
          <span style={{ fontFamily: mono, fontSize: 12, color: 'var(--fg)' }}>{m.name || cleanName(m.id)}</span>
          {m.hf_repo && (
            <a
              href={`https://huggingface.co/${m.hf_repo}`}
              target="_blank" rel="noopener noreferrer"
              onClick={e => e.stopPropagation()}
              style={{ fontFamily: mono, fontSize: 9.5, color: 'var(--fg-4)', textDecoration: 'none', marginLeft: 8 }}
            >
              {m.hf_repo} {'↗'}
            </a>
          )}
          {m.measured === false && (
            <span style={{ ...chipStyle, marginLeft: 8, fontSize: 9, color: 'var(--fg-4)' }}>unmeasured</span>
          )}
          {worstFlag && (
            <span
              title={`flagged runs: ${[...new Set(flags!.flatMap(f => f.run_ids))].join(', ')}`}
              style={{ ...chipStyle, marginLeft: 8, fontSize: 9, color: 'var(--err)', borderColor: 'var(--err)' }}
            >
              {'▼'} {Math.abs(worstFlag.delta_pct).toFixed(1)}%
            </span>
          )}
        </td>
        <td style={numTd}><DecodeMeter v={m.decode_ts} /></td>
        <td style={numTd}><Num v={m.prefill_ts} unit=" t/s" /></td>
        <td style={numTd}>
          {m.accept != null
            ? <span style={{ fontFamily: mono, fontVariantNumeric: 'tabular-nums' as any }}>{Math.round(m.accept * 100)}<span style={{ fontSize: 9, color: 'var(--fg-4)', marginLeft: 2 }}>%</span></span>
            : <Dash />}
        </td>
        <td style={cellTd}><CapIcons caps={m.caps} /></td>
        <td style={{ ...cellTd, fontSize: 11, color: 'var(--fg-3)' }}>{specKv}</td>
        <td style={numTd}>{m.size_gb != null ? `${fmt(m.size_gb)} GB` : <Dash />}</td>
        <td style={{ ...numTd, fontSize: 11, color: 'var(--fg-4)' }}>{m.last_run || '—'}</td>
        <td style={numTd}>{m.runs || 0}</td>
        <td style={{ ...cellTd, textAlign: 'right' }}>
          <QueueMenu onPick={onQueue} />
        </td>
      </tr>
      {expanded && (
        <tr>
          <td colSpan={10} style={{ padding: 0, borderBottom: '1px solid var(--line)', background: 'var(--bg-1)' }}>
            <div style={{ padding: '0.9rem 1.1rem 1.1rem' }}>
              {detail
                ? <ModelDetail model={m} detail={detail} />
                : <div style={{ color: 'var(--fg-4)', fontStyle: 'italic' }}>loading&hellip;</div>}
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

// Known lanes, canonical display order; anything else present sorts after,
// alphabetically, so an unexpected lane still shows up rather than vanishing.
const KNOWN_LANE_ORDER = ['rocm', 'vulkan_radv'];

// Lane identity is colour EVERYWHERE (laneColor()) plus, so colour is never
// the only signal, a fixed marker shape per lane on every data point —
// including lone points. Metric identity (decode vs prefill) is line dash,
// handled per-call by Sparkline/CompareSparkline, not here.
const LANE_MARKER: Record<string, 'circle' | 'square' | 'triangle'> = {
  rocm: 'circle',
  vulkan_radv: 'square',
};
const laneMarkerFor = (lane: string): 'circle' | 'square' | 'triangle' => LANE_MARKER[lane] || 'triangle';

function Marker({ shape, cx, cy, r, fill, stroke, title, lane, metric }: {
  shape: 'circle' | 'square' | 'triangle'; cx: number; cy: number; r: number;
  fill: string; stroke?: string; title?: string; lane?: string; metric?: 'decode' | 'prefill';
}) {
  const common = { 'data-lane': lane, 'data-metric': metric } as Record<string, string | undefined>;
  if (shape === 'square') {
    return <rect {...common} x={cx - r} y={cy - r} width={r * 2} height={r * 2} fill={fill} stroke={stroke} strokeWidth={stroke ? 1.2 : undefined}>{title && <title>{title}</title>}</rect>;
  }
  if (shape === 'triangle') {
    const pts = `${cx},${cy - r * 1.3} ${cx - r * 1.15},${cy + r} ${cx + r * 1.15},${cy + r}`;
    return <polygon {...common} points={pts} fill={fill} stroke={stroke} strokeWidth={stroke ? 1.2 : undefined}>{title && <title>{title}</title>}</polygon>;
  }
  return <circle {...common} cx={cx} cy={cy} r={r} fill={fill} stroke={stroke} strokeWidth={stroke ? 1.2 : undefined}>{title && <title>{title}</title>}</circle>;
}

// One (x, y) mapper + scale for one metric across ALL lanes combined — every
// lane's line for that metric is directly comparable on the same axis, but
// decode and prefill NEVER share a scale (prefill runs 10-100x decode's
// magnitude; sparklines are shape-readers, the numbers live in the cards).
function metricScale(allVals: number[], H: number, pad: number) {
  if (!allVals.length) return null;
  const min = Math.min(...allVals), max = Math.max(...allVals), span = max - min || 1;
  return { min, max, y: (v: number) => H - pad - ((v - min) / span) * (H - 2 * pad) };
}

// Compare-mode sparkline: decode (solid) + prefill (dashed) per lane, both in
// that lane's colour, each series keeping its own x-scale (its own point
// count — series are never pooled into one array).
function CompareSparkline({ series }: { series: { lane: string; points: HistoryPoint[] }[] }) {
  const W = 260, H = 54, pad = 6;
  const prepared = series.map(s => ({
    lane: s.lane,
    n: s.points.length,
    decode: s.points.map((p, i) => ({ i, v: p.decode_ts_med })).filter(p => typeof p.v === 'number') as { i: number; v: number }[],
    prefill: s.points.map((p, i) => ({ i, v: p.prefill_ts_med })).filter(p => typeof p.v === 'number') as { i: number; v: number }[],
  }));
  const decodeScale = metricScale(prepared.flatMap(s => s.decode.map(p => p.v)), H, pad);
  const prefillScale = metricScale(prepared.flatMap(s => s.prefill.map(p => p.v)), H, pad);
  if (!decodeScale && !prefillScale) {
    return (
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" height={H} data-testid="bench-compare-sparkline">
        <text x={W / 2} y={H / 2 + 3} textAnchor="middle" fill="var(--fg-4)" fontSize={9}>no series yet</text>
      </svg>
    );
  }

  function renderMetric(
    lane: string, pts: { i: number; v: number }[], n: number, scale: NonNullable<ReturnType<typeof metricScale>>,
    metric: 'decode' | 'prefill',
  ) {
    if (!pts.length) return null;
    const x = (i: number) => pad + (n === 1 ? (W - 2 * pad) / 2 : (i * (W - 2 * pad)) / (n - 1));
    const shape = laneMarkerFor(lane);
    const color = laneColor(lane);
    const dashed = metric === 'prefill';
    if (pts.length === 1) {
      // One sweep: plot its marker on the shared-per-metric y-scale. Decode
      // is filled, prefill is hollow (a dashed LINE has no point analogue,
      // so the fill state carries the metric signal for a lone point).
      return (
        <Marker
          key={metric} lane={lane} metric={metric} shape={shape}
          cx={x(pts[0].i)} cy={scale.y(pts[0].v)} r={2.4}
          fill={dashed ? 'none' : color} stroke={dashed ? color : undefined}
          title={`${laneLabel(lane)} ${metric} ${fmt(pts[0].v)} t/s`}
        />
      );
    }
    const dipIdx = metric === 'decode' ? pts.findIndex((p, k) => k > 0 && p.v < pts[k - 1].v * 0.9) : -1;
    const path = pts.map((p, k) => `${k ? 'L' : 'M'}${x(p.i).toFixed(1)},${scale.y(p.v).toFixed(1)}`).join(' ');
    const baseColor = dipIdx > -1 ? 'var(--warn)' : color;
    return (
      <g data-lane={lane} data-metric={metric}>
        <path data-lane={lane} data-metric={metric} d={path} fill="none" stroke={baseColor} strokeWidth={1.5} strokeDasharray={dashed ? '4 3' : undefined} opacity={dashed ? 0.75 : 1} />
        {metric === 'decode' && pts.map((p, k) => (
          <Marker
            key={k} lane={lane} metric={metric} shape={shape}
            cx={x(p.i)} cy={scale.y(p.v)} r={k === dipIdx ? 2.6 : 1.7}
            fill={k === dipIdx ? 'var(--warn)' : color}
            title={`${laneLabel(lane)} ${fmt(p.v)} t/s${k === dipIdx ? ' — regression dip' : ''}`}
          />
        ))}
      </g>
    );
  }

  return (
    <svg viewBox={`0 0 ${W} ${H}`} width="100%" height={H} data-testid="bench-compare-sparkline">
      {prepared.map(s => (
        <g key={s.lane}>
          {prefillScale && renderMetric(s.lane, s.prefill, s.n, prefillScale, 'prefill')}
          {decodeScale && renderMetric(s.lane, s.decode, s.n, decodeScale, 'decode')}
        </g>
      ))}
      {decodeScale && <text x={pad} y={10} fill="var(--fg-4)" fontSize={8}>{fmt(decodeScale.max)}</text>}
      {decodeScale && <text x={pad} y={H - 1} fill="var(--fg-4)" fontSize={8}>{fmt(decodeScale.min)}</text>}
    </svg>
  );
}

// The one cell that represents "this lane's current number": config==='default',
// highest depth if more than one is measured. Everything lane-scoped (stat
// cards, per-lane history fetch) is derived from this single cell so a
// variant sweep never leaks into the headline figures.
function pickDefaultCell(lane: string, cells: CellRow[]): CellRow | undefined {
  const candidates = cells.filter(c => c.lane === lane && (c.record?.config || c.config || 'default') === 'default');
  if (!candidates.length) return undefined;
  return [...candidates].sort((a, b) => (b.depth || 0) - (a.depth || 0))[0];
}

function laneSummary(lane: string, cells: CellRow[]) {
  const c = pickDefaultCell(lane, cells);
  const sum = c?.record?.summary || {};
  return {
    cellKey: c?.cell_key,
    depth: c?.depth ?? null,
    decode: c?.decode_ts_med ?? sum.decode_ts_med ?? null,
    prefill: sum.prefill_ts_med ?? null,
    accept: sum.accept_med != null ? Math.round(sum.accept_med * 100) : null,
    ttftP50: sum.ttft_ms_p50 ?? null,
    stddev: sum.decode_ts_stddev ?? null,
    reps: c?.record?.reps?.length ?? null,
  };
}

function LaneDot({ lane }: { lane: string }) {
  return <span aria-hidden="true" style={{ display: 'inline-block', width: 7, height: 7, borderRadius: '50%', background: laneColor(lane) }} />;
}

// A single legend entry: a solid or dashed line swatch in the lane's colour,
// labelled with the lane (dashed = prefill; solid = decode). One swatch per
// visible series — never colour alone (the dash pattern is the metric signal).
function MetricLegendSwatch({ lane, dashed, title }: { lane: string; dashed: boolean; title?: string }) {
  return (
    <span title={title} data-lane={lane} data-metric={dashed ? 'prefill' : 'decode'} style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
      <svg width={16} height={8} aria-hidden="true">
        <line x1={0} y1={4} x2={16} y2={4} stroke={laneColor(lane)} strokeWidth={1.5} strokeDasharray={dashed ? '4 3' : undefined} />
      </svg>
      {laneLabel(lane)}{dashed ? ' pf' : ''}
    </span>
  );
}

// The roster tab's one failure signal: the lane's current number is stale
// because its most recent attempt didn't succeed.
function LastAttemptBadge({ run }: { run: RunSummary }) {
  return (
    <span
      title={`${run.outcome} · ${run.run_id}`}
      style={{
        fontSize: 9, padding: '0.05rem 0.4rem', borderRadius: '0.3rem',
        border: '1px solid var(--err)', color: 'var(--err)', whiteSpace: 'nowrap',
      }}
    >
      last attempt failed {runDate(run.run_id)}
    </span>
  );
}

type RunGroup = { lane: string; depth: number | null; config: string; t: number; runs: RunSummary[] };

// The accordion's trend, built from the model-scoped RUNS list (never
// /history?cell_key=): a cell_key is a content-addressed identity, so a
// provenance bump (engine build/image) between two sweeps forks the key and
// each sweep becomes its own one-point "history" — that's the bug this
// fixes. A sweep (one group in `allGroups`, already clustered within 2
// minutes by lane|depth|config) contributes one point when it has an ok tg
// run at the accordion's active depth/config; `total` counts every sweep for
// the lane regardless of dims/outcome, so the caption can say exactly how
// many were dropped and stay honest about it.
function sweepSeries(lane: string, targetDepth: number | null, allGroups: RunGroup[]) {
  const laneGroups = allGroups.filter(g => g.lane === lane);
  const total = laneGroups.length;
  const dimsMatched = laneGroups.filter(g => g.config === 'default' && (targetDepth == null || g.depth === targetDepth));
  const ascending = [...dimsMatched].sort((a, b) => a.t - b.t);
  const points: HistoryPoint[] = [];
  for (const g of ascending) {
    const okRun = g.runs.find(r => r.kind === 'tg' && r.outcome === 'ok' && r.decode_ts_med != null);
    if (okRun) points.push({ ts: okRun.run_id, decode_ts_med: okRun.decode_ts_med, prefill_ts_med: okRun.prefill_ts_med });
  }
  return { points, total, plotted: points.length, excluded: total - points.length };
}

function ModelDetail({ model: m, detail }: {
  model: RosterModel;
  detail: { cells: CellRow[]; points: HistoryPoint[]; runs: RunSummary[] };
}) {
  const { cells, points, runs } = detail;

  // Lanes with actual data for this model — segments with zero runs are
  // never shown (no empty segments in the control).
  const lanesPresentSet = new Set<string>();
  for (const c of cells) if (c.lane) lanesPresentSet.add(c.lane);
  for (const r of runs) if (r.lane) lanesPresentSet.add(r.lane);
  const lanesPresent = [
    ...KNOWN_LANE_ORDER.filter(l => lanesPresentSet.has(l)),
    ...[...lanesPresentSet].filter(l => !KNOWN_LANE_ORDER.includes(l)).sort(),
  ];

  // Default: Compare when both lanes have runs, else the single lane that
  // does. No lane data at all (unmeasured model) => no control, no scoping.
  const [mode, setMode] = useState<string>(() => (lanesPresent.length >= 2 ? 'compare' : (lanesPresent[0] || '')));

  // matrix: one card per (lane, depth, config), scoped to the active lane
  // outside Compare mode.
  const matrixAll = (() => {
    const groups = new Map<string, { lane: string; depth: number; config: string; decode: number | null; prefill: number | null }>();
    for (const c of cells) {
      const cfg = c.record?.config || 'default';
      const key = `${c.lane}|${c.depth}|${cfg}`;
      let g = groups.get(key);
      if (!g) { g = { lane: c.lane, depth: c.depth, config: cfg, decode: null, prefill: null }; groups.set(key, g); }
      const sum = c.record?.summary || {};
      if (g.decode == null) g.decode = c.decode_ts_med ?? sum.decode_ts_med ?? null;
      if (g.prefill == null) g.prefill = sum.prefill_ts_med ?? null;
    }
    return [...groups.values()].filter(g => g.decode != null || g.prefill != null)
      .sort((a, b) => String(a.lane).localeCompare(String(b.lane)) || (a.depth - b.depth));
  })();
  const matrix = mode === 'compare' || !mode ? matrixAll : matrixAll.filter(g => g.lane === mode);

  // group OK runs by (lane, depth, config), clustered within 2 minutes.
  // Failed runs live on the Runs tab only — the roster accordion (run list,
  // sweep counts, trend series) is ok-only: a sweep that never succeeded
  // isn't a data point to plot or a row to show here, it's a failure to
  // look up in the failure log.
  const runGroupsAll = (() => {
    // Group over the FULL history: the trend sparkline consumes these
    // groups, and capping here silently truncated the graph. The rendered
    // run list applies its own latest-5 cap below.
    const byLD = new Map<string, RunSummary[]>();
    for (const r of runs) {
      if (r.outcome !== 'ok') continue;
      const k = `${r.lane}|${r.depth}|${r.config || 'default'}`;
      if (!byLD.has(k)) byLD.set(k, []);
      byLD.get(k)!.push(r);
    }
    const groups: { lane: string; depth: number | null; config: string; t: number; runs: RunSummary[] }[] = [];
    for (const list of byLD.values()) {
      list.sort((a, b) => String(a.run_id).localeCompare(String(b.run_id)));
      let cur: typeof groups[0] | null = null;
      for (const r of list) {
        const t = Date.parse((r.run_id || '').slice(0, 20)) || 0;
        if (cur && Math.abs(t - cur.t) <= 120000) { cur.runs.push(r); cur.t = t; }
        else { cur = { lane: r.lane, depth: r.depth, config: r.config || 'default', t, runs: [r] }; groups.push(cur); }
      }
    }
    groups.sort((a, b) => b.t - a.t);
    return groups;
  })();
  // Interleaved chronological order is kept in Compare; a single-lane
  // segment filters down to that lane. Only the DISPLAYED list caps at the
  // latest 5 sweeps — the sparklines above read the uncapped groups.
  const runGroups = (mode === 'compare' || !mode ? runGroupsAll : runGroupsAll.filter(g => g.lane === mode)).slice(0, 5);

  const laneStats = Object.fromEntries(lanesPresent.map(lane => [lane, laneSummary(lane, cells)]));

  // The one failure signal the roster carries: if a lane's MOST RECENT
  // attempt (looking at the raw, unfiltered runs — not the ok-only groups
  // above) didn't succeed, the lane's current numbers are stale-because-
  // broken. Hiding that would misrepresent health, so it gets a small badge
  // on the lane's headline card — the only place "failed" appears on the
  // roster tab.
  const lastAttemptFailed: Record<string, RunSummary | null> = (() => {
    const newestByLane: Record<string, RunSummary> = {};
    for (const r of runs) {
      if (!r.lane) continue;
      const prev = newestByLane[r.lane];
      if (!prev || String(r.run_id) > String(prev.run_id)) newestByLane[r.lane] = r;
    }
    const out: Record<string, RunSummary | null> = {};
    for (const lane of lanesPresent) {
      const newest = newestByLane[lane];
      out[lane] = newest && newest.outcome !== 'ok' ? newest : null;
    }
    return out;
  })();

  return (
    <div>
      {lanesPresent.length >= 2 && (
        <div className="mtp-seg" style={{ marginBottom: '0.8rem' }} title="scope this panel to one lane, or compare both">
          {lanesPresent.map(lane => (
            <button key={lane} className={'mtp-seg-btn' + (mode === lane ? ' on' : '')} onClick={() => setMode(lane)}>
              {laneLabel(lane)}
            </button>
          ))}
          <button className={'mtp-seg-btn' + (mode === 'compare' ? ' on' : '')} onClick={() => setMode('compare')}>
            Compare
          </button>
        </div>
      )}

      <div style={{ display: 'grid', gap: '1rem', gridTemplateColumns: '1.1fr 1fr' }}>
        <div>
          <h4 style={h4Style}>current summary</h4>

          {mode === 'compare' ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>
              {([
                ['decode', 'decode', 't/s'],
                ['prefill', 'prefill', 't/s'],
                ['accept', 'accept', '%'],
                ['ttft p50', 'ttftP50', 'ms'],
              ] as [string, keyof ReturnType<typeof laneSummary>, string][]).map(([label, key]) => {
                const baseLane = lanesPresent[0];
                const baseVal = laneStats[baseLane]?.[key] as number | null;
                return (
                  <div key={label} style={{ border: '1px solid var(--line)', borderRadius: '0.4rem', padding: '0.4rem 0.6rem', background: 'var(--bg-2)' }}>
                    <div style={{ fontFamily: mono, fontSize: 8.5, letterSpacing: '0.06em', textTransform: 'uppercase', color: 'var(--fg-4)', marginBottom: 4 }}>{label}</div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.6rem' }}>
                      {lanesPresent.map((lane, i) => {
                        const val = laneStats[lane]?.[key] as number | null;
                        const delta = i > 0 && baseVal != null && val != null && baseVal !== 0 ? ((val - baseVal) / baseVal) * 100 : null;
                        const failedRun = label === 'decode' ? lastAttemptFailed[lane] : null;
                        return (
                          <div key={lane} style={{ display: 'flex', alignItems: 'center', gap: 5, fontFamily: mono, fontSize: 12 }}>
                            <LaneDot lane={lane} />
                            <span style={{ color: 'var(--fg-4)', fontSize: 9 }}>{laneLabel(lane)}</span>
                            <span style={{ fontVariantNumeric: 'tabular-nums' as any }}>{val != null ? `${fmt(val)}${unit(label)}` : '—'}</span>
                            {delta != null && (
                              <span style={{ fontSize: 9.5, color: delta < 0 ? 'var(--err)' : delta > 0 ? 'var(--ok)' : 'var(--fg-4)' }}>
                                {delta >= 0 ? '+' : ''}{delta.toFixed(1)}%
                              </span>
                            )}
                            {failedRun && <LastAttemptBadge run={failedRun} />}
                          </div>
                        );
                      })}
                    </div>
                  </div>
                );
              })}
              {m.size_gb != null && (
                <div style={{ fontFamily: mono, fontSize: 10.5, color: 'var(--fg-4)' }}>size {fmt(m.size_gb)} GB</div>
              )}
            </div>
          ) : (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem' }}>
              {([
                ['decode', laneStats[mode]?.decode, 't/s'],
                ['prefill', laneStats[mode]?.prefill, 't/s'],
                ['accept', laneStats[mode]?.accept, '%'],
                ['ttft p50', laneStats[mode]?.ttftP50, 'ms'],
                ['stddev', laneStats[mode]?.stddev, ''],
                ['size', m.size_gb, 'GB'],
                ['reps', laneStats[mode]?.reps, ''],
              ] as [string, number | null | undefined, string][]).map(([label, val, u], i) => (
                <div key={label} style={{
                  border: '1px solid var(--line)', borderRadius: '0.4rem', padding: '0.4rem 0.6rem',
                  background: 'var(--bg-2)', minWidth: 92,
                }}>
                  <div style={{
                    fontFamily: mono, fontSize: 15, color: i === 0 && mode ? laneColor(mode) : 'var(--fg)',
                    fontVariantNumeric: 'tabular-nums' as any,
                  }}>
                    {val != null ? fmt(val) + (u ? ` ${u}` : '') : '—'}
                  </div>
                  <div style={{ fontFamily: mono, fontSize: 8.5, letterSpacing: '0.06em', textTransform: 'uppercase', color: 'var(--fg-4)', marginTop: 2 }}>
                    {label}
                  </div>
                  {i === 0 && lastAttemptFailed[mode] && (
                    <div style={{ marginTop: 4 }}><LastAttemptBadge run={lastAttemptFailed[mode]!} /></div>
                  )}
                </div>
              ))}
            </div>
          )}

          <h4 style={{ ...h4Style, margin: '1rem 0 0.5rem' }}>lane &times; depth &times; config</h4>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.35rem' }}>
            {matrix.length ? matrix.map((g, i) => (
              <div key={i} style={{ border: '1px solid var(--line)', borderRadius: '0.35rem', padding: '0.35rem 0.5rem', background: 'var(--bg-2)', minWidth: 96 }}>
                <div style={{ fontFamily: mono, fontSize: 8.5, textTransform: 'uppercase', letterSpacing: '0.05em', color: 'var(--fg-4)', marginBottom: 2 }}>
                  <span style={{ ...chipStyle, fontSize: 9, padding: '0.08rem 0.4rem', color: laneColor(g.lane), background: 'transparent' }}>
                    {laneLabel(g.lane)}
                  </span>
                  {' '}d{g.depth}
                  {g.config !== 'default' && <span style={{ color: 'var(--accent)' }}>{` · ${g.config}`}</span>}
                </div>
                <div style={{ fontFamily: mono, fontSize: 13, color: 'var(--fg-2)' }}>
                  <DecodeMeter v={g.decode} />
                </div>
                {g.prefill != null && (
                  <div style={{ fontFamily: mono, fontSize: 11, color: 'var(--fg-4)' }}>{fmt(g.prefill)} t/s pf</div>
                )}
              </div>
            )) : <div style={{ color: 'var(--fg-4)', fontStyle: 'italic' }}>no measured cells for this model.</div>}
          </div>
        </div>

        <div>
          <h4 style={h4Style}>{mode === 'compare' ? 'decode history · compare' : 'throughput history'}</h4>
          <div style={{ border: '1px solid var(--line)', borderRadius: '0.4rem', padding: '0.5rem 0.6rem', background: 'var(--bg-2)' }}>
            {mode === 'compare' ? (
              <>
                <CompareSparkline series={lanesPresent.map(lane => ({ lane, points: sweepSeries(lane, laneStats[lane]?.depth ?? null, runGroupsAll).points }))} />
                {/* Simple legend only — one swatch per visible series (solid
                    decode / dashed prefill, per lane). The honest sweep
                    counts (why fewer points than the run list below implies)
                    live in the title tooltip, one hover away, not inline. */}
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.7rem', fontSize: 10, color: 'var(--fg-4)', marginTop: '0.3rem' }}>
                  {lanesPresent.map(lane => {
                    const s = sweepSeries(lane, laneStats[lane]?.depth ?? null, runGroupsAll);
                    const hasPrefill = s.points.some(p => typeof p.prefill_ts_med === 'number');
                    const tip = `${laneLabel(lane)}: ${s.total} sweep${s.total === 1 ? '' : 's'} · ${s.plotted} plotted`
                      + (s.excluded > 0 ? ` (${s.excluded} other-config)` : '');
                    return (
                      <React.Fragment key={lane}>
                        <MetricLegendSwatch lane={lane} dashed={false} title={tip} />
                        {hasPrefill && <MetricLegendSwatch lane={lane} dashed={true} title={tip} />}
                      </React.Fragment>
                    );
                  })}
                </div>
              </>
            ) : mode ? (
              <>
                {(() => {
                  const s = sweepSeries(mode, laneStats[mode]?.depth ?? null, runGroupsAll);
                  const hasPrefill = s.points.some(p => typeof p.prefill_ts_med === 'number');
                  const tip = `${laneLabel(mode)}: ${s.total} sweep${s.total === 1 ? '' : 's'} · ${s.plotted} plotted`
                    + (s.excluded > 0 ? ` (${s.excluded} other-config)` : '');
                  return (
                    <>
                      <Sparkline points={s.points} lane={mode} />
                      {/* Simple legend only — see the Compare branch's comment above. */}
                      <div title={tip} style={{ display: 'inline-flex', alignItems: 'center', gap: 10, fontSize: 10, color: 'var(--fg-4)', marginTop: '0.25rem' }}>
                        <MetricLegendSwatch lane={mode} dashed={false} />
                        {hasPrefill && <MetricLegendSwatch lane={mode} dashed={true} />}
                      </div>
                    </>
                  );
                })()}
              </>
            ) : (
              <>
                <Sparkline points={points} />
                <div style={{ fontSize: 10, color: 'var(--fg-4)', marginTop: '0.25rem' }}>no lane data yet &middot; {points.length} pt{points.length === 1 ? '' : 's'} pooled</div>
              </>
            )}
          </div>

          <h4 style={{ ...h4Style, margin: '1rem 0 0.5rem' }}>runs — {runGroups.length} sweep{runGroups.length === 1 ? '' : 's'}</h4>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.3rem' }}>
            {runGroups.length ? runGroups.map((g, i) => {
              const kinds = [...new Set(g.runs.map(r => r.kind))].join('+');
              const reps = Math.max(0, ...g.runs.map(r => r.reps || 0));
              const outcomes = g.runs.map(r => r.outcome);
              const worst = outcomes.every(o => o === 'ok') ? 'ok'
                : outcomes.some(o => o !== 'ok' && o !== 'skipped-contended') ? 'failed' : 'skipped-contended';
              return (
                <span key={i} style={chipStyle}>
                  {runDate(g.runs[0].run_id)} {runTime(g.runs[0].run_id)}
                  <span style={{ ...chipStyle, fontSize: 9, padding: '0.05rem 0.35rem', color: laneColor(g.lane), background: 'transparent' }}>
                    {laneLabel(g.lane)}
                  </span>
                  d{g.depth} {g.config !== 'default' && <span style={{ color: 'var(--accent)' }}>{g.config}</span>}
                  {kinds} &middot; {reps > 0 ? `${reps} rep${reps === 1 ? '' : 's'}` : `${g.runs.length} rec`}
                  <span title={`outcome: ${[...new Set(outcomes)].join(', ')}`} style={{ color: outcomeColor(worst) }}>{'●'}</span>
                </span>
              );
            }) : <span style={{ color: 'var(--fg-4)', fontStyle: 'italic' }}>no runs recorded{mode && mode !== 'compare' ? ` on ${laneLabel(mode)}` : ''}.</span>}
          </div>
        </div>
      </div>
    </div>
  );
}

function unit(label: string): string {
  return label === 'accept' ? '%' : label === 'ttft p50' ? ' ms' : ' t/s';
}

/* ── Runs tab ── */

function RunsTab({ regressions }: { regressions: RegressionFlag[] }) {
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [filter, setFilter] = useState('');
  // Default to ok — this is the failure log, but a wall of failures on open
  // is noise; the chips (still counted over every outcome) reveal
  // failed/oom/etc on click. "all" resets to null.
  const [outcomeFilter, setOutcomeFilter] = useState<string | null>('ok');
  const [expanded, setExpanded] = useState<string | null>(null);
  const [recordCache, setRecordCache] = useState<Record<string, any>>({});

  const [runsErr, setRunsErr] = useState<string | null>(null);
  const loadRuns = useCallback(() => {
    setLoading(true);
    apiGet<{ runs: RunSummary[] }>('/api/benchmarks/runs?limit=200')
      .then(d => { setRuns(d.runs || []); setRunsErr(null); })
      .catch(e => setRunsErr(errText(e)))
      .finally(() => setLoading(false));
  }, []);
  useEffect(() => { loadRuns(); }, [loadRuns]);

  const toggle = useCallback(async (rid: string) => {
    if (expanded === rid) { setExpanded(null); return; }
    setExpanded(rid);
    if (recordCache[rid]) return;
    try {
      const rec = await apiGet<any>(`/api/benchmarks/runs/${encodeURIComponent(rid)}`);
      setRecordCache(prev => ({ ...prev, [rid]: rec }));
    } catch { /* drawer shows loading state */ }
  }, [expanded, recordCache]);

  if (loading) return <div style={{ color: 'var(--fg-3)' }}>Loading runs&hellip;</div>;
  if (runsErr) return <LoadError what="runs" error={runsErr} onRetry={loadRuns} />;

  const filtered = filter
    ? runs.filter(r => `${r.model} ${r.suite} ${r.lane} ${r.kind} ${r.outcome} ${r.trigger}`.toLowerCase().includes(filter.toLowerCase()))
    : runs;
  const shown = outcomeFilter ? filtered.filter(r => r.outcome === outcomeFilter) : filtered;

  // Tally over the currently-shown (filtered, pre-outcome-filter) rows so the
  // chips reflect what the text filter narrowed to, not the raw /runs page.
  const tally: Record<string, number> = {};
  for (const r of filtered) {
    const o = r.outcome || '?';
    tally[o] = (tally[o] || 0) + 1;
  }

  return (
    <div>
      {regressions.length > 0 && (
        <div style={{
          display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10, padding: '0.5rem 0.7rem',
          border: '1px solid var(--err)', borderRadius: 'var(--rad, 6px)', background: 'var(--bg-2)',
          fontFamily: mono, fontSize: 11, color: 'var(--err)',
        }}>
          {'▼'} {regressions.length} regression{regressions.length === 1 ? '' : 's'} flagged
          <span style={{ color: 'var(--fg-4)' }}>
            &middot; {regressions.map(f => cleanName(f.model_id)).join(', ')}
          </span>
        </div>
      )}
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
        <input
          placeholder="filter by model / suite / lane / outcome / trigger"
          value={filter}
          onChange={e => setFilter(e.target.value)}
          style={{
            fontFamily: mono, fontSize: 11, padding: '5px 9px', width: 320,
            background: 'var(--bg-2)', border: '1px solid var(--line)', borderRadius: 'var(--rad, 6px)', color: 'var(--fg)',
          }}
        />
        <div className="mtp-seg" title="filter by outcome">
          <button
            key="all"
            className={'mtp-seg-btn' + (outcomeFilter === null ? ' on' : '')}
            onClick={() => setOutcomeFilter(null)}
          >
            all {filtered.length}
          </button>
          {Object.entries(tally).map(([o, n]) => (
            <button
              key={o}
              className={'mtp-seg-btn' + (outcomeFilter === o ? ' on' : '')}
              onClick={() => setOutcomeFilter(cur => cur === o ? null : o)}
              title={`filter: outcome = ${o}`}
              style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}
            >
              <span style={{ color: outcomeFilter === o ? 'inherit' : outcomeColor(o) }}>{'●'}</span> {o} {n}
            </button>
          ))}
        </div>
      </div>
      <div className="bench-scroll">
      <table style={{ borderCollapse: 'separate', borderSpacing: 0, width: '100%', fontFamily: mono, fontSize: 12 }}>
        <thead>
          <tr>
            {(['run', 'model', 'suite', 'lane', 'kind', 'depth', 'cfg', 'trigger', 'reps', 'decode', ''] as const).map((h, i) => (
              <th key={i} style={thStyle(['depth', 'reps', 'decode'].includes(h) ? 'right' : 'left')}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {shown.map(r => (
            <React.Fragment key={r.run_id}>
              <tr onClick={() => toggle(r.run_id)} data-testid={`bench-run-row-${r.run_id}`} style={{ cursor: 'pointer', background: expanded === r.run_id ? 'var(--bg-2)' : undefined }}>
                <td style={{ ...cellTd, whiteSpace: 'nowrap', color: 'var(--fg-3)' }}>
                  <span style={{
                    display: 'inline-block', width: '0.7rem',
                    color: expanded === r.run_id ? 'var(--accent)' : 'var(--fg-4)',
                    transform: expanded === r.run_id ? 'rotate(90deg)' : undefined,
                  }}>{'▸'}</span>
                  {' '}{runDate(r.run_id)} {runTime(r.run_id)}
                </td>
                <td style={{ ...cellTd, color: 'var(--fg)' }}>{cleanName(r.model || '?')}</td>
                <td style={{ ...cellTd, fontSize: 11, color: 'var(--fg-3)' }}>{r.suite}</td>
                <td style={cellTd}>
                  <span style={{ ...chipStyle, fontSize: 9, padding: '0.08rem 0.4rem', color: laneColor(r.lane), background: 'transparent' }}>
                    {laneLabel(r.lane)}
                  </span>
                </td>
                <td style={{ ...cellTd, fontSize: 11 }}>{r.kind}</td>
                <td style={numTd}>{r.depth != null ? `d${r.depth}` : <Dash />}</td>
                <td style={{ ...cellTd, fontSize: 11, color: r.config !== 'default' ? 'var(--accent)' : 'var(--fg-4)' }}>{r.config}</td>
                <td style={cellTd}><TriggerChip t={r.trigger} /></td>
                <td style={numTd}>{r.reps}</td>
                <td style={numTd}><DecodeMeter v={r.decode_ts_med} /></td>
                <td style={{ ...cellTd, textAlign: 'right' }}>
                  <span title={r.outcome} style={{ color: outcomeColor(r.outcome) }}>{'●'}</span>
                </td>
              </tr>
              {expanded === r.run_id && (
                <tr>
                  <td colSpan={11} style={{ padding: 0, borderBottom: '1px solid var(--line)', background: 'var(--bg-1)' }}>
                    <div style={{ padding: '0.9rem 1.1rem 1.1rem' }}>
                      {recordCache[r.run_id]
                        ? <RunDetail rec={recordCache[r.run_id]} regressions={regressions} />
                        : <div style={{ color: 'var(--fg-4)', fontStyle: 'italic' }}>loading&hellip;</div>}
                    </div>
                  </td>
                </tr>
              )}
            </React.Fragment>
          ))}
        </tbody>
      </table>
      </div>
      {!shown.length && <div style={{ color: 'var(--fg-4)', fontStyle: 'italic', padding: '1rem 0' }}>no runs recorded yet.</div>}
    </div>
  );
}

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      className="btn ghost sm"
      style={{ fontSize: 10, padding: '2px 8px' }}
      onClick={async () => {
        const ok = await copyTextToClipboard(text);
        if (!ok) {
          toast('Copy failed — clipboard unavailable', 'err');
          return;
        }
        setCopied(true);
        setTimeout(() => setCopied(false), 1400);
      }}
    >
      {copied ? 'copied' : 'copy'}
    </button>
  );
}

function RunHistory({ cellKey, regressed, lane }: { cellKey: string; regressed: boolean; lane?: string }) {
  const [points, setPoints] = useState<HistoryPoint[] | null>(null);
  useEffect(() => {
    let live = true;
    apiGet<{ points: HistoryPoint[] }>(`/api/benchmarks/history?cell_key=${encodeURIComponent(cellKey)}`)
      .then(d => { if (live) setPoints(d.points || []); })
      .catch(() => { if (live) setPoints([]); });
    return () => { live = false; };
  }, [cellKey]);

  if (points == null) return <div style={{ color: 'var(--fg-4)', fontStyle: 'italic', fontFamily: mono, fontSize: 10.5 }}>loading history&hellip;</div>;
  if (points.length < 2) return null; // no series for this cell — omit rather than render an empty chart

  return (
    <section>
      <h4 style={h4Style}>history &middot; decode t/s &middot; {points.length} pts for this cell</h4>
      <div style={{ border: '1px solid var(--line)', borderRadius: '0.4rem', padding: '0.5rem 0.6rem', background: 'var(--bg-2)' }}>
        <Sparkline points={points} lane={lane} />
        {regressed && (
          <div style={{ marginTop: 6, fontFamily: mono, fontSize: 10.5, color: 'var(--warn)' }}>
            {'▼'} regression flagged for this cell — see the dip above.
          </div>
        )}
      </div>
    </section>
  );
}

function RunDetail({ rec, regressions }: { rec: any; regressions?: RegressionFlag[] }) {
  const id = rec.identity || {};
  const model = id.model || {};
  const engine = id.engine || {};
  const config = id.config || {};
  const workload = id.workload || {};
  const host = rec.host || {};
  const summary = rec.summary || {};
  const telemetry = rec.telemetry || {};
  const reps: any[] = rec.reps || [];

  const idChips: [string, any][] = [
    ['engine', engine.kind],
    ['image', (engine.image || '').split('/').pop()],
    ['build', engine.llamacpp_build],
    ['lane', id.lane],
    ['kv', config.kv && (config.kv.main_k || config.kv.main_v) ? `${config.kv.main_k || '?'}/${config.kv.main_v || '?'}` : null],
    ['spec', config.spec ? (config.spec.type || JSON.stringify(config.spec)) : null],
    ['sampler', workload.sampler?.mode],
    ['depth', workload.depth != null ? `d${workload.depth}` : null],
    ['ctx', config.ctx || null],
    ['np', config.parallel],
    ['sha256', model.sha256 ? String(model.sha256).slice(0, 12) : null],
  ];
  const hostChips: [string, any][] = [
    ['host', host.name], ['platform', host.platform], ['gpu', host.gpu],
    ['kernel', host.kernel], ['hal0', host.hal0_version],
    ['exclusive', host.exclusive != null ? String(host.exclusive) : null],
  ];
  const sumTiles: [string, any, string][] = [
    ['decode med', summary.decode_ts_med, 't/s'],
    ['decode σ', summary.decode_ts_stddev, ''],
    ['prefill med', summary.prefill_ts_med, 't/s'],
    ['ttft p50', summary.ttft_ms_p50, 'ms'],
    ['ttft p95', summary.ttft_ms_p95, 'ms'],
    ['accept', summary.accept_med != null ? Math.round(summary.accept_med * 100) : null, '%'],
  ];
  const telTiles: [string, any, string][] = [
    ['vram peak', telemetry.vram_peak_mb, 'MB'],
    ['gtt peak', telemetry.gtt_peak_mb, 'MB'],
    ['edge max', telemetry.gpu_edge_temp_max_c, '°C'],
    ['power avg', telemetry.gpu_power_avg_w, 'W'],
  ];

  const cellKey: string | undefined = rec.cell_key;
  const cellKeyShort = cellKey ? (cellKey.length > 16 ? `${cellKey.slice(0, 16)}…` : cellKey) : null;

  return (
    <div style={{ display: 'grid', gap: '1rem' }}>
      <div>
        <h4 style={h4Style}>identity — {model.id || '?'}</h4>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.3rem', marginBottom: '0.4rem' }}>
          {rec.config && (
            <span style={{ ...chipStyle, color: rec.config !== 'default' ? 'var(--accent)' : undefined }}>
              <span style={{ color: 'var(--fg-4)', textTransform: 'uppercase', fontSize: 8.5 }}>config</span> {rec.config}
            </span>
          )}
          {rec.trigger && (
            <span style={chipStyle}>
              <span style={{ color: 'var(--fg-4)', textTransform: 'uppercase', fontSize: 8.5 }}>trigger</span> {rec.trigger}
            </span>
          )}
          {rec.outcome && (
            <span style={{ ...chipStyle, color: outcomeColor(rec.outcome) }}>
              <span style={{ color: 'var(--fg-4)', textTransform: 'uppercase', fontSize: 8.5 }}>outcome</span> {rec.outcome}
            </span>
          )}
          {cellKeyShort && (
            <span style={chipStyle} title={cellKey}>
              <span style={{ color: 'var(--fg-4)', textTransform: 'uppercase', fontSize: 8.5 }}>cell</span> {cellKeyShort}
            </span>
          )}
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.3rem' }}>
          {idChips.filter(([, v]) => v != null && v !== '').map(([k, v]) => (
            <span key={k} style={chipStyle}>
              <span style={{ color: 'var(--fg-4)', textTransform: 'uppercase', fontSize: 8.5 }}>{k}</span> {String(v)}
            </span>
          ))}
          {hostChips.filter(([, v]) => v != null && v !== '').map(([k, v]) => (
            <span key={k} style={{ ...chipStyle, opacity: 0.75 }}>
              <span style={{ color: 'var(--fg-4)', textTransform: 'uppercase', fontSize: 8.5 }}>{k}</span> {String(v)}
            </span>
          ))}
        </div>
        {Array.isArray(config.argv) && config.argv.length > 0 && (
          <>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginTop: '0.6rem' }}>
              <h4 style={{ ...h4Style, margin: 0 }}>resolved flags</h4>
              <CopyButton text={config.argv.join(' ')} />
            </div>
            <pre style={{
              fontFamily: mono, fontSize: 10.5, color: 'var(--fg-3)', background: 'var(--bg-2)',
              border: '1px solid var(--line)', borderRadius: '0.35rem', padding: '0.45rem 0.6rem',
              margin: '0.4rem 0 0', whiteSpace: 'pre-wrap', wordBreak: 'break-all', userSelect: 'all',
            }}>{config.argv.join(' ')}</pre>
          </>
        )}
        {cellKey && (
          <div style={{ marginTop: '0.8rem' }}>
            <RunHistory cellKey={cellKey} regressed={!!regressions?.some(f => f.cell_key === cellKey)} lane={id.lane} />
          </div>
        )}
      </div>

      <div style={{ display: 'grid', gap: '1rem', gridTemplateColumns: '1fr 1fr' }}>
        <div>
          <h4 style={h4Style}>summary</h4>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem' }}>
            {sumTiles.filter(([, v]) => v != null).map(([label, val, unit]) => (
              <div key={label} style={{ border: '1px solid var(--line)', borderRadius: '0.4rem', padding: '0.35rem 0.55rem', background: 'var(--bg-2)', minWidth: 84 }}>
                <div style={{ fontFamily: mono, fontSize: 14, fontVariantNumeric: 'tabular-nums' as any }}>
                  {typeof val === 'number' ? fmt(val) : String(val)}{unit && <span style={{ fontSize: 9, color: 'var(--fg-4)', marginLeft: 2 }}>{unit}</span>}
                </div>
                <div style={{ fontFamily: mono, fontSize: 8.5, textTransform: 'uppercase', letterSpacing: '0.06em', color: 'var(--fg-4)', marginTop: 2 }}>{label}</div>
              </div>
            ))}
            {!sumTiles.some(([, v]) => v != null) && <span style={{ color: 'var(--fg-4)', fontStyle: 'italic' }}>no summary metrics.</span>}
          </div>

          {telTiles.some(([, v]) => v != null) && (
            <>
              <h4 style={{ ...h4Style, margin: '0.8rem 0 0.5rem' }}>
                telemetry{telemetry.throttled ? <span style={{ color: 'var(--warn)' }}> — THROTTLED</span> : ''}
              </h4>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem' }}>
                {telTiles.filter(([, v]) => v != null).map(([label, val, unit]) => (
                  <div key={label} style={{ border: '1px solid var(--line)', borderRadius: '0.4rem', padding: '0.35rem 0.55rem', background: 'var(--bg-2)', minWidth: 84 }}>
                    <div style={{ fontFamily: mono, fontSize: 14 }}>{val}<span style={{ fontSize: 9, color: 'var(--fg-4)', marginLeft: 2 }}>{unit}</span></div>
                    <div style={{ fontFamily: mono, fontSize: 8.5, textTransform: 'uppercase', color: 'var(--fg-4)', marginTop: 2 }}>{label}</div>
                  </div>
                ))}
              </div>
            </>
          )}

          {rec.note && (
            <div style={{ marginTop: '0.8rem', fontFamily: mono, fontSize: 10.5, color: 'var(--warn)', whiteSpace: 'pre-wrap' }}>{rec.note}</div>
          )}
        </div>

        <div>
          <h4 style={h4Style}>repetitions — {reps.length}</h4>
          {reps.length ? (
            <div className="bench-scroll">
            <table style={{ borderCollapse: 'collapse', fontFamily: mono, fontSize: 11, width: '100%' }}>
              <thead>
                <tr>
                  {['#', 'decode', 'prefill', 'ttft', 'accept', 'wall'].map((h, i) => (
                    <th key={h} style={{ ...thStyle(i === 0 ? 'left' : 'right'), position: 'static' }}>{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {reps.map((rep, i) => (
                  <tr key={i}>
                    <td style={{ ...cellTd, padding: '0.3rem 0.7rem', color: 'var(--fg-4)' }}>{i + 1}</td>
                    <td style={{ ...numTd, padding: '0.3rem 0.7rem' }}><Num v={rep.decode_ts} unit=" t/s" /></td>
                    <td style={{ ...numTd, padding: '0.3rem 0.7rem' }}><Num v={rep.prefill_ts} unit=" t/s" /></td>
                    <td style={{ ...numTd, padding: '0.3rem 0.7rem' }}>{rep.ttft_ms != null ? `${Math.round(rep.ttft_ms)} ms` : <Dash />}</td>
                    <td style={{ ...numTd, padding: '0.3rem 0.7rem' }}>{rep.accept_rate != null ? `${Math.round(rep.accept_rate * 100)}%` : <Dash />}</td>
                    <td style={{ ...numTd, padding: '0.3rem 0.7rem' }}>{rep.t_s != null ? `${fmt(rep.t_s)} s` : <Dash />}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            </div>
          ) : <span style={{ color: 'var(--fg-4)', fontStyle: 'italic' }}>no per-rep samples.</span>}

          {Array.isArray(rec.artifacts_files) && rec.artifacts_files.length > 0 && (
            <div style={{ marginTop: '0.7rem', fontFamily: mono, fontSize: 10, color: 'var(--fg-4)' }}>
              artifacts: {rec.artifacts_files.join(' · ')}
            </div>
          )}
          <details style={{ marginTop: '0.6rem' }}>
            <summary style={{ fontFamily: mono, fontSize: 10, color: 'var(--fg-4)', cursor: 'pointer' }}>raw record JSON</summary>
            <pre style={{
              fontFamily: mono, fontSize: 9.5, color: 'var(--fg-3)', background: 'var(--bg-2)',
              border: '1px solid var(--line)', borderRadius: '0.35rem', padding: '0.5rem',
              maxHeight: 300, overflow: 'auto',
            }}>{JSON.stringify(rec, null, 2)}</pre>
          </details>
        </div>
      </div>
    </div>
  );
}

/* ── Evals tab ── */

function EvalsTab() {
  const [data, setData] = useState<any>(null);
  const [loading, setLoading] = useState(true);

  const [evalsErr, setEvalsErr] = useState<string | null>(null);
  const loadEvals = useCallback(() => {
    setLoading(true);
    apiGet<any>('/api/benchmarks/evals')
      .then(d => { setData(d); setEvalsErr(null); })
      .catch(e => setEvalsErr(errText(e)))
      .finally(() => setLoading(false));
  }, []);
  useEffect(() => { loadEvals(); }, [loadEvals]);

  if (loading) return <div style={{ color: 'var(--fg-3)' }}>Loading evals&hellip;</div>;
  if (evalsErr) return <LoadError what="evals" error={evalsErr} onRetry={loadEvals} />;
  if (!data || !data.models?.length) {
    return (
      <div style={{ color: 'var(--fg-4)', fontStyle: 'italic' }}>
        no eval records yet — run <span style={{ fontFamily: mono, color: 'var(--fg-3)' }}>hal0 bench eval --models &lt;id,...&gt;</span> on the box.
      </div>
    );
  }

  const taskOrder: string[] = data.task_order || [];
  const scoreColor = (s: number | null | undefined) =>
    s == null ? 'var(--fg-4)' : s >= 1 ? 'var(--ok)' : s > 0 ? 'var(--warn)' : 'var(--err)';

  return (
    <div style={{ overflowX: 'auto' }}>
      <table style={{ borderCollapse: 'separate', borderSpacing: 0, fontFamily: mono, fontSize: 12, minWidth: 720 }}>
        <thead>
          <tr>
            <th style={thStyle('left')}>model</th>
            <th style={thStyle('right')}>avg</th>
            {taskOrder.map(t => <th key={t} style={thStyle('right')}>{t.replace(/-/g, '‑')}</th>)}
          </tr>
        </thead>
        <tbody>
          {data.models.map((row: any) => (
            <tr key={row.model}>
              <td style={{ ...cellTd, color: 'var(--fg)' }}>{cleanName(row.model)}</td>
              <td style={{ ...numTd, color: 'var(--accent)', fontSize: 13 }}>{row.avg_score.toFixed(2)}</td>
              {taskOrder.map(t => {
                const cell = row.tasks?.[t];
                if (!cell) return <td key={t} style={{ ...numTd, color: 'var(--fg-5)' }}>{'—'}</td>;
                return (
                  <td key={t} style={numTd} title={`answer: ${cell.answer ?? '?'} · expected: ${cell.expected ?? '?'} · ${cell.checkpoints_hit}/${cell.checkpoints_total ?? '?'} checkpoints · ${cell.tool_calls ?? '?'} tools · ${cell.tokens_out ?? '?'} tok`}>
                    <span style={{ color: scoreColor(cell.score) }}>
                      {cell.correct ? 'ok' : cell.score != null ? cell.score.toFixed(2) : '—'}
                    </span>
                    {cell.wall_s != null && <span style={{ fontSize: 9, color: 'var(--fg-4)', marginLeft: 4 }}>{Math.round(cell.wall_s)}s</span>}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      <div style={{ fontFamily: mono, fontSize: 10, color: 'var(--fg-4)', marginTop: 8 }}>
        latest score per (model, task) &middot; {data.count} record{data.count === 1 ? '' : 's'} total &middot; hover a cell for answer/checkpoint detail
      </div>
    </div>
  );
}

/* ── Run Queue tab ── */

/** Recent queue items the worker dropped without running (failed.json, newest
 *  last), so a run that never started doesn't just vanish (#2387). */
/**
 * A failed load, shown where the data would be (#4118).
 *
 * The page used to swallow these and render the empty state, so a signed-out session or a server
 * error read as "nothing has been benchmarked". An empty state is for an answer that is empty.
 */
export function LoadError({ what, error, onRetry }: { what: string; error: string; onRetry?: () => void }) {
  return (
    <div
      role="alert"
      data-testid={`bench-load-error-${what.replace(/\s+/g, '-')}`}
      style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', color: 'var(--warn)', fontFamily: mono, fontSize: 11, padding: '0.4rem 0' }}
    >
      <span>Could not load {what}: {error}</span>
      {onRetry && <button className="btn ghost sm" onClick={onRetry}>Retry</button>}
    </div>
  );
}

/** How long one run-queue request may hold back the next (#4118). */
export const QUEUE_BUSY_MAX_MS = 15_000;

const errText = (e: unknown) => (e instanceof Error && e.message ? e.message : 'request failed');

export function QueueFailures({ failed }: { failed: FailedQueueItem[] }) {
  if (!failed.length) return null;
  return (
    <>
      <h4 style={{ ...h4Style, margin: '1.1rem 0 0.5rem' }}>recent failures — {failed.length}</h4>
      <div style={{ display: 'grid', gap: 6 }}>
        {[...failed].reverse().map((it, i) => (
          <div key={`${it.id}-${i}`} className="card" style={{ padding: '0.45rem 0.7rem', fontFamily: mono, fontSize: 11 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span style={{ color: 'var(--fg-2)', flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {it.label || it.model || it.suite || it.id}
              </span>
              <span style={{ fontSize: 10, color: outcomeColor(it.outcome) }}>{it.outcome}</span>
              <span style={{ fontSize: 9.5, color: 'var(--fg-5)' }} title={it.failed_at}>{(it.failed_at || '').slice(11, 16)}</span>
            </div>
            {it.note && <div style={{ fontSize: 10, color: 'var(--fg-4)', marginTop: 2 }}>{it.note}</div>}
          </div>
        ))}
      </div>
    </>
  );
}

/**
 * What a run costs the box, said before it starts (#3988). A fresh install no
 * longer schedules the weekly run, so this card is where benchmarking is
 * offered. The four hours is the roster suite's `budget_min` (240) in
 * installer/bench/suites/roster.toml.
 */
export function ExclusiveRunNotice({ exclusive }: { exclusive: boolean }) {
  return (
    <div style={{ fontFamily: mono, fontSize: 10.5, color: exclusive ? 'var(--warn)' : 'var(--fg-4)', marginTop: 8, lineHeight: 1.5 }}>
      {exclusive
        ? 'Starting a run stops the loaded GPU slots (chat, agents, memory extraction) until it ends. The roster suite can take up to 4 hours; the smoke suite is a short check. Nothing runs on a schedule unless the weekly timer is turned on (systemctl enable --now hal0-bench.timer).'
        : 'Runs share the GPU with the loaded slots, which keep answering; the numbers are noisier.'}
    </div>
  );
}

function QueueTab({ queue, queueError, roster, refresh, onQueueModel }: {
  queue: QueueState | null;
  queueError: string | null;
  roster: RosterModel[];
  refresh: () => void;
  onQueueModel: (id: string, opt: BenchOption) => void;
}) {
  const [plan, setPlan] = useState<any>(null);
  const [planLoading, setPlanLoading] = useState(true);
  const [suite, setSuite] = useState('roster');
  const [modelPick, setModelPick] = useState('');
  const busyRef = useRef(false);

  const [planErr, setPlanErr] = useState<string | null>(null);
  const loadPlan = useCallback(() => {
    setPlanLoading(true);
    apiGet<any>('/api/benchmarks/plan')
      .then(d => { setPlan(d); setPlanErr(null); })
      .catch(e => setPlanErr(errText(e)))
      .finally(() => setPlanLoading(false));
  }, []);
  useEffect(() => { loadPlan(); }, [loadPlan]);

  const control = async (body: Record<string, unknown>, msg: string) => {
    if (busyRef.current) return;
    busyRef.current = true;
    try { await apiPost('/api/benchmarks/control', body); toast(msg, 'ok'); refresh(); }
    catch (e: any) { toast(`control failed: ${e.message}`, 'err'); }
    finally { busyRef.current = false; }
  };

  const enqueueSuite = async () => {
    try {
      await apiPost('/api/benchmarks/queue', { suite });
      toast(`Queued suite ${suite}`, 'ok');
      refresh();
    } catch (e: any) { toast(`Queue failed: ${e.message}`, 'err'); }
  };

  const removeItem = async (id: string) => {
    try { await apiDelete(`/api/benchmarks/queue/${encodeURIComponent(id)}`); refresh(); }
    catch (e: any) { toast(`remove failed: ${e.message}`, 'err'); }
  };

  const state = queue?.control?.state || 'stopped';
  const exclusive = queue?.control?.exclusive ?? true;
  const items = queue?.items || [];
  const active = queue?.active;
  // #1797(1): distinguish "armed off, daemon alive" (state=stopped but the
  // worker's own heartbeat in `updated` is fresh) from "daemon not
  // reporting" — see the queue-tab badge above for the full rationale.
  const workerHeartbeatAgeMs = queue?.updated ? Date.now() - Date.parse(queue.updated) : null;
  const workerAlive = workerHeartbeatAgeMs != null && workerHeartbeatAgeMs >= 0 && workerHeartbeatAgeMs < 30_000;
  const suites: string[] = plan?.suites_considered?.length ? plan.suites_considered : ['roster', 'smoke', 'lane-matrix'];
  const staleBySuite: Record<string, number> = {};
  for (const c of plan?.cells || []) staleBySuite[c.suite] = (staleBySuite[c.suite] || 0) + 1;

  const stateColor = state === 'running' ? 'var(--ok)' : state === 'paused' ? 'var(--warn)' : 'var(--fg-4)';

  return (
    <div style={{ display: 'grid', gap: '1.2rem', gridTemplateColumns: 'minmax(340px, 1fr) 1.4fr' }}>
      <div>
        {queueError && <LoadError what="run queue" error={queueError} onRetry={refresh} />}
        {/* worker control */}
        <h4 style={h4Style}>worker</h4>
        <div className="card" style={{ padding: '0.8rem 0.9rem' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <span style={{ fontFamily: mono, fontSize: 12, color: stateColor }}>
              {'●'} {state === 'running' && !active ? 'armed — idle' : state}
            </span>
            {state === 'running' && !active && (
              <span style={{ fontFamily: mono, fontSize: 10, color: 'var(--fg-4)' }}>
                nothing running; queued items start immediately
              </span>
            )}
            {state === 'stopped' && (
              <span style={{ fontFamily: mono, fontSize: 10, color: 'var(--fg-4)' }}>
                {workerAlive ? 'hal0-bench-worker is running, idle until Start' : 'hal0-bench-worker not reporting'}
              </span>
            )}
            <span className="vh-spacer" style={{ flex: 1 }} />
            <button className="btn sm" disabled={state === 'running'} onClick={() => control({ action: 'start' }, 'Worker started')}>Start</button>
            <button className="btn ghost sm" disabled={state !== 'running'} onClick={() => control({ action: 'pause' }, 'Worker pausing (between cells)')}>Pause</button>
            <button className="btn ghost sm" disabled={state === 'stopped'} onClick={() => control({ action: 'stop' }, 'Worker stopping (between cells)')}>Stop</button>
          </div>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 10, fontFamily: mono, fontSize: 11, color: 'var(--fg-3)', cursor: 'pointer' }}>
            <input
              type="checkbox"
              checked={exclusive}
              onChange={e => control({ exclusive: e.target.checked }, `Exclusive ${e.target.checked ? 'on' : 'off'}`)}
            />
            exclusive — stop competing GPU slots for clean numbers
          </label>
          <ExclusiveRunNotice exclusive={exclusive} />
          <div style={{ fontFamily: mono, fontSize: 10, color: 'var(--fg-4)', marginTop: 8 }}>
            Pause/Stop take effect between cells (a sweep can't be suspended mid-run).
          </div>
          {active && (
            <div style={{ marginTop: 10, borderTop: '1px solid var(--line-soft)', paddingTop: 8, fontFamily: mono, fontSize: 11 }}>
              <span style={{ color: 'var(--ok)' }}>{'▶'}</span> running: {active.suite || active.item?.label}
              {active.cells != null && <span style={{ color: 'var(--fg-4)' }}> &middot; {active.cells} cell(s)</span>}
              {active.started && <span style={{ color: 'var(--fg-4)' }}> &middot; since {String(active.started).slice(11, 19)}</span>}
            </div>
          )}
        </div>

        {/* enqueue */}
        <h4 style={{ ...h4Style, margin: '1.1rem 0 0.5rem' }}>queue a run</h4>
        <div className="card" style={{ padding: '0.8rem 0.9rem', display: 'grid', gap: 10 }}>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <select
              value={suite}
              onChange={e => setSuite(e.target.value)}
              style={{ fontFamily: mono, fontSize: 11, padding: '5px 8px', background: 'var(--bg-2)', border: '1px solid var(--line)', borderRadius: 'var(--rad, 6px)', color: 'var(--fg)', flex: 1, minWidth: 180 }}
            >
              {suites.map(s => (
                <option key={s} value={s}>
                  {s}{staleBySuite[s] != null ? ` — ${staleBySuite[s]} stale` : ''}
                </option>
              ))}
            </select>
            <button className="btn sm" onClick={enqueueSuite}>Queue suite</button>
          </div>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <select
              value={modelPick}
              onChange={e => setModelPick(e.target.value)}
              style={{ fontFamily: mono, fontSize: 11, padding: '5px 8px', background: 'var(--bg-2)', border: '1px solid var(--line)', borderRadius: 'var(--rad, 6px)', color: 'var(--fg)', flex: 1, minWidth: 180 }}
            >
              <option value="">single model from the roster&hellip;</option>
              {roster.map(m => <option key={m.id} value={m.id}>{m.name || cleanName(m.id)}</option>)}
            </select>
            <QueueMenu
              label="Queue model"
              disabled={!modelPick}
              title={modelPick ? 'Pick a bench for this model' : 'Select a model first'}
              onPick={opt => modelPick && onQueueModel(modelPick, opt)}
            />
          </div>
        </div>

        {/* pending items */}
        <h4 style={{ ...h4Style, margin: '1.1rem 0 0.5rem' }}>pending — {items.length}</h4>
        <div style={{ display: 'grid', gap: 6 }}>
          {items.length ? items.map(it => (
            <div key={it.id} className="card" style={{ padding: '0.45rem 0.7rem', display: 'flex', alignItems: 'center', gap: 8 }}>
              <span style={{ fontFamily: mono, fontSize: 11, color: 'var(--fg-2)', flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {it.suite ? <span style={{ color: 'var(--accent)' }}>suite </span> : null}{it.label}
              </span>
              <span style={{ fontFamily: mono, fontSize: 9.5, color: 'var(--fg-5)' }}>{(it.enqueued || '').slice(11, 16)}</span>
              <button
                className="btn ghost sm"
                title="Remove from queue"
                onClick={() => removeItem(it.id)}
                style={{ fontSize: 10, padding: '1px 7px' }}
              >&times;</button>
            </div>
          )) : <span style={{ color: 'var(--fg-4)', fontStyle: 'italic', fontFamily: mono, fontSize: 11 }}>queue is empty.</span>}
        </div>

        <QueueFailures failed={queue?.failed || []} />
      </div>

      {/* plan */}
      <div>
        <h4 style={h4Style}>
          plan — what's stale and why
          {plan?.registry_error && <span style={{ color: 'var(--warn)' }}> (registry unreachable)</span>}
        </h4>
        {plan?.skipped_suites?.map((s: { suite: string; error: string }) => (
          <div key={s.suite} style={{ fontFamily: mono, fontSize: 11, color: 'var(--warn)', marginBottom: 6 }}>
            suite {s.suite} skipped: {s.error}
          </div>
        ))}
        {planLoading ? (
          <div style={{ color: 'var(--fg-3)' }}>computing plan&hellip;</div>
        ) : planErr ? (
          <LoadError what="plan" error={planErr} onRetry={loadPlan} />
        ) : plan?.cells?.length ? (
          <>
            <div style={{ fontFamily: mono, fontSize: 11, color: 'var(--fg-3)', marginBottom: 8 }}>
              {plan.stale_count} stale cell(s) across {plan.suites_considered?.join(', ')}
            </div>
            <div style={{ maxHeight: 520, overflowY: 'auto', border: '1px solid var(--line)', borderRadius: 'var(--rad-lg, 8px)' }}>
              <table style={{ borderCollapse: 'separate', borderSpacing: 0, width: '100%', fontFamily: mono, fontSize: 11 }}>
                <thead>
                  <tr>
                    {(['model', 'suite', 'lane', 'kind', 'depth', 'pri', 'excl', 'reason'] as const).map(h => (
                      <th key={h} style={thStyle(h === 'depth' || h === 'pri' ? 'right' : 'left')}>{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {[...plan.cells].sort((a: any, b: any) => (b.priority ?? 0) - (a.priority ?? 0)).map((c: any, i: number) => (
                    <tr key={`${c.cell_key}-${i}`}>
                      <td style={{ ...cellTd, padding: '0.35rem 0.7rem' }}>{cleanName(c.model)}</td>
                      <td style={{ ...cellTd, padding: '0.35rem 0.7rem', color: 'var(--fg-4)' }}>{c.suite}</td>
                      <td style={{ ...cellTd, padding: '0.35rem 0.7rem' }}>
                        <span style={{ color: laneColor(c.lane), fontSize: 10 }}>{laneLabel(c.lane)}</span>
                      </td>
                      <td style={{ ...cellTd, padding: '0.35rem 0.7rem' }}>{c.kind}</td>
                      <td style={{ ...numTd, padding: '0.35rem 0.7rem' }}>d{c.depth}</td>
                      <td style={{ ...numTd, padding: '0.35rem 0.7rem' }}>{c.priority ?? <Dash />}</td>
                      <td style={{ ...cellTd, padding: '0.35rem 0.7rem' }}>{c.exclusive ? 'yes' : <Dash />}</td>
                      <td style={{ ...cellTd, padding: '0.35rem 0.7rem', color: c.reason === 'never-measured' ? 'var(--info)' : 'var(--warn)', fontSize: 10 }}>
                        {c.reason}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : (
          <div style={{ color: 'var(--ok)', fontFamily: mono, fontSize: 12 }}>
            nothing stale — every suite cell has a current ok record.
          </div>
        )}
      </div>
    </div>
  );
}

export default Benchmarks;
