import React, { useEffect, useState } from "react";
import { api } from "../api";

interface BrandRow {
  brand: string;
  tone: string;
  allowed_actions: string[];
  languages: string[];
  voice_enabled: boolean;
  effective_voice_active?: boolean;
}

const ALL_ACTIONS = ["reattempt", "address_update", "prepaid", "rto"];
const ALL_LANGS = ["en", "hinglish", "hi", "ta"];
const ALL_REASONS = [
  "CUSTOMER_NOT_REACHABLE",
  "ADDRESS_ISSUE",
  "FUTURE_DELIVERY_REQUESTED",
  "COD_NOT_READY",
  "CUSTOMER_REFUSED",
];

export default function BrandSettings({ evalHooks }: { evalHooks: boolean }) {
  const [brands, setBrands] = useState<BrandRow[]>([]);
  const [selected, setSelected] = useState<BrandRow | null>(null);
  const [previewLang, setPreviewLang] = useState<string>("en");
  const [previewReason, setPreviewReason] = useState<string>("CUSTOMER_NOT_REACHABLE");
  const [previewText, setPreviewText] = useState<string>("");
  const [saving, setSaving] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .opsBrands()
      .then((res) => {
        const list = res.brands || [];
        setBrands(list);
        if (list.length > 0) setSelected(list[0]);
      })
      .catch((e: any) => setError(e.message || "Failed to load brands"));
  }, []);

  useEffect(() => {
    if (!selected) return;
    api
      .opsPreviewBrand({
        brand: selected.brand,
        tone: selected.tone,
        reason_code: previewReason,
        preferred_language: previewLang === "null" ? null : previewLang,
      })
      .then((r) => setPreviewText(r.opening_preview || ""))
      .catch(() => {});
  }, [selected?.brand, selected?.tone, previewReason, previewLang]);

  function toggleItem(field: "allowed_actions" | "languages", value: string) {
    if (!selected) return;
    const cur = selected[field];
    const next = cur.includes(value) ? cur.filter((x) => x !== value) : [...cur, value];
    if (field === "languages" && next.length === 0) return;
    setSelected({ ...selected, [field]: next });
  }

  async function handleSave() {
    if (!selected) return;
    setSaving(true);
    setStatusMsg(null);
    setError(null);
    try {
      const updated = await api.opsUpdateBrand(selected.brand, {
        tone: selected.tone,
        allowed_actions: selected.allowed_actions,
        languages: selected.languages,
        voice_enabled: selected.voice_enabled,
      });
      setBrands((prev) => prev.map((b) => (b.brand === updated.brand ? { ...b, ...updated } : b)));
      setSelected({ ...selected, ...updated });
      setStatusMsg(`Saved settings for ${updated.brand}`);
    } catch (e: any) {
      setError(e.message || "Save failed");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="ops-split">
      <div className="card" style={{ padding: 0, overflow: "hidden" }}>
        <div style={{ padding: "10px 12px", borderBottom: "1px solid var(--border)", fontWeight: 700, fontSize: 13 }}>
          Brands ({brands.length})
        </div>
        <div className="conv-list">
          {brands.map((b) => (
            <div
              key={b.brand}
              className={`conv-row ${selected?.brand === b.brand ? "selected" : ""}`}
              onClick={() => {
                setSelected(b);
                setStatusMsg(null);
              }}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <strong>{b.brand}</strong>
                <span className="pill pill-neutral">{b.tone}</span>
              </div>
              <div className="muted" style={{ marginTop: 2 }}>
                Actions: {b.allowed_actions.join(", ")} • Voice: {b.voice_enabled ? "ON" : "OFF"}
              </div>
            </div>
          ))}
        </div>
      </div>

      <div className="card">
        {error && <div className="error-banner">{error}</div>}
        {statusMsg && <div className="info-banner">{statusMsg}</div>}
        {!selected ? (
          <div className="muted">Select a brand to edit.</div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <h3 style={{ margin: 0 }}>{selected.brand} Settings</h3>
              <button className="btn" onClick={handleSave} disabled={saving}>
                {saving ? "Saving..." : "Save Brand Settings"}
              </button>
            </div>

            <div>
              <label className="muted" style={{ display: "block", marginBottom: 4 }}>
                Tone
              </label>
              <select
                value={selected.tone}
                onChange={(e) => setSelected({ ...selected, tone: e.target.value })}
              >
                <option value="friendly">Friendly</option>
                <option value="warm">Warm</option>
                <option value="formal">Formal</option>
              </select>
            </div>

            <div>
              <label className="muted" style={{ display: "block", marginBottom: 6 }}>
                Allowed Actions
              </label>
              <div style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
                {ALL_ACTIONS.map((act) => (
                  <label key={act} style={{ display: "flex", alignItems: "center", gap: 5, fontSize: 13 }}>
                    <input
                      type="checkbox"
                      checked={selected.allowed_actions.includes(act)}
                      onChange={() => toggleItem("allowed_actions", act)}
                    />
                    {act}
                  </label>
                ))}
              </div>
            </div>

            <div>
              <label className="muted" style={{ display: "block", marginBottom: 6 }}>
                Supported Languages
              </label>
              <div style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
                {ALL_LANGS.map((l) => (
                  <label key={l} style={{ display: "flex", alignItems: "center", gap: 5, fontSize: 13 }}>
                    <input
                      type="checkbox"
                      checked={selected.languages.includes(l)}
                      onChange={() => toggleItem("languages", l)}
                    />
                    {l}
                  </label>
                ))}
              </div>
            </div>

            <div>
              <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13, fontWeight: 600 }}>
                <input
                  type="checkbox"
                  checked={selected.voice_enabled}
                  onChange={(e) => setSelected({ ...selected, voice_enabled: e.target.checked })}
                />
                Voice Follow-Up Enabled for Non-Responders
              </label>
              <div className="muted" style={{ marginTop: 4 }}>
                {evalHooks
                  ? "Runtime voice is strictly OFF while EVAL_HOOKS=1 (and Bonus #5 telephony is not enabled)."
                  : "Requires FEATURE_VOICE_FOLLOWUP=1 and configured telephony allowlist to place calls."}
              </div>
            </div>

            <div style={{ background: "#f8fafc", border: "1px solid var(--border)", borderRadius: 10, padding: 12 }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8, marginBottom: 8 }}>
                <strong style={{ fontSize: 13 }}>Opening Message Preview</strong>
                <div style={{ display: "flex", gap: 6 }}>
                  <select value={previewReason} onChange={(e) => setPreviewReason(e.target.value)}>
                    {ALL_REASONS.map((r) => (
                      <option key={r} value={r}>{r}</option>
                    ))}
                  </select>
                  <select value={previewLang} onChange={(e) => setPreviewLang(e.target.value)}>
                    <option value="null">Unset (Hinglish + English)</option>
                    <option value="en">English (en)</option>
                    <option value="hinglish">Hinglish</option>
                    <option value="hi">Hindi Devanagari (hi)</option>
                    <option value="ta">Tamil (ta)</option>
                  </select>
                </div>
              </div>
              <div className="bubble bubble-agent" style={{ maxWidth: "100%" }}>
                {previewText || "Loading preview..."}
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
