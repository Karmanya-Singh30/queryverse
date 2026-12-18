import { createRoot } from "react-dom/client";
import App from "./App";
import "./styles.css";

const start = () => createRoot(document.getElementById("root")!).render(<App />);
if (import.meta.env.VITE_DEMO) {
  import("./demo").then((m) => m.installReplay()).then(() => {
    document.title = "QUERYVERSE (recorded demo)";
    const b = document.createElement("div");
    b.textContent = "Recorded demo: replays fixed runs on samples/shop.db. No backend, nothing executes. Open a What-If run under What-If, Saved runs. Use it on your own data: git clone, then python start.py (see the README).";
    b.style.cssText = "background:#fff3cd;color:#1a1a1a;padding:.4rem .8rem;font:13px system-ui;text-align:center;border-bottom:1px solid #b58900";
    document.body.prepend(b);
    start();
  });
} else start();
