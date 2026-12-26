import React, { useEffect, useState } from "react";
import { api } from "./api";
import CustomerChat from "./components/CustomerChat";
import OpsConsole from "./components/OpsConsole";

export default function App() {
  const initialTab = window.location.pathname.startsWith("/ops") ? "ops" : "chat";
  const [tab, setTab] = useState<"chat" | "ops">(initialTab);
  const [health, setHealth] = useState<any>(null);

  useEffect(() => {
    api
      .health()
      .then(setHealth)
      .catch(() => {});
  }, []);

  function switchTab(next: "chat" | "ops") {
    setTab(next);
    window.history.replaceState({}, "", next === "ops" ? "/ops" : "/chat");
  }

  return (
    <div>
      <header className="topbar">
        <div className="brand-title">
          <span>Dellivery NDR Rescue</span>
          <span className="brand-badge">COD PILOT</span>
          {health && (
            <span style={{ fontSize: 11, color: "#94a3b8", fontWeight: 400 }}>
              {health.llm_provider}/{health.llm_model}
            </span>
          )}
        </div>
        <div className="nav-tabs">
          <button className={`nav-btn ${tab === "chat" ? "active" : ""}`} onClick={() => switchTab("chat")}>
            Customer Chat
          </button>
          <button className={`nav-btn ${tab === "ops" ? "active" : ""}`} onClick={() => switchTab("ops")}>
            Ops Console
          </button>
        </div>
      </header>

      <main className="page-wrap">{tab === "chat" ? <CustomerChat /> : <OpsConsole />}</main>
    </div>
  );
}
