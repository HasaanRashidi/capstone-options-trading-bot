// Small building blocks shared by every page.
import { useState } from "react";
import { botStatus, useBot } from "../context/BotContext";

export function Card({ title, action, children, className = "" }) {
  return (
    <section className={`card ${className}`}>
      {(title || action) && (
        <header className="card-head">
          {title && <h2>{title}</h2>}
          {action}
        </header>
      )}
      {children}
    </section>
  );
}

/** A labelled number. */
export function Stat({ label, value, sub, tone = "", big = false }) {
  return (
    <div className={`stat ${big ? "big" : ""}`}>
      <div className="stat-label">{label}</div>
      <div className={`stat-value ${tone}`}>{value}</div>
      {sub && <div className="stat-sub">{sub}</div>}
    </div>
  );
}

export function Badge({ kind = "", children }) {
  return <span className={`badge ${kind}`}>{children}</span>;
}

export function Empty({ children }) {
  return <div className="empty">{children}</div>;
}

export function StatusPill() {
  const { session, status } = useBot();
  const s = botStatus(session, status);
  return <span className={`pill ${s.key}`} title={s.note}><i />{s.label}</span>;
}

/** Segmented control: [{id, label}] */
export function Segmented({ options, value, onChange }) {
  return (
    <div className="segmented" role="tablist">
      {options.map((o) => (
        <button key={o.id} role="tab" aria-selected={value === o.id} className={value === o.id ? "on" : ""}
          onClick={() => onChange(o.id)}>{o.label}</button>
      ))}
    </div>
  );
}

/** Button that asks for confirmation in a small dialog first. */
export function ConfirmButton({ className = "btn", disabled, title, text, confirm = "Confirm", onConfirm, children }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button className={className} disabled={disabled} onClick={() => setOpen(true)}>{children}</button>
      {open && (
        <div className="modal-back" onClick={() => setOpen(false)}>
          <div className="modal" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}>
            <h3>{title}</h3>
            {text && <p>{text}</p>}
            <div className="row end">
              <button className="btn" onClick={() => setOpen(false)}>Cancel</button>
              <button className={className.includes("danger") ? "btn danger" : "btn primary"}
                onClick={() => { setOpen(false); onConfirm(); }}>{confirm}</button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
