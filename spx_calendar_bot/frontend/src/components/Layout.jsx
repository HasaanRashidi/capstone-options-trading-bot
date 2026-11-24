import { useBot } from "../context/BotContext";
import { StatusPill } from "./ui";
import TradeDetails from "./TradeDetails";

export const PAGES = [
  { id: "live", label: "Live Trading" },
  { id: "trading", label: "Trading" },
  { id: "history", label: "History" },
  { id: "account", label: "Account" },
  { id: "performance", label: "Performance" },
  { id: "settings", label: "Settings" },
];

export default function Layout({ page, children }) {
  const { connected, toast, theme, setTheme } = useBot();
  return (
    <div className="app">
      <header className="topbar">
        <div className="topbar-inner">
          <a className="brand" href="#live">
            <span className="logo" aria-hidden="true">S</span>
            <span>SPX Calendar Bot</span>
          </a>
          <nav className="nav" aria-label="Main">
            {PAGES.map((p) => (
              <a key={p.id} href={`#${p.id}`} className={page === p.id ? "active" : ""}
                aria-current={page === p.id ? "page" : undefined}>{p.label}</a>
            ))}
          </nav>
          <div className="topbar-right">
            <span className="paper-tag">Paper trading</span>
            <button className="icon-btn" onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
              aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} mode`} title={`${theme === "dark" ? "Light" : "Dark"} mode`}>
              {theme === "dark" ? "☀" : "☾"}
            </button>
            <StatusPill />
          </div>
        </div>
      </header>
      {!connected && <div className="banner bad">Can't reach the bot. Is <code>run_server.py</code> running?</div>}
      <main className="content">{children}</main>
      <TradeDetails />
      {toast && <div className={`toast ${toast.kind}`} role="status">{toast.text}</div>}
    </div>
  );
}
