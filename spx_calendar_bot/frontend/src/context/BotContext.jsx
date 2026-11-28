import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { applyTheme, savedTheme } from "../theme";

/**
 * Shared live state: bot session + status, the paper account being shown, important alerts,
 * and the actions (start / pause / resume / stop / kill / close a position).
 */
const BotContext = createContext(null);

// events worth telling a user about (everything else stays in the backend logs)
const ALERT_KINDS = new Set(["KILL_SWITCH", "HALTED", "RISK_REJECTED", "DATA_REJECTED", "DISCONNECTED", "EXIT_BLOCKED",
  "AI_ERROR", "ORDER_STATE_UNKNOWN", "SETTLEMENT", "POSITION_LEFT_OPEN", "RECONCILE_FAILED"]);

function readAccount() {
  try {
    return localStorage.getItem("account") || "";
  } catch {
    return "";
  }
}

export function BotProvider({ children }) {
  const [state, setState] = useState(null);
  const [alerts, setAlerts] = useState([]);
  const [connected, setConnected] = useState(true);
  const [toast, setToast] = useState(null);
  const [chosenAccount, setChosenAccount] = useState(readAccount);
  const [accounts, setAccounts] = useState(null);
  // trade-details dialog; a link like #history?trade=T20261216-001 opens it directly
  const [openTradeId, setOpenTradeId] = useState(() =>
    new URLSearchParams(window.location.hash.split("?")[1] || "").get("trade") || null);
  const [theme, setThemeState] = useState(savedTheme);
  const lastSeq = useRef(0);
  const runDir = useRef(null);

  const refresh = useCallback(async () => {
    try {
      const st = await api.state();
      setState(st);
      setConnected(true);
      const dir = st.session?.run_dir || null;
      if (dir !== runDir.current) {
        runDir.current = dir;
        lastSeq.current = 0;
        setAlerts([]);
      }
      if (dir) {
        const ev = await api.events(lastSeq.current);
        if (ev.events.length) {
          lastSeq.current = ev.last_seq;
          const important = ev.events.filter((e) => ALERT_KINDS.has(e.kind) || e.level === "CRITICAL");
          if (important.length) setAlerts((old) => [...old, ...important].slice(-20));
        }
      }
    } catch {
      setConnected(false);
    }
  }, []);

  useEffect(() => {
    api.accounts().then(setAccounts).catch(() => {});
    refresh();
    const id = setInterval(() => !document.hidden && refresh(), 2000);
    return () => clearInterval(id);
  }, [refresh]);

  const notify = useCallback((text, kind = "info") => {
    setToast({ text, kind, id: Date.now() });
    setTimeout(() => setToast((t) => (t && Date.now() - t.id >= 4000 ? null : t)), 4200);
  }, []);

  const act = useCallback(async (fn, ok) => {
    try {
      await fn();
      if (ok) notify(ok, "ok");
      setTimeout(refresh, 500);
      return true;
    } catch (e) {
      notify(e.message, "error");
      return false;
    }
  }, [notify, refresh]);

  const session = state?.session || null;
  const status = state?.status || null;
  // the account shown: the running session's, else the one picked in Settings, else the live account
  // shown account: the running session's, else the one picked in Settings, else the last session's, else live
  const account = (session?.running && session?.account?.name) || chosenAccount || session?.account?.name
    || accounts?.live_account || "paper-live";

  const value = {
    session, status, alerts, connected, toast, notify, refresh, account, accounts,
    chooseAccount: (name) => {
      setChosenAccount(name);
      try { localStorage.setItem("account", name); } catch { /* private mode */ }
    },
    start: (opts) => act(() => api.startSession(opts), "Bot started"),
    stop: () => act(() => api.stopSession(), "Bot stopped"),
    pause: () => act(() => api.command({ type: "pause" }), "Trading paused"),
    resume: () => act(() => api.command({ type: "resume" }), "Trading resumed"),
    kill: () => act(() => api.command({ type: "kill" }), "Emergency stop activated"),
    closePosition: (side) => act(() => api.command({ type: "exit", side }), "Closing position"),
    playback: (action, speed) => act(() => api.playback(action, speed)),
    openTradeId, showTrade: setOpenTradeId,
    theme, setTheme: (t) => { applyTheme(t); setThemeState(t); },
  };
  return <BotContext.Provider value={value}>{children}</BotContext.Provider>;
}

export function useBot() {
  return useContext(BotContext);
}

/** Running / Paused / Stopped (+ Waiting for the market, Emergency stop) in plain words. */
export function botStatus(session, status) {
  if (!session?.running) return { key: "stopped", label: "Stopped", note: session?.error ? "Last session ended with an error" : "Not trading" };
  if (status?.kill?.tripped) return { key: "halted", label: "Emergency stop", note: status.kill.reason };
  if (status?.paused) return { key: "paused", label: "Paused", note: "Not opening new trades" };
  if (status?.state === "WAITING_FOR_OPEN") return { key: "waiting", label: "Waiting for market open", note: "Starts at 9:30 ET" };
  const act = status?.bot_activity;
  const note = act?.status === "TRADING" ? "Managing an open position" : act?.status === "ANALYZING" ? "Looking for a trade" : act?.note || "";
  return { key: "running", label: "Running", note };
}
