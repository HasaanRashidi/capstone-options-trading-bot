import { useEffect, useState } from "react";
import Layout, { PAGES } from "./components/Layout";
import Live from "./pages/Live";
import Trading from "./pages/Trading";
import History from "./pages/History";
import Account from "./pages/Account";
import Performance from "./pages/Performance";
import Settings from "./pages/Settings";

const COMPONENTS = { live: Live, trading: Trading, history: History, account: Account, performance: Performance, settings: Settings };

function currentPage() {
  const id = window.location.hash.replace("#", "").split("?")[0];     // "#history?session=12" -> "history"
  return COMPONENTS[id] ? id : "live";
}

export default function App() {
  const [page, setPage] = useState(currentPage);
  useEffect(() => {
    const onHash = () => {
      setPage(currentPage());
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  useEffect(() => {
    document.title = `${PAGES.find((p) => p.id === page)?.label} · SPX Calendar Bot`;
  }, [page]);
  const Page = COMPONENTS[page];
  return (
    <Layout page={page}>
      <Page />
    </Layout>
  );
}
