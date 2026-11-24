import { useEffect, useMemo, useRef, useState } from "react";
import { CartesianGrid, ComposedChart, Line, ReferenceArea, ReferenceDot, ReferenceLine, ResponsiveContainer, Scatter,
  XAxis, YAxis } from "recharts";
import { api } from "../api/client";
import { useBot } from "../context/BotContext";
import { Empty, Segmented } from "./ui";
import { money, num, signedMoney } from "../utils/format";

const COL = { line: "var(--chart-line)", value: "var(--chart-value)", entry: "var(--pos)", exit: "var(--neg)",
  grid: "var(--chart-grid)", axis: "var(--chart-axis)", bg: "var(--surface)" };
const axis = { tick: { fontSize: 12, fill: COL.axis }, stroke: "transparent", tickLine: false };

/** "2026-11-16 10:15:30" -> epoch ms (wall-clock fields kept as-is) */
export const toMs = (ts) => new Date(String(ts).replace(" ", "T")).getTime();
const hms = (ms, sec = true) => {
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}${sec ? `:${p(d.getSeconds())}` : ""}`;
};

function thin(points, max = 1500) {
  if (points.length <= max) return points;
  const step = Math.ceil(points.length / max);
  const out = points.filter((_, i) => i % step === 0);
  if (out[out.length - 1] !== points[points.length - 1]) out.push(points[points.length - 1]);
  return out;
}

const Plus = ({ cx, cy }) => (cx == null ? null : (
  <g stroke={COL.entry} strokeWidth={3} strokeLinecap="round" style={{ cursor: "pointer" }}>
    <circle cx={cx} cy={cy} r={11} fill={COL.bg} stroke={COL.entry} strokeWidth={1.5} />
    <line x1={cx - 6} y1={cy} x2={cx + 6} y2={cy} /><line x1={cx} y1={cy - 6} x2={cx} y2={cy + 6} />
  </g>
));
const Cross = ({ cx, cy }) => (cx == null ? null : (
  <g stroke={COL.exit} strokeWidth={3} strokeLinecap="round" style={{ cursor: "pointer" }}>
    <circle cx={cx} cy={cy} r={11} fill={COL.bg} stroke={COL.exit} strokeWidth={1.5} />
    <line x1={cx - 5} y1={cy - 5} x2={cx + 5} y2={cy + 5} /><line x1={cx + 5} y1={cy - 5} x2={cx - 5} y2={cy + 5} />
  </g>
));

/**
 * Price line + entry (+) / exit (x) markers, with a crosshair tooltip and drag-to-zoom.
 * series: [{x: ms, y}] (full resolution; thinned here for drawing only)
 * markers: [{x: ms, y, type: "entry"|"exit", m: marker info}]
 * base: the value price changes are measured from (default: first point = session open)
 */
const PLOT = { top: 14, right: 16, left: 70, bottom: 24 };

export function PriceChart({ series, markers, height = 340, label = "SPX", onMarker, base }) {
  const { showTrade } = useBot();
  const [hover, setHover] = useState(null);       // marker card
  const [cross, setCross] = useState(null);       // crosshair {p, px, py}
  const [zoom, setZoom] = useState(null);         // [fromMs, toMs]
  const [drag, setDrag] = useState(null);         // [startMs, currentMs]
  const box = useRef(null);
  const n = series.length;
  const zoomOk = zoom && n && zoom[1] > series[0].x && zoom[0] < series[n - 1].x;
  const shown = useMemo(() => (zoomOk ? series.filter((p) => p.x >= zoom[0] && p.x <= zoom[1]) : series),
    [series, zoomOk, zoom]);
  if (!n || !shown.length) return <Empty>No price data yet.</Empty>;

  const x0 = shown[0].x, x1 = Math.max(shown[shown.length - 1].x, x0 + 1000);
  const inView = markers.filter((m) => m.x >= x0 - 1000 && m.x <= x1 + 1000);
  const ys = shown.map((p) => p.y).concat(inView.map((m) => m.y)).filter((v) => v != null);
  const lo = Math.min(...ys), hi = Math.max(...ys);
  const pad = Math.max((hi - lo) * 0.12, hi * 0.0005, 0.05);
  const entries = inView.filter((m) => m.type === "entry");
  const exits = inView.filter((m) => m.type === "exit");
  const ref0 = base ?? series[0].y;
  const enter = (p) => { setCross(null); setHover(p && p.payload ? { m: p.payload.m, x: p.cx, y: p.cy } : null); };
  const click = (p) => (onMarker || showTrade)(p?.payload?.m?.position_id);

  // mouse pixel -> time on the x axis -> nearest data point (binary search, full resolution)
  const msAt = (e) => {
    const r = box.current.getBoundingClientRect();
    const w = r.width - PLOT.left - PLOT.right;
    const f = Math.min(Math.max((e.clientX - r.left - PLOT.left) / w, 0), 1);
    return { ms: x0 + f * (x1 - x0), px: e.clientX - r.left, py: e.clientY - r.top, w: r.width };
  };
  const nearest = (ms) => {
    let a = 0, b = shown.length - 1;
    while (b - a > 1) { const m = (a + b) >> 1; if (shown[m].x < ms) a = m; else b = m; }
    return Math.abs(shown[a].x - ms) <= Math.abs(shown[b].x - ms) ? shown[a] : shown[b];
  };
  const onMove = (e) => {
    if (!box.current) return;
    const at = msAt(e);
    if (drag) setDrag([drag[0], at.ms]);
    if (hover) return;
    setCross({ p: nearest(at.ms), px: at.px, py: at.py, w: at.w });
  };
  const onDown = (e) => { if (e.button === 0 && !hover) setDrag([msAt(e).ms, msAt(e).ms]); };
  const onUp = () => {
    if (drag && Math.abs(drag[1] - drag[0]) > 5000) setZoom([Math.min(...drag), Math.max(...drag)]);
    setDrag(null);
  };
  const fmt = (v) => (label === "SPX" ? v.toFixed(0) : v.toFixed(2));
  const span = x1 - x0;

  return (
    <div className="chart-wrap">
      {zoomOk && <button className="btn sm chart-reset" onClick={() => setZoom(null)}>Reset zoom</button>}
      <div ref={box} className="chart-box" style={{ height }} onMouseMove={onMove} onMouseDown={onDown} onMouseUp={onUp}
        onDoubleClick={() => setZoom(null)}
        onMouseLeave={() => { setHover(null); setCross(null); setDrag(null); }}>
        <ResponsiveContainer>
          <ComposedChart margin={{ top: PLOT.top, right: PLOT.right, left: 0, bottom: 0 }}>
            <CartesianGrid stroke={COL.grid} vertical={false} />
            <XAxis dataKey="x" type="number" domain={[x0, x1]} allowDataOverflow height={PLOT.bottom}
              tickFormatter={(v) => hms(v, span < 30 * 60 * 1000)} minTickGap={50} {...axis} />
            <YAxis dataKey="y" type="number" domain={[lo - pad, hi + pad]} allowDataOverflow width={PLOT.left}
              tickFormatter={fmt} {...axis} />
            <Line data={thin(shown)} dataKey="y" stroke={label === "SPX" ? COL.line : COL.value} strokeWidth={2}
              dot={false} isAnimationActive={false} />
            {cross && <ReferenceLine x={cross.p.x} stroke={COL.axis} strokeDasharray="3 3" ifOverflow="hidden" />}
            {cross && <ReferenceLine y={cross.p.y} stroke={COL.axis} strokeDasharray="3 3" ifOverflow="hidden"
              label={{ value: label === "SPX" ? cross.p.y.toFixed(2) : cross.p.y.toFixed(2), position: "left",
                fill: COL.axis, fontSize: 11 }} />}
            {cross && <ReferenceDot x={cross.p.x} y={cross.p.y} r={4} fill={label === "SPX" ? COL.line : COL.value}
              stroke={COL.bg} strokeWidth={2} ifOverflow="hidden" />}
            {drag && <ReferenceArea x1={Math.min(...drag)} x2={Math.max(...drag)} fill={COL.line} fillOpacity={0.12}
              ifOverflow="hidden" />}
            <Scatter data={entries} dataKey="y" shape={<Plus />} isAnimationActive={false}
              onMouseEnter={enter} onMouseLeave={() => setHover(null)} onClick={click} />
            <Scatter data={exits} dataKey="y" shape={<Cross />} isAnimationActive={false}
              onMouseEnter={enter} onMouseLeave={() => setHover(null)} onClick={click} />
          </ComposedChart>
        </ResponsiveContainer>
        {cross && !hover && !drag && <PointTip c={cross} base={ref0} label={label} />}
        {hover && <MarkerCard h={hover} width={box.current?.clientWidth || 600} />}
      </div>
      <div className="muted small chart-hint">Hover for exact values · drag across the chart to zoom · double-click to reset</div>
    </div>
  );
}

function PointTip({ c, base, label }) {
  const d = new Date(c.p.x);
  const date = d.toLocaleDateString(undefined, { weekday: "short", year: "numeric", month: "short", day: "numeric" });
  const ch = base != null ? c.p.y - base : null;
  const chp = base ? (ch / base) * 100 : null;
  const left = c.px + 16 + 190 > c.w ? c.px - 16 - 190 : c.px + 16;
  return (
    <div className="point-tip" style={{ left, top: Math.max(c.py - 70, 4) }}>
      <b>{label === "SPX" ? `SPX ${c.p.y.toFixed(2)}` : `Spread ${c.p.y.toFixed(2)}`}</b>
      <div>{date}</div>
      <div>{hms(c.p.x)}</div>
      {ch != null && (
        <div className={ch > 0 ? "pos" : ch < 0 ? "neg" : ""}>
          {ch >= 0 ? "+" : ""}{ch.toFixed(2)} ({chp >= 0 ? "+" : ""}{chp.toFixed(2)}%) {label === "SPX" ? "since open" : "since entry"}
        </div>
      )}
    </div>
  );
}

function MarkerCard({ h, width }) {
  const m = h.m;
  const left = Math.min(Math.max(h.x + 14, 8), width - 230);
  return (
    <div className="marker-card" style={{ left, top: Math.max(h.y - 20, 4) }}>
      <b className={m.type === "entry" ? "pos" : "neg"}>{m.type === "entry" ? "+ Entry" : "× Exit"}</b> · {hms(toMs(m.ts))}
      <div>{m.side === "call" ? "Call" : "Put"} calendar {num(m.strike, 0)} · {m.quantity} contract{m.quantity > 1 ? "s" : ""}</div>
      <div>{m.type === "entry" ? "Paid" : "Sold at"} {num(m.price)} per spread · SPX {num(m.spot)}</div>
      {m.type === "exit" && <div className={m.pnl >= 0 ? "pos" : "neg"}>P&L {signedMoney(m.pnl)}</div>}
      <div className="muted small">Click for details</div>
    </div>
  );
}

/** Build the plotted series + markers for SPX or for one calendar's value. */
export function buildSeries(rows, markers, view) {
  if (view === "spx") {
    return {
      series: rows.map((r) => ({ x: toMs(r.ts), y: r.spot })),
      markers: markers.filter((m) => m.spot != null).map((m) => ({ x: toMs(m.ts), y: m.spot, type: m.type, m })),
    };
  }
  return {
    series: rows.filter((r) => r.marks && r.marks[view] != null).map((r) => ({ x: toMs(r.ts), y: r.marks[view] })),
    markers: markers.filter((m) => m.position_id === view).map((m) => ({ x: toMs(m.ts), y: m.price, type: m.type, m })),
  };
}

const WINDOWS = [{ id: "15", label: "15m" }, { id: "60", label: "1h" }, { id: "day", label: "Day" }];

/** Live chart of the running session: polls every second, incremental. */
export function LiveTradeChart({ height = 340 }) {
  const { session } = useBot();
  const [rows, setRows] = useState([]);
  const [markers, setMarkers] = useState([]);
  const [meta, setMeta] = useState(null);
  const [view, setView] = useState("spx");
  const [win, setWin] = useState("60");
  const seq = useRef(0);
  const runDir = useRef(null);

  useEffect(() => {
    let alive = true;
    const tick = async () => {
      if (document.hidden) return;
      try {
        const d = await api.chart(seq.current);
        if (!alive) return;
        if (d.run_dir !== runDir.current || d.first_seq > seq.current + 1) {     // new session: start over
          runDir.current = d.run_dir;
          seq.current = 0;
          const full = await api.chart(0);
          if (!alive) return;
          setRows(full.rows);
          seq.current = full.last_seq;
          setMarkers(full.markers);
          setMeta(full);
          return;
        }
        if (d.rows.length) {
          seq.current = d.last_seq;
          setRows((old) => [...old, ...d.rows].slice(-40000));
        }
        setMarkers(d.markers);
        setMeta(d);
      } catch { /* offline: the banner says so */ }
    };
    tick();
    const id = setInterval(tick, 1000);
    return () => { alive = false; clearInterval(id); };
  }, []);

  const positions = useMemo(() => {
    const ids = new Map();
    markers.forEach((m) => ids.set(m.position_id, m));
    return [...ids.values()];
  }, [markers]);
  const visible = useMemo(() => {
    if (win === "day" || !rows.length) return rows;
    const end = toMs(rows[rows.length - 1].ts);
    const start = end - Number(win) * 60 * 1000;
    return rows.filter((r) => toMs(r.ts) >= start);
  }, [rows, win]);
  const built = buildSeries(visible, markers, view);
  if (view !== "spx" && built.series.length) {
    const lo = built.series[0].x, hi = built.series[built.series.length - 1].x;
    built.markers = built.markers.filter((m) => m.x >= lo - 1000 && m.x <= hi + 1000);
  } else if (built.series.length) {
    const lo = built.series[0].x;
    built.markers = built.markers.filter((m) => m.x >= lo - 1000);
  }
  const last = rows[rows.length - 1];

  if (!session?.has_session && !rows.length) return <Empty>Start the bot in Settings to see the live chart.</Empty>;
  return (
    <div className="stack tight">
      <div className="chart-bar">
        <div className="chart-price">
          <span className="muted small">{view === "spx" ? "SPX" : `Calendar ${view}`}</span>
          <b>{view === "spx" ? num(last?.spot) : num(last?.marks?.[view])}</b>
          <span className="muted small">{last ? hms(toMs(last.ts)) : ""}</span>
        </div>
        <div className="row">
          <select className="input sm" value={view} onChange={(e) => setView(e.target.value)} aria-label="Chart">
            <option value="spx">SPX price</option>
            {positions.map((p) => <option key={p.position_id} value={p.position_id}>
              {p.side === "call" ? "Call" : "Put"} {num(p.strike, 0)} spread value</option>)}
          </select>
          <Segmented options={WINDOWS} value={win} onChange={setWin} />
        </div>
      </div>
      <PriceChart series={built.series} markers={built.markers} label={view === "spx" ? "SPX" : "value"} height={height}
        base={view === "spx" ? rows[0]?.spot : built.markers.find((m) => m.type === "entry")?.y} />
      <div className="chart-legend">
        <span><i className="lg-plus">+</i> entry</span><span><i className="lg-x">×</i> exit</span>
        <span className="muted">{meta?.resolution}{meta?.source === "SIMULATED" ? " · not real market data" : ""}</span>
      </div>
    </div>
  );
}

/** A finished day's chart (History). */
export function DayTradeChart({ data }) {
  const [view, setView] = useState("spx");
  if (!data) return null;
  if (!data.points?.length) return <Empty>No chart was recorded for this day.</Empty>;
  const rows = data.points;
  const positions = [...new Map(data.markers.map((m) => [m.position_id, m])).values()];
  const built = buildSeries(rows, data.markers, view);
  return (
    <div className="stack tight">
      <div className="row between">
        <select className="input sm" value={view} onChange={(e) => setView(e.target.value)} aria-label="Chart">
          <option value="spx">SPX price</option>
          {positions.map((p) => <option key={p.position_id} value={p.position_id}>
            {p.side === "call" ? "Call" : "Put"} {num(p.strike, 0)} spread value</option>)}
        </select>
        <span className="muted small">{data.source === "SIMULATED" ? "Simulated prices" : data.source === "DELAYED_REAL" ? "Delayed real data" : "Recorded data"} · saved every {data.resolution_s} s</span>
      </div>
      <PriceChart series={built.series} markers={built.markers} height={300} label={view === "spx" ? "SPX" : "value"}
        base={view === "spx" ? rows[0]?.spot : built.markers.find((m) => m.type === "entry")?.y} />
    </div>
  );
}

export { money };
