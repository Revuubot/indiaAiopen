import React, { useEffect, useRef, useState } from "react";
import { api, ChatSession, SampleNdr } from "../api";

const REASONS = [
  "CUSTOMER_NOT_REACHABLE",
  "ADDRESS_ISSUE",
  "FUTURE_DELIVERY_REQUESTED",
  "COD_NOT_READY",
  "CUSTOMER_REFUSED",
];

export default function CustomerChat() {
  const [samples, setSamples] = useState<SampleNdr[]>([]);
  const [awbInput, setAwbInput] = useState("");
  const [newReason, setNewReason] = useState("CUSTOMER_NOT_REACHABLE");
  const [newLang, setNewLang] = useState<string>("");
  const [newName, setNewName] = useState("Asha Verma");

  const [session, setSession] = useState<ChatSession | null>(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    api
      .sampleNdrs()
      .then((res) => setSamples(res.items || []))
      .catch(() => {});
  }, []);

  // Poll active session every 2.5s so live human desk replies appear immediately
  useEffect(() => {
    if (!session) return;
    const id = session.conversation_id;
    const timer = setInterval(() => {
      api
        .getChat(id)
        .then((fresh) => setSession(fresh))
        .catch(() => {});
    }, 2500);
    return () => clearInterval(timer);
  }, [session?.conversation_id]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [session?.messages?.length]);

  async function openByAwb(awb: string) {
    setError(null);
    setBusy(true);
    try {
      const s = await api.openChat({ awb });
      setSession(s);
    } catch (e: any) {
      setError(e.message || "Failed to open conversation");
    } finally {
      setBusy(false);
    }
  }

  async function createFreshNdr(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      const s = await api.openChat({
        reason_code: newReason,
        language: newLang || null,
        customer_name: newName || "Demo Customer",
      });
      setSession(s);
    } catch (e: any) {
      setError(e.message || "Failed to create sandbox NDR");
    } finally {
      setBusy(false);
    }
  }

  async function sendText(text: string) {
    if (!session || !text.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      const res = await api.sendChatMessage(session.conversation_id, text.trim());
      setSession((prev) =>
        prev
          ? {
              ...prev,
              state: res.state,
              language: res.language,
              outcome_action: res.outcome_action,
              taken_over_by: res.taken_over_by,
              quick_replies: res.quick_replies || [],
              messages: res.messages,
            }
          : prev
      );
    } catch (e: any) {
      setError(e.message || "Send failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleSend(e: React.FormEvent) {
    e.preventDefault();
    if (!draft.trim()) return;
    const text = draft.trim();
    setDraft("");
    await sendText(text);
  }

  return (
    <div className="chat-grid">
      <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <div className="card">
          <h3 style={{ margin: "0 0 10px" }}>Create Test Sandbox NDR</h3>
          <form onSubmit={createFreshNdr} style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            <label className="muted">NDR Reason</label>
            <select value={newReason} onChange={(e) => setNewReason(e.target.value)}>
              {REASONS.map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
            </select>
            <label className="muted">Preferred Language</label>
            <select value={newLang} onChange={(e) => setNewLang(e.target.value)}>
              <option value="">Unset (Hinglish + English opening)</option>
              <option value="en">English (en)</option>
              <option value="hi">Hindi Devanagari (hi)</option>
              <option value="ta">Tamil (ta)</option>
            </select>
            <label className="muted">Customer Name (masked in Ops)</label>
            <input value={newName} onChange={(e) => setNewName(e.target.value)} />
            <button className="btn" type="submit" disabled={busy}>
              {busy ? "Opening..." : "Start Fresh NDR Chat"}
            </button>
          </form>
        </div>

        <div className="card">
          <h3 style={{ margin: "0 0 10px" }}>Open by AWB</h3>
          <div style={{ display: "flex", gap: 6 }}>
            <input
              style={{ flex: 1 }}
              placeholder="e.g. DLV..."
              value={awbInput}
              onChange={(e) => setAwbInput(e.target.value)}
            />
            <button
              className="btn btn-secondary"
              disabled={busy || !awbInput.trim()}
              onClick={() => openByAwb(awbInput.trim())}
            >
              Open
            </button>
          </div>
          {samples.length > 0 && (
            <div style={{ marginTop: 12 }}>
              <div className="muted" style={{ marginBottom: 6 }}>
                Recent Open NDRs (masked)
              </div>
              <div style={{ maxHeight: 240, overflowY: "auto" }}>
                {samples.map((s) => (
                  <div key={s.ndr_id} className="sample-ndr-item" onClick={() => openByAwb(s.awb)}>
                    <div style={{ display: "flex", justifyContent: "space-between", fontWeight: 600, fontSize: 12 }}>
                      <span>{s.awb}</span>
                      <span>{s.brand}</span>
                    </div>
                    <div className="muted">
                      {s.reason_code} • lang: {s.preferred_language || "null"} • {s.customer_name_masked}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>

      <div>
        {error && <div className="error-banner">{error}</div>}
        <div className="phone-frame">
          <div className="wa-header">
            <div>
              <div style={{ fontWeight: 700, fontSize: 15 }}>
                {session ? `${session.brand} — ${session.awb}` : "Dellivery WhatsApp Rescue"}
              </div>
              <div style={{ fontSize: 12, opacity: 0.85 }}>
                {session
                  ? `COD Rs ${session.cod_amount} • ${session.reason_code} • lang: ${session.language}`
                  : "Pick or create an NDR on the left to start chatting"}
              </div>
            </div>
            {session && (
              <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                {session.taken_over_by && <span className="pill pill-human">Desk: {session.taken_over_by}</span>}
                <span className={`pill pill-${session.state}`}>{session.state}</span>
              </div>
            )}
          </div>

          <div className="wa-messages">
            {!session && (
              <div style={{ margin: "auto", textAlign: "center", color: "#475569", maxWidth: 380 }}>
                <div style={{ fontWeight: 700, marginBottom: 6 }}>WhatsApp-Style Customer Chat</div>
                <div style={{ fontSize: 13 }}>
                  Supports English, Hinglish, Hindi (देवनागरी), and Tamil (தமிழ்). Replies update the real TMS after explicit confirmation.
                </div>
              </div>
            )}
            {session?.messages.map((m) => (
              <div key={m.id} className={`bubble bubble-${m.sender}`}>
                {m.sender === "human_desk" && (
                  <div style={{ fontSize: 10, fontWeight: 700, color: "#0369a1", marginBottom: 3 }}>
                    NDR Desk Agent
                  </div>
                )}
                <div>{m.text}</div>
                <div className="bubble-meta">
                  {m.sender} • {m.created_at ? new Date(m.created_at).toLocaleTimeString() : ""}
                </div>
              </div>
            ))}
            <div ref={endRef} />
          </div>

          {session && session.quick_replies && session.quick_replies.length > 0 && (
            <div className="quick-replies-bar">
              {session.quick_replies.map((chip, i) => (
                <button
                  key={`${chip.kind}-${i}`}
                  type="button"
                  disabled={busy}
                  className={`chip chip-${chip.kind}`}
                  onClick={() => sendText(chip.value)}
                >
                  {chip.label}
                </button>
              ))}
            </div>
          )}

          <form className="wa-composer" onSubmit={handleSend}>
            <input
              disabled={!session || busy || session.state === "opted_out"}
              placeholder={
                !session
                  ? "Start a conversation first..."
                  : session.state === "opted_out"
                  ? "Customer opted out (STOP)"
                  : "Type customer reply (EN / Hinglish / हिंदी / தமிழ்)..."
              }
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
            />
            <button
              className="btn"
              type="submit"
              disabled={!session || busy || !draft.trim() || session.state === "opted_out"}
            >
              {busy ? "..." : "Send"}
            </button>
          </form>
        </div>
      </div>
    </div>
  );
}
