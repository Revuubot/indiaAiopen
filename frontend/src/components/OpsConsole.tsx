import React, { useCallback, useEffect, useState } from "react";
import { api, getOpsToken, OpsConversationRow, OpsMetrics, setOpsToken } from "../api";
import BrandSettings from "./BrandSettings";

export default function OpsConsole() {
  const [authedUser, setAuthedUser] = useState<string | null>(null);
  const [features, setFeatures] = useState<Record<string, boolean>>({});
  const [evalHooksFlag, setEvalHooksFlag] = useState(true);
  const [opsView, setOpsView] = useState<"queue" | "brands">("queue");
  const [checkingAuth, setCheckingAuth] = useState(true);
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [loginError, setLoginError] = useState<string | null>(null);

  const [metrics, setMetrics] = useState<OpsMetrics | null>(null);
  const [rows, setRows] = useState<OpsConversationRow[]>([]);
  const [facets, setFacets] = useState<any>({ brands: [], reasons: [], statuses: [], languages: [] });
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<any | null>(null);

  // Filters
  const [statusFilter, setStatusFilter] = useState("");
  const [reasonFilter, setReasonFilter] = useState("");
  const [brandFilter, setBrandFilter] = useState("");
  const [langFilter, setLangFilter] = useState("");
  const [search, setSearch] = useState("");

  const [deskReply, setDeskReply] = useState("");
  const [busyAction, setBusyAction] = useState(false);
  const [pollStatus, setPollStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [demoResult, setDemoResult] = useState<any | null>(null);
  const [demoRunning, setDemoRunning] = useState(false);

  useEffect(() => {
    if (!getOpsToken()) {
      setCheckingAuth(false);
      return;
    }
    api
      .opsMe()
      .then((me) => {
        setAuthedUser(me.username);
        setFeatures(me.features || {});
        setEvalHooksFlag(Boolean(me.eval_hooks));
      })
      .catch(() => setOpsToken(null))
      .finally(() => setCheckingAuth(false));
  }, []);

  const loadListAndMetrics = useCallback(async () => {
    if (!authedUser) return;
    try {
      const [listRes, mRes] = await Promise.all([
        api.opsConversations({
          status: statusFilter,
          reason: reasonFilter,
          brand: brandFilter,
          language: langFilter,
          search,
        }),
        api.opsMetrics(),
      ]);
      setRows(listRes.items);
      setFacets(listRes.facets);
      setMetrics(mRes);
    } catch (e: any) {
      if (e.status === 401) {
        setOpsToken(null);
        setAuthedUser(null);
      } else {
        setError(e.message || "Failed to load ops data");
      }
    }
  }, [authedUser, statusFilter, reasonFilter, brandFilter, langFilter, search]);

  const loadDetail = useCallback(async (id: string) => {
    try {
      const d = await api.opsConversationDetail(id);
      setDetail(d);
    } catch (e: any) {
      setError(e.message || "Failed to load conversation detail");
    }
  }, []);

  useEffect(() => {
    loadListAndMetrics();
  }, [loadListAndMetrics]);

  useEffect(() => {
    if (!authedUser) return;
    const t = setInterval(() => {
      loadListAndMetrics();
      if (selectedId) loadDetail(selectedId);
    }, 4000);
    return () => clearInterval(t);
  }, [authedUser, loadListAndMetrics, selectedId, loadDetail]);

  useEffect(() => {
    if (selectedId) loadDetail(selectedId);
  }, [selectedId, loadDetail]);

  async function handleLogin(e: React.FormEvent) {
    e.preventDefault();
    setLoginError(null);
    try {
      const res = await api.opsLogin(username, password);
      setOpsToken(res.access_token);
      setAuthedUser(res.username);
      setPassword("");
      api.opsMe().then((me) => {
        setFeatures(me.features || {});
        setEvalHooksFlag(Boolean(me.eval_hooks));
      }).catch(() => {});
    } catch (e: any) {
      setLoginError(e.message || "Login failed");
    }
  }

  function handleLogout() {
    setOpsToken(null);
    setAuthedUser(null);
    setDetail(null);
    setSelectedId(null);
  }

  async function handleTakeover() {
    if (!selectedId) return;
    setBusyAction(true);
    try {
      await api.opsTakeover(selectedId);
      await Promise.all([loadDetail(selectedId), loadListAndMetrics()]);
    } catch (e: any) {
      setError(e.message);
    } finally {
      setBusyAction(false);
    }
  }

  async function handleRelease() {
    if (!selectedId) return;
    setBusyAction(true);
    try {
      await api.opsRelease(selectedId);
      await Promise.all([loadDetail(selectedId), loadListAndMetrics()]);
    } catch (e: any) {
      setError(e.message);
    } finally {
      setBusyAction(false);
    }
  }

  async function handleDeskReply(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedId || !deskReply.trim()) return;
    setBusyAction(true);
    try {
      await api.opsReply(selectedId, deskReply.trim());
      setDeskReply("");
      await Promise.all([loadDetail(selectedId), loadListAndMetrics()]);
    } catch (e: any) {
      setError(e.message);
    } finally {
      setBusyAction(false);
    }
  }

  async function handleManualPoll() {
    setBusyAction(true);
    setPollStatus(null);
    try {
      const r = await api.opsPoll();
      setPollStatus(`Polled ${r.pages_fetched} pages (${r.newly_ingested} new, ${r.duplicates_skipped} dupes)`);
      await loadListAndMetrics();
    } catch (e: any) {
      setError(e.message);
    } finally {
      setBusyAction(false);
    }
  }

  async function handleRunFailureDemo(faultType: "lost_response" | "http_500" | "http_429") {
    setDemoRunning(true);
    setError(null);
    try {
      const r = await api.opsFailureDemo(faultType);
      setDemoResult(r);
    } catch (e: any) {
      setError(e.message || "Failure demo error");
    } finally {
      setDemoRunning(false);
    }
  }

  if (checkingAuth) return <div className="muted">Checking session...</div>;

  if (!authedUser) {
    return (
      <div className="card login-box">
        <h2 style={{ margin: "0 0 6px" }}>NDR Ops Console Login</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Protected desk view. Customer phone numbers and addresses are always masked.
        </p>
        {loginError && <div className="error-banner">{loginError}</div>}
        <form onSubmit={handleLogin} style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <input placeholder="Username" value={username} onChange={(e) => setUsername(e.target.value)} required />
          <input
            type="password"
            placeholder="Password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
          <button className="btn" type="submit">
            Sign In
          </button>
        </form>
      </div>
    );
  }

  const conv = detail?.conversation;

  return (
    <div>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
        <div>
          <h2 style={{ margin: 0, fontSize: 19 }}>NDR Desk & Ops Console</h2>
          <div className="muted">Signed in as {authedUser} • PII strictly masked</div>
        </div>
        <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
          {features.brand_settings && (
            <>
              <button
                className={`btn ${opsView === "queue" ? "" : "btn-secondary"}`}
                onClick={() => setOpsView("queue")}
              >
                Queue & Metrics
              </button>
              <button
                className={`btn ${opsView === "brands" ? "" : "btn-secondary"}`}
                onClick={() => setOpsView("brands")}
              >
                Brand Settings
              </button>
            </>
          )}
          {pollStatus && <span className="muted">{pollStatus}</span>}
          <button className="btn btn-secondary" onClick={handleManualPoll} disabled={busyAction}>
            Poll TMS Now
          </button>
          <button className="btn btn-secondary" onClick={loadListAndMetrics}>
            Refresh
          </button>
          <button className="btn btn-secondary" onClick={handleLogout}>
            Sign Out
          </button>
        </div>
      </div>

      {error && <div className="error-banner">{error}</div>}

      {opsView === "brands" && features.brand_settings ? (
        <BrandSettings evalHooks={evalHooksFlag} />
      ) : (
      <>
      {metrics && (
        <>
          <div className="metrics-grid">
            <div className="metric-card">
              <div className="metric-label">Contacted</div>
              <div className="metric-value">{metrics.contacted}</div>
              <div className="metric-sub">Active: {metrics.active} • Handed off: {metrics.handed_off}</div>
            </div>
            <div className="metric-card">
              <div className="metric-label">Resolved (TMS Written)</div>
              <div className="metric-value">{metrics.resolved}</div>
              <div className="metric-sub">Opt-out: {metrics.opted_out} • Closed: {metrics.closed}</div>
            </div>
            <div className="metric-card">
              <div className="metric-label">Outcome-Captured %</div>
              <div className="metric-value">{metrics.outcome_captured_pct}%</div>
              <div className="metric-sub">Not labeled "rescued"</div>
            </div>
            <div className="metric-card">
              <div className="metric-label">Median Resolve Time</div>
              <div className="metric-value">
                {metrics.median_time_to_resolve_minutes !== null
                  ? `${metrics.median_time_to_resolve_minutes}m`
                  : "—"}
              </div>
              <div className="metric-sub">Chat open → confirmed TMS write</div>
            </div>
            <div className="metric-card">
              <div className="metric-label">Cost / Outcome (INR)</div>
              <div className="metric-value">₹{metrics.cost_per_outcome_inr.toFixed(4)}</div>
              <div className="metric-sub">
                Total: ₹{metrics.total_cost_inr.toFixed(4)} ({metrics.total_tokens.toLocaleString()} tok)
              </div>
            </div>
          </div>
          <div className="info-banner">{metrics.note}</div>
        </>
      )}

      {features.failure_demo && (
        <div className="card" style={{ marginBottom: 14, borderColor: "#f59e0b" }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8 }}>
            <div>
              <strong>Failure Injection Demo Panel</strong>{" "}
              <span className="pill pill-neutral">Demo Tenant Only</span>
              <div className="muted">
                Creates a fresh sandbox NDR, injects a fault in our TMS client, and verifies exactly 1 booking on TMS.
              </div>
            </div>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              <button className="btn btn-warn" disabled={demoRunning} onClick={() => handleRunFailureDemo("lost_response")}>
                {demoRunning ? "Running..." : "Inject Lost Response"}
              </button>
              <button className="btn btn-danger" disabled={demoRunning} onClick={() => handleRunFailureDemo("http_500")}>
                Inject HTTP 500
              </button>
              <button className="btn btn-secondary" disabled={demoRunning} onClick={() => handleRunFailureDemo("http_429")}>
                Inject HTTP 429
              </button>
            </div>
          </div>
          {demoResult && (
            <div style={{ marginTop: 10, padding: 10, background: "#f8fafc", borderRadius: 8, fontSize: 12 }}>
              <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                <strong>AWB: {demoResult.awb}</strong>
                <span className="pill pill-neutral">Fault: {demoResult.fault_type}</span>
                <span className={demoResult.exactly_one_booking ? "pill pill-resolved" : "pill pill-closed"}>
                  {demoResult.exactly_one_booking
                    ? `EXACTLY 1 BOOKING VERIFIED (${demoResult.tms_bookings_count})`
                    : `BOOKINGS: ${demoResult.tms_bookings_count}`}
                </span>
                <span>Attempts: {demoResult.attempts}</span>
                <span>Timeline Verified: {String(demoResult.verified_via_timeline)}</span>
              </div>
              <div className="muted" style={{ marginTop: 4 }}>
                Idempotency-Key: <code>{demoResult.idempotency_key}</code>
              </div>
              <div className="muted" style={{ marginTop: 4 }}>
                TMS Timeline: {JSON.stringify(demoResult.tms_timeline)}
              </div>
            </div>
          )}
        </div>
      )}

      <div className="filters-bar">
        <input
          placeholder="Search AWB / NDR ID..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          style={{ minWidth: 180 }}
        />
        <select value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
          <option value="">All Statuses</option>
          {(facets.statuses || []).map((s: string) => (
            <option key={s} value={s}>{s}</option>
          ))}
        </select>
        <select value={reasonFilter} onChange={(e) => setReasonFilter(e.target.value)}>
          <option value="">All Reasons</option>
          {(facets.reasons || []).map((r: string) => (
            <option key={r} value={r}>{r}</option>
          ))}
        </select>
        <select value={brandFilter} onChange={(e) => setBrandFilter(e.target.value)}>
          <option value="">All Brands</option>
          {(facets.brands || []).map((b: string) => (
            <option key={b} value={b}>{b}</option>
          ))}
        </select>
        <select value={langFilter} onChange={(e) => setLangFilter(e.target.value)}>
          <option value="">All Languages</option>
          {(facets.languages || []).map((l: string) => (
            <option key={l} value={l}>{l}</option>
          ))}
        </select>
        {(statusFilter || reasonFilter || brandFilter || langFilter || search) && (
          <button
            className="btn btn-secondary"
            onClick={() => {
              setStatusFilter("");
              setReasonFilter("");
              setBrandFilter("");
              setLangFilter("");
              setSearch("");
            }}
          >
            Clear
          </button>
        )}
      </div>

      <div className="ops-split">
        <div className="card" style={{ padding: 0, overflow: "hidden" }}>
          <div style={{ padding: "10px 12px", borderBottom: "1px solid var(--border)", fontWeight: 700, fontSize: 13 }}>
            Conversations ({rows.length})
          </div>
          <div className="conv-list">
            {rows.length === 0 && (
              <div style={{ padding: 20 }} className="muted">
                No conversations yet. Open one in Customer Chat or run eval hooks.
              </div>
            )}
            {rows.map((r) => (
              <div
                key={r.id}
                className={`conv-row ${selectedId === r.id ? "selected" : ""}`}
                onClick={() => setSelectedId(r.id)}
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6 }}>
                  <strong style={{ fontSize: 13 }}>{r.awb}</strong>
                  <div style={{ display: "flex", gap: 4 }}>
                    {r.taken_over_by && <span className="pill pill-human">HUMAN</span>}
                    <span className={`pill pill-${r.state}`}>{r.state}</span>
                  </div>
                </div>
                <div className="muted" style={{ marginTop: 3 }}>
                  {r.brand} • {r.reason_code} • lang: {r.language}
                </div>
                <div className="muted" style={{ marginTop: 2 }}>
                  {r.customer_name_masked} ({r.customer_phone_masked}) • {r.outcome_action || "in progress"}
                </div>
              </div>
            ))}
          </div>
        </div>

        <div className="card">
          {!conv ? (
            <div className="muted" style={{ padding: 30, textAlign: "center" }}>
              Select a conversation on the left to inspect masked transcript, take over, and view per-shipment timeline.
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
              <div style={{ display: "flex", justifyContent: "space-between", flexWrap: "wrap", gap: 10 }}>
                <div>
                  <h3 style={{ margin: 0 }}>
                    {conv.awb} <span className="muted">({conv.ndr_id})</span>
                  </h3>
                  <div className="muted">
                    {conv.brand} • COD Rs {conv.cod_amount} • {conv.reason_code} • {conv.customer_name_masked} (
                    {conv.customer_phone_masked}) • {conv.city}
                  </div>
                </div>
                <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                  <span className={`pill pill-${conv.state}`}>{conv.state}</span>
                  {conv.taken_over_by ? (
                    <button className="btn btn-secondary" onClick={handleRelease} disabled={busyAction}>
                      Release ({conv.taken_over_by})
                    </button>
                  ) : (
                    <button className="btn btn-warn" onClick={handleTakeover} disabled={busyAction}>
                      Take Over Conversation
                    </button>
                  )}
                </div>
              </div>

              <div
                style={{
                  background: "#f8fafc",
                  border: "1px solid var(--border)",
                  borderRadius: 10,
                  padding: 12,
                  maxHeight: 280,
                  overflowY: "auto",
                  display: "flex",
                  flexDirection: "column",
                  gap: 8,
                }}
              >
                {(detail.messages || []).map((m: any) => (
                  <div key={m.id} className={`bubble bubble-${m.sender}`} style={{ maxWidth: "86%" }}>
                    <div style={{ fontSize: 10, fontWeight: 700, color: "#475569", marginBottom: 2 }}>
                      {m.sender.toUpperCase()}
                    </div>
                    <div>{m.text}</div>
                  </div>
                ))}
              </div>

              <form onSubmit={handleDeskReply} style={{ display: "flex", gap: 8 }}>
                <input
                  style={{ flex: 1 }}
                  disabled={conv.state === "opted_out" || busyAction}
                  placeholder={
                    conv.state === "opted_out"
                      ? "Customer opted out — messaging blocked"
                      : "Send human desk reply (auto-enables takeover & silences agent)..."
                  }
                  value={deskReply}
                  onChange={(e) => setDeskReply(e.target.value)}
                />
                <button
                  className="btn"
                  type="submit"
                  disabled={!deskReply.trim() || conv.state === "opted_out" || busyAction}
                >
                  Send as Desk
                </button>
              </form>

              {detail.handoff_card && (
                <div
                  style={{
                    background: "#fff7ed",
                    border: "1px solid #fdba74",
                    borderRadius: 10,
                    padding: 12,
                    fontSize: 12,
                  }}
                >
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 6 }}>
                    <h4 style={{ margin: 0, fontSize: 13, color: "#9a3412" }}>Desk Handoff Card</h4>
                    <span className="pill pill-neutral">From Stored State • No LLM</span>
                  </div>
                  <div>
                    <strong>Reason:</strong> {detail.handoff_card.reason}{" "}
                    {detail.handoff_card.courier_remark ? `(${detail.handoff_card.courier_remark})` : ""}
                  </div>
                  <div>
                    <strong>Collected:</strong>{" "}
                    {Object.keys(detail.handoff_card.collected || {}).length > 0
                      ? JSON.stringify(detail.handoff_card.collected)
                      : "None yet"}
                  </div>
                  <div>
                    <strong>Missing:</strong>{" "}
                    {(detail.handoff_card.missing || []).length > 0
                      ? detail.handoff_card.missing.join(", ")
                      : "None"}
                  </div>
                  <div>
                    <strong>Why handed off:</strong> {detail.handoff_card.why_handed_off}
                  </div>
                  <div style={{ marginTop: 4, color: "#7c2d12" }}>
                    <strong>Suggested next step:</strong> {detail.handoff_card.suggested_next_step}
                  </div>
                </div>
              )}

              {detail.decision_trail && detail.decision_trail.length > 0 && (
                <div
                  style={{
                    background: "#f0fdfa",
                    border: "1px solid #99f6e4",
                    borderRadius: 10,
                    padding: 12,
                  }}
                >
                  <h4 style={{ margin: "0 0 8px", fontSize: 13, color: "#115e59" }}>
                    Why This Write? (Decision Trail)
                  </h4>
                  {detail.decision_trail.map((w: any) => (
                    <div
                      key={w.outbox_id}
                      style={{
                        background: "#fff",
                        border: "1px solid #ccfbf1",
                        borderRadius: 8,
                        padding: 10,
                        marginBottom: 8,
                        fontSize: 12,
                      }}
                    >
                      <div style={{ display: "flex", justifyContent: "space-between", fontWeight: 700 }}>
                        <span>
                          Action: {w.action} ({w.status})
                        </span>
                        <span>
                          HTTP {w.tms_response?.status_code} • Attempts: {w.attempts}
                          {w.tms_response?.verified_via_timeline ? " • Timeline Verified" : ""}
                        </span>
                      </div>
                      <div className="muted" style={{ marginTop: 4 }}>
                        <strong>Customer (masked):</strong> {(w.customer_messages_masked || []).join(" → ")}
                      </div>
                      <div className="muted">
                        <strong>Extracted intent:</strong> {JSON.stringify(w.extracted_intent)}
                      </div>
                      <div className="muted">
                        <strong>Validations:</strong> {(w.validations || []).join(", ") || "—"}
                      </div>
                      <div className="muted">
                        <strong>Confirmation:</strong> {w.confirmation}
                      </div>
                      <div className="muted">
                        <strong>Idempotency-Key:</strong> <code>{w.idempotency_key}</code>
                      </div>
                      <div className="muted">
                        <strong>TMS Response (masked):</strong> {JSON.stringify(w.tms_response?.body)}
                      </div>
                    </div>
                  ))}
                </div>
              )}

              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 14 }}>
                <div>
                  <h4 style={{ margin: "0 0 8px", fontSize: 13 }}>Per-Shipment Audit & Outbox Timeline</h4>
                  <div className="timeline-list">
                    {(detail.timeline || []).map((ev: any) => (
                      <div key={ev.id} className="timeline-item">
                        <strong>{ev.event_type}</strong>{" "}
                        <span className="muted">{ev.at ? new Date(ev.at).toLocaleTimeString() : ""}</span>
                        <div className="muted">{JSON.stringify(ev.detail)}</div>
                      </div>
                    ))}
                    {(detail.outbox || []).map((ob: any) => (
                      <div key={ob.id} className="timeline-item tms">
                        <strong>
                          OUTBOX: {ob.action} [{ob.status}]
                        </strong>
                        <div className="muted">
                          key={ob.idempotency_key.slice(0, 12)}… • attempts={ob.attempts} • http={ob.response_status} •
                          timeline_verified={String(ob.verified_via_timeline)}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>

                <div>
                  <h4 style={{ margin: "0 0 8px", fontSize: 13 }}>
                    Live TMS Shipment Timeline {detail.tms_status ? `(${detail.tms_status})` : ""}
                  </h4>
                  <div className="timeline-list">
                    {(detail.tms_timeline || []).length === 0 ? (
                      <div className="muted">No live TMS timeline fetched.</div>
                    ) : (
                      detail.tms_timeline.map((ev: any, idx: number) => (
                        <div key={idx} className="timeline-item tms">
                          <strong>{ev.event_type}</strong>{" "}
                          <span className="muted">{ev.at ? new Date(ev.at).toLocaleTimeString() : ""}</span>
                          <div className="muted">{ev.detail}</div>
                        </div>
                      ))
                    )}
                  </div>
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
      </>
      )}
    </div>
  );
}
