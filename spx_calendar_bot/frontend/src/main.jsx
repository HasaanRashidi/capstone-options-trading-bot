import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { BotProvider } from "./context/BotContext";
import "./styles.css";
import { applyTheme, savedTheme } from "./theme";

applyTheme(savedTheme());               // dark by default, remembered between visits

ReactDOM.createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <BotProvider>
      <App />
    </BotProvider>
  </React.StrictMode>
);
