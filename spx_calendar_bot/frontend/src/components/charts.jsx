import { Area, AreaChart, Bar, BarChart, CartesianGrid, Cell, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Empty } from "./ui";
import { money, shortDate } from "../utils/format";

const C = { line: "var(--chart-line)", fill: "var(--chart-line)", pos: "var(--pos)", neg: "var(--neg)",
  grid: "var(--chart-grid)", axis: "var(--chart-axis)" };
const axis = { tick: { fontSize: 12, fill: C.axis }, stroke: "transparent", tickLine: false };

function Tip({ active, payload, label, fmt }) {
  if (!active || !payload?.length) return null;
  return <div className="chart-tip"><div>{fmt ? fmt(label, payload[0].payload) : label}</div><b>{money(payload[0].value)}</b></div>;
}

/** Account value over time: [{t, v}] (single series, so no legend). */
export function ValueChart({ points, height = 260, empty = "No history yet." }) {
  if (!points || points.length < 2) return <Empty>{empty}</Empty>;
  const vals = points.map((p) => p.v);
  const pad = Math.max(20, (Math.max(...vals) - Math.min(...vals)) * 0.15);
  return (
    <div style={{ width: "100%", height }}>
      <ResponsiveContainer>
        <AreaChart data={points} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
          <defs>
            <linearGradient id="vfill" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={C.fill} stopOpacity={0.18} />
              <stop offset="100%" stopColor={C.fill} stopOpacity={0} />
            </linearGradient>
          </defs>
          <CartesianGrid stroke={C.grid} vertical={false} />
          <XAxis dataKey="t" minTickGap={48} {...axis} tickFormatter={(t) => (String(t).length > 10 ? `${shortDate(t)} ${String(t).slice(11, 16)}` : shortDate(t))} />
          <YAxis width={72} domain={[Math.min(...vals) - pad, Math.max(...vals) + pad]} tickFormatter={(v) => money(v, 0)} {...axis} />
          <Tooltip content={<Tip fmt={(l) => String(l).replace("T", " ").slice(0, 16)} />} />
          <Area dataKey="v" stroke={C.line} strokeWidth={2} fill="url(#vfill)" isAnimationActive={false} />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}

/** Profit or loss per day; click a bar to open that day. */
export function DailyPnlChart({ days, selected, onSelect, height = 220 }) {
  const data = (days || []).map((d) => ({ d: d.trading_date, pnl: d.daily_pnl }));
  if (!data.length) return <Empty>No trading days yet.</Empty>;
  return (
    <div style={{ width: "100%", height }}>
      <ResponsiveContainer>
        <BarChart data={data} margin={{ top: 8, right: 8, left: 0, bottom: 0 }} barCategoryGap={3}>
          <CartesianGrid stroke={C.grid} vertical={false} />
          <XAxis dataKey="d" minTickGap={20} tickFormatter={shortDate} {...axis} />
          <YAxis width={64} tickFormatter={(v) => money(v, 0)} {...axis}
            domain={[Math.min(0, ...data.map((x) => x.pnl)), Math.max(0, ...data.map((x) => x.pnl))]} />
          <Tooltip cursor={{ fill: "var(--surface-2)" }} content={<Tip fmt={(l) => shortDate(l)} />} />
          <Bar dataKey="pnl" radius={[4, 4, 0, 0]} maxBarSize={32} isAnimationActive={false}
            onClick={(p) => onSelect && onSelect(p.d)} style={{ cursor: onSelect ? "pointer" : "default" }}>
            {data.map((x) => (
              <Cell key={x.d} fill={x.pnl >= 0 ? C.pos : C.neg}
                fillOpacity={selected && String(selected) !== String(x.d) ? 0.35 : 1} />
            ))}
          </Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}
