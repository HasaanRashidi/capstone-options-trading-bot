import { useEffect, useMemo, useRef, useState } from "react";
import { CartesianGrid, ComposedChart, Customized, Line, ReferenceArea, ReferenceDot, ReferenceLine,
  ResponsiveContainer, Scatter, XAxis, YAxis } from "recharts";
import { api } from "../api/client";
import { useBot } from "../context/BotContext";
import { Empty, Segmented } from "./ui";
import { money, num, signedMoney } from "../utils/format";

/** "2026-11-16 10:15:30" -> epoch ms (wall-clock fields kept as-is) */
export const toMs = (ts) => new Date(String(ts).replace(" ", "T")).getTime();
const hms = (ms, sec = true) => {
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}${sec ? `:${p(d.getSeconds())}` : ""}`;
};

// Trading-terminal palette: the chart panel is always dark, like a broker's chart.
const K = { up: "#22d17a", down: "#ff4d5e", entry: "#3d8bff", exit: "#ffb020", grid: "rgba(140,160,200,0.10)",
  axis: "#8a96ad", cross: "rgba(200,210,235,0.55)", band: "#3d8bff", text: "#e8edf7", tagBg: "#0b1222" };

const SIZES = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600];     // candle sizes, seconds

/** Evenly spaced, round price-axis values (1 / 2 / 2.5 / 5 x 10^k steps) inside [a, b]. */
function niceTicks(a, b, count = 6) {
  const raw = (b - a) / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) || 10 * mag;
  const out = [];
  for (let v = Math.ceil(a / step) * step; v <= b + 1e-9; v += step) out.push(+v.toFixed(6));
  return out;
}

/** Group price ticks into OHLC candles: about `target` candles across the view, never thinner than the data. */
export function toCandles(points, target = 90) {
  if (!points.length) return { candles: [], size: 60 };
  const span = (points[points.length - 1].x - points[0].x) / 1000;
  const dt = points.length > 1 ? span / (points.length - 1) : 1;
  const size = SIZES.find((s) => span / s <= target && s >= dt * 3) || SIZES[SIZES.length - 1];
  const ms = size * 1000;
  const out = [];
  let cur = null;
  for (const p of points) {
    if (p.y == null) continue;
    const t0 = Math.floor(p.x / ms) * ms;
    if (!cur || cur.t0 !== t0) {
      cur = { t0, x: t0 + ms / 2, o: p.y, h: p.y, l: p.y, c: p.y, y: p.y };
      out.push(cur);
    } else {
      cur.h = Math.max(cur.h, p.y); cur.l = Math.min(cur.l, p.y); cur.c = p.y; cur.y = p.y;
    }
  }
  return { candles: out, size };
}

/** Candles drawn with the chart's own scales (recharts <Customized>). */
function Candles({ xAxisMap, yAxisMap, candles, size }) {
  const xa = xAxisMap && Object.values(xAxisMap)[0];
  const ya = yAxisMap && Object.values(yAxisMap)[0];
  if (!xa || !ya) return null;
  const X = xa.scale, Y = ya.scale;
  const [left, right] = X.range();
  const w = Math.max(1, Math.min(18, Math.abs(X(size * 1000) - X(0)) * 0.68));
  return (
    <g className="candles">
      {candles.map((c) => {
        const cx = X(c.x);
        if (cx < left - w || cx > right + w) return null;
        const up = c.c >= c.o, col = up ? K.up : K.down;
        const top = Y(Math.max(c.o, c.c)), bot = Y(Math.min(c.o, c.c));
        return (
          <g key={c.t0}>
            <line x1={cx} x2={cx} y1={Y(c.h)} y2={Y(c.l)} stroke={col} strokeWidth={1.2} />
            <rect x={cx - w / 2} y={top} width={w} height={Math.max(1.2, bot - top)} fill={col} rx={w > 5 ? 1 : 0} />
          </g>
        );
      })}
    </g>
  );
}

/** Price tag on the right-hand axis (last price, crosshair price). */
const PriceTag = ({ viewBox, value, color, dark }) => {
  if (!viewBox) return null;
  const x = viewBox.x + viewBox.width, y = viewBox.y;
  return (
    <g>
      <rect x={x + 2} y={y - 10} width={60} height={20} rx={4} fill={color} />
      <text x={x + 32} y={y + 4} textAnchor="middle" fontSize={11.5} fontWeight={700} fill={dark ? K.tagBg : "#fff"}>{value}</text>
    </g>
  );
};

/** Entry pin: blue IN flag above the price, with a stem down to a ringed dot at the exact fill. */
const EntryPin = ({ cx, cy }) => (cx == null ? null : (
  <g style={{ cursor: "pointer" }}>
    <line x1={cx} x2={cx} y1={cy - 8} y2={cy - 24} stroke={K.entry} strokeWidth={1.5} />
    <rect x={cx - 25} y={cy - 44} width={50} height={20} rx={10} fill={K.entry} />
    <path d={`M${cx - 16},${cy - 29} l5,-9 l5,9 z`} fill="#fff" />
    <text x={cx + 6} y={cy - 30} textAnchor="middle" fontSize={10.5} fontWeight={800} fill="#fff" letterSpacing="0.5">IN</text>
    <circle cx={cx} cy={cy} r={6} fill={K.tagBg} stroke={K.entry} strokeWidth={2.5} />
    <circle cx={cx} cy={cy} r={2} fill={K.entry} />
  </g>
));

/** Exit pin: amber OUT flag below the price, with a diamond at the exact fill. */
const ExitPin = ({ cx, cy }) => (cx == null ? null : (
  <g style={{ cursor: "pointer" }}>
    <line x1={cx} x2={cx} y1={cy + 8} y2={cy + 24} stroke={K.exit} strokeWidth={1.5} />
    <rect x={cx - 28} y={cy + 24} width={56} height={20} rx={10} fill={K.exit} />
    <rect x={cx - 20} y={cy + 30} width={8} height={8} rx={1} fill={K.tagBg} />
    <text x={cx + 6} y={cy + 38} textAnchor="middle" fontSize={10.5} fontWeight={800} fill={K.tagBg} letterSpacing="0.5">OUT</text>
    <rect x={cx - 5.5} y={cy - 5.5} width={11} height={11} rx={2} fill={K.tagBg} stroke={K.exit} strokeWidth={2.5}
      transform={`rotate(45 ${cx} ${cy})`} />
  </g>
));

/** Each trade's holding period: entry time -> exit time (or now while open), clipped to the view. */
function holdings(markers, x0, x1) {
  const by = new Map();
  for (const m of markers) {
    const id = m.m?.position_id;
    if (!by.has(id)) by.set(id, {});
    by.get(id)[m.type] = m;
  }
  const out = [];
  for (const [id, { entry, exit }] of by) {
    const a = entry ? entry.x : x0, b = exit ? exit.x : x1;
    if (b < x0 || a > x1) continue;
    const pnl = exit?.m?.pnl;
    const mins = Math.max(0, Math.round((b - a) / 60000));
    const held = mins >= 60 ? `${Math.floor(mins / 60)}h ${mins % 60}m` : `${mins}m`;
    out.push({ id, a: Math.max(a, x0), b: Math.min(b, x1), open: !exit,
      text: exit ? `${held} · ${pnl >= 0 ? "+" : "−"}$${Math.abs(pnl ?? 0).toFixed(0)}` : `open · ${held}`,
      tone: !exit ? K.entry : pnl >= 0 ? K.up : K.down });
  }
  return out;
}

const BandLabel = ({ viewBox, text, tone }) => {
  if (!viewBox || viewBox.width < 40) return null;
  const cx = viewBox.x + viewBox.width / 2;
  const w = Math.min(viewBox.width - 6, text.length * 6.4 + 16);
  return (
    <g>
      <rect x={cx - w / 2} y={viewBox.y + 4} width={w} height={18} rx={9} fill={K.tagBg} stroke={tone} strokeOpacity={0.7} />
      <text x={cx} y={viewBox.y + 16.5} textAnchor="middle" fontSize={11} fontWeight={700} fill={tone}>{text}</text>
    </g>
  );
};

/**
 * Candlestick price chart with entry (IN) / exit (OUT) pins, the holding period shaded between them,
 * a crosshair tooltip and drag-to-zoom.
 * series: [{x: ms, y}] (full resolution; grouped into candles here)
 * markers: [{x: ms, y, type: "entry"|"exit", m: marker info}]
 * base: the value price changes are measured from (default: first point = session open)
 */
const PLOT = { top: 14, right: 64, left: 8, bottom: 24 };

/** Points in time order with one point per timestamp (guards against duplicated or out-of-order rows). */
function ordered(points) {
  for (let i = 1; i < points.length; i++) {
    if (points[i].x <= points[i - 1].x) {
      const byX = new Map();
      for (const p of points) byX.set(p.x, p);
      return [...byX.values()].sort((a, b) => a.x - b.x);
    }
  }
  return points;
}

export function PriceChart({ series: raw, markers, height = 340, label = "SPX", onMarker, base }) {
  const { showTrade } = useBot();
  const series = useMemo(() => ordered(raw), [raw]);
  const [hover, setHover] = useState(null);       // marker card
  const [cross, setCross] = useState(null);       // crosshair {p, c, px, py}
  const [zoom, setZoom] = useState(null);         // [fromMs, toMs]
  const [drag, setDrag] = useState(null);         // [startMs, currentMs]
  const box = useRef(null);
  const n = series.length;
  const zoomOk = zoom && n && zoom[1] > series[0].x && zoom[0] < series[n - 1].x;
  const shown = useMemo(() => (zoomOk ? series.filter((p) => p.x >= zoom[0] && p.x <= zoom[1]) : series),
    [series, zoomOk, zoom]);
  const { candles, size } = useMemo(() => toCandles(shown), [shown]);
  if (!n || !shown.length) return <Empty>No price data yet.</Empty>;

  // time range: the data, widened to include pins just past its ends (an exit is often recorded a second or
  // two after the last price point), plus room at both edges so a pin is never cut in half
  const s0 = shown[0].x, s1 = Math.max(shown[shown.length - 1].x, s0 + 1000);
  const tol = Math.max(5000, (s1 - s0) * 0.03);
  const inView = markers.filter((m) => m.x >= s0 - tol && m.x <= s1 + tol);
  const lo0 = Math.min(s0, ...inView.map((m) => m.x)), hi0 = Math.max(s1, ...inView.map((m) => m.x));
  const plotW = Math.max(200, (box.current?.clientWidth || 700) - PLOT.left - PLOT.right);
  const edge = (hi0 - lo0) * (32 / plotW);
  const x0 = lo0 - edge, x1 = hi0 + edge;
  const ys = candles.flatMap((c) => [c.h, c.l]).concat(inView.map((m) => m.y)).filter((v) => v != null);
  const lo = Math.min(...ys), hi = Math.max(...ys);
  const pad = Math.max((hi - lo) * 0.16, hi * 0.0005, 0.05);
  const yTicks = niceTicks(lo - pad, hi + pad);
  const entries = inView.filter((m) => m.type === "entry");
  const exits = inView.filter((m) => m.type === "exit");
  const bands = holdings(markers, lo0, hi0);
  const ref0 = base ?? series[0].y;
  const last = shown[shown.length - 1];
  const lc = candles[candles.length - 1];
  const lastUp = lc ? lc.c >= lc.o : true;
  const enter = (p) => { setCross(null); setHover(p && p.payload ? { m: p.payload.m, x: p.cx, y: p.cy } : null); };
  const click = (p) => {
    if (document.fullscreenElement) document.exitFullscreen?.();    // the trade window opens outside full screen
    (onMarker || showTrade)(p?.payload?.m?.position_id);
  };

  // mouse pixel -> time on the x axis -> nearest tick (binary search, full resolution) + its candle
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
  const candleAt = (ms) => {
    const t0 = Math.floor(ms / (size * 1000)) * size * 1000;
    return candles.find((c) => c.t0 === t0);
  };
  const onMove = (e) => {
    if (!box.current) return;
    const at = msAt(e);
    if (drag) setDrag([drag[0], at.ms]);
    if (hover) return;
    const p = nearest(at.ms);
    setCross({ p, c: candleAt(p.x), size, px: at.px, py: at.py, w: at.w });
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
      <div ref={box} className="chart-box candle-panel" style={{ height }} onMouseMove={onMove} onMouseDown={onDown}
        onMouseUp={onUp} onDoubleClick={() => setZoom(null)}
        onMouseLeave={() => { setHover(null); setCross(null); setDrag(null); }}>
        <ResponsiveContainer>
          <ComposedChart margin={{ top: PLOT.top, right: 0, left: PLOT.left, bottom: 0 }}>
            <CartesianGrid stroke={K.grid} />
            <XAxis dataKey="x" type="number" domain={[x0, x1]} allowDataOverflow height={PLOT.bottom}
              tickFormatter={(v) => hms(v, span < 30 * 60 * 1000)} minTickGap={60}
              tick={{ fontSize: 11.5, fill: K.axis }} stroke="transparent" tickLine={false} />
            <YAxis dataKey="y" type="number" orientation="right" domain={[lo - pad, hi + pad]} allowDataOverflow ticks={yTicks}
              width={PLOT.right} tickFormatter={fmt} tick={{ fontSize: 11.5, fill: K.axis }} stroke="transparent"
              tickLine={false} />
            {bands.map((b) => (
              <ReferenceArea key={b.id} x1={b.a} x2={b.b} fill={K.band} fillOpacity={b.open ? 0.16 : 0.11}
                stroke={b.tone} strokeOpacity={0.35} strokeDasharray="4 4" ifOverflow="hidden"
                label={<BandLabel text={b.text} tone={b.tone} />} />
            ))}
            {/* invisible close line keeps the axes tied to the data; the candles draw on top */}
            <Line data={candles} dataKey="c" stroke="none" dot={false} activeDot={false} isAnimationActive={false} />
            <Customized component={<Candles candles={candles} size={size} />} />
            {/* latest-price tag; hidden when the chart ends with an exit (the trade was sold at the OUT price) */}
            {!exits.some((m) => m.x >= last.x - 1000) &&
              <ReferenceLine y={last.y} stroke={lastUp ? K.up : K.down} strokeDasharray="2 3" strokeOpacity={0.8}
                ifOverflow="hidden" label={<PriceTag value={last.y.toFixed(2)} color={lastUp ? K.up : K.down} dark />} />}
            {cross && <ReferenceLine x={cross.p.x} stroke={K.cross} strokeDasharray="3 3" ifOverflow="hidden" />}
            {cross && <ReferenceLine y={cross.p.y} stroke={K.cross} strokeDasharray="3 3" ifOverflow="hidden"
              label={<PriceTag value={cross.p.y.toFixed(2)} color="#3a4560" />} />}
            {cross && <ReferenceDot x={cross.p.x} y={cross.p.y} r={4} fill={K.text} stroke={K.tagBg} strokeWidth={2}
              ifOverflow="hidden" />}
            {drag && <ReferenceArea x1={Math.min(...drag)} x2={Math.max(...drag)} fill={K.entry} fillOpacity={0.15}
              ifOverflow="hidden" />}
            <Scatter data={entries} dataKey="y" shape={<EntryPin />} isAnimationActive={false}
              onMouseEnter={enter} onMouseLeave={() => setHover(null)} onClick={click} />
            <Scatter data={exits} dataKey="y" shape={<ExitPin />} isAnimationActive={false}
              onMouseEnter={enter} onMouseLeave={() => setHover(null)} onClick={click} />
          </ComposedChart>
        </ResponsiveContainer>
        {cross && !hover && !drag && <PointTip c={cross} base={ref0} label={label} />}
        {hover && <MarkerCard h={hover} width={box.current?.clientWidth || 600} />}
      </div>
      <div className="chart-legend candle-legend">
        <span><i className="lg-candle up" /> up candle</span>
        <span><i className="lg-candle down" /> down candle</span>
        <span><b className="lg-pin in">▲ IN</b> entry</span>
        <span><b className="lg-pin out">■ OUT</b> exit</span>
        <span><i className="lg-band" /> holding period</span>
        <span className="muted">{size >= 60 ? `${size / 60}-min` : `${size}-s`} candles · hover for exact values · drag to zoom · double-click to reset</span>
      </div>
    </div>
  );
}

function PointTip({ c, base, label }) {
  const d = new Date(c.p.x);
  const date = d.toLocaleDateString(undefined, { weekday: "short", year: "numeric", month: "short", day: "numeric" });
  const ch = base != null ? c.p.y - base : null;
  const chp = base ? (ch / base) * 100 : null;
  const left = c.px + 16 + 200 > c.w ? c.px - 16 - 200 : c.px + 16;
  const k = c.c;
  return (
    <div className="point-tip" style={{ left, top: Math.max(c.py - 90, 4) }}>
      <b>{label === "SPX" ? `SPX ${c.p.y.toFixed(2)}` : `Spread ${c.p.y.toFixed(2)}`}</b>
      <div>{date}</div>
      <div>{hms(c.p.x)}</div>
      {ch != null && (
        <div className={ch > 0 ? "pos" : ch < 0 ? "neg" : ""}>
          {ch >= 0 ? "+" : ""}{ch.toFixed(2)} ({chp >= 0 ? "+" : ""}{chp.toFixed(2)}%) {label === "SPX" ? "since open" : "since entry"}
        </div>
      )}
      {k && (
        <div className="ohlc">
          {hms(k.t0, c.size < 60)} candle: O {k.o.toFixed(2)} · H {k.h.toFixed(2)} · L {k.l.toFixed(2)} · C {k.c.toFixed(2)}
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
      <b className={m.type === "entry" ? "pin-in" : "pin-out"}>{m.type === "entry" ? "▲ IN · Entry" : "■ OUT · Exit"}</b> · {hms(toMs(m.ts))}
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
  // the one-minute demo plays a whole day: show the whole day so every trade stays on screen
  const isDemo = !!session?.options?.demo;
  useEffect(() => { if (isDemo) setWin("day"); }, [isDemo, session?.started_at]);
  const seq = useRef(0);
  const runDir = useRef(null);

  useEffect(() => {
    let alive = true;
    let busy = false;            // one request at a time: overlapping polls appended the same rows twice
    const tick = async () => {
      if (document.hidden || busy) return;
      busy = true;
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
          seq.current = Math.max(seq.current, d.last_seq);
          setRows((old) => {                 // only rows newer than what we already hold
            const lastSeq = old.length ? old[old.length - 1].seq : 0;
            const add = d.rows.filter((r) => r.seq > lastSeq);
            return add.length ? [...old, ...add].slice(-40000) : old;
          });
        }
        setMarkers(d.markers);
        setMeta(d);
      } catch { /* offline: the banner says so */ } finally { busy = false; }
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
  // all markers are passed on: the chart draws only the pins inside the window, but a trade that started
  // before the window still needs its entry time for the shaded holding period and its duration
  const built = buildSeries(visible, markers, view);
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
      <div className="muted small">{meta?.resolution}{meta?.source === "SIMULATED" ? " · not real market data" : ""}</div>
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
