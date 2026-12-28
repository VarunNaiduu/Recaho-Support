import React, { useEffect, useRef, useState } from "react";

const ISSUE_TYPES = [
  "Application Issue",
  "Data Issue",
  "Printer Issue",
  "Training Required",
  "Setup Pending",
  "Query",
];

/**
 * Drop-in React widget for the mysnaptrade / Recaho app.
 * Pass the logged-in user's details so the bot pre-fills ticket info automatically.
 */
export default function RecahoSupportWidget({
  serverUrl = "https://support-bot.recaho.com",
  companyName = "",
  emailId = "",
  mobileNumber = "",
  authToken = "",
  getAuthToken = null,
}) {
  const [open, setOpen] = useState(false);
  const [sessionId, setSessionId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [typing, setTyping] = useState(false);
  const [pendingImage, setPendingImage] = useState(null);
  const fileRef = useRef(null);
  const bottomRef = useRef(null);
  const imageCacheRef = useRef({});

  const base = serverUrl.replace(/\/+$/, "");

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, typing]);

  useEffect(() => {
    if (!open || !sessionId) return;
    const timer = setInterval(async () => {
      try {
        const res = await fetch(`${base}/sessions/${sessionId}/events`);
        if (!res.ok) return;
        const events = await res.json();
        const ordered = events
          .filter((ev) => ev.kind === "message" && ev.data?.message)
          .map((ev) => {
            const raw = ev.data.message;
            const cleanText = raw.split("\n[Account Context:")[0];
            return {
              id: ev.id,
              role: ev.source === "customer" ? "user" : "agent",
              text: cleanText,
              image: imageCacheRef.current[raw] || null,
            };
          });

        if (ordered.length > 0) {
          const last = ordered[ordered.length - 1];
          if (last.role === "agent") setTyping(false);
          setMessages(ordered);
        }
      } catch (_) {}
    }, 350);
    return () => clearInterval(timer);
  }, [open, sessionId, base]);

  async function syncAuthToken(sid) {
    const token = typeof getAuthToken === "function" ? await getAuthToken() : authToken;
    if (!token) return;
    await fetch(`${base}/sessions/${sid}/auth`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
    });
  }

  async function ensureSession() {
    if (sessionId) return sessionId;
    const res = await fetch(`${base}/sessions`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ agent_id: "recaho-support", allow_greeting: false }),
    });
    const data = await res.json();
    setSessionId(data.id);
    await syncAuthToken(data.id).catch(() => {});
    return data.id;
  }

  async function sendText(text, imgObj = null) {
    if (!text && !imgObj) return;
    try {
      const sid = await ensureSession();
      await syncAuthToken(sid).catch(() => {});
      let attachmentNote = "";
      if (imgObj?.dataUrl) {
        const upRes = await fetch(`${base}/attachments`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            filename: imgObj.name,
            content_type: imgObj.type || "image/png",
            data_url: imgObj.dataUrl,
          }),
        });
        if (!upRes.ok) throw new Error(`Attachment upload failed (HTTP ${upRes.status})`);
        const uploaded = await upRes.json();
        attachmentNote = `\n[Attachment: ${uploaded.filename} | id=${uploaded.attachment_id}]`;
      }
      const userContext = companyName
        ? `\n[Account Context: Company=${companyName}, Email=${emailId}, Mobile=${mobileNumber}]`
        : "";
      const payload = `${text || "Attached an image"}${attachmentNote}${userContext}`;
      if (imgObj?.dataUrl) imageCacheRef.current[payload] = imgObj.dataUrl;

      setMessages((prev) => [
        ...prev,
        { id: `local-${Date.now()}`, role: "user", text: text || "Attached an image", image: imgObj?.dataUrl },
      ]);
      setTyping(true);

      const res = await fetch(`${base}/sessions/${sid}/events`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind: "message", source: "customer", message: payload }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
    } catch (err) {
      setTyping(false);
      setMessages((prev) => [
        ...prev,
        { id: `err-${Date.now()}`, role: "agent", text: `Could not reach support server (${err.message}).` },
      ]);
    }
  }

  function handleFile(e) {
    const file = e.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => setPendingImage({ name: file.name, type: file.type || "image/png", dataUrl: reader.result });
    reader.readAsDataURL(file);
  }

  async function handleSubmit(e) {
    e.preventDefault();
    const text = input.trim();
    const img = pendingImage;
    if (!text && !img) return;
    setInput("");
    setPendingImage(null);
    if (fileRef.current) fileRef.current.value = "";
    await sendText(text, img);
  }

  if (!open) {
    return (
      <button
        onClick={() => {
          setOpen(true);
          ensureSession();
        }}
        style={{
          position: "fixed",
          bottom: 24,
          right: 24,
          zIndex: 9999,
          padding: "12px 18px",
          borderRadius: 999,
          border: "none",
          background: "#2563eb",
          color: "#fff",
          fontWeight: 600,
          cursor: "pointer",
          boxShadow: "0 6px 20px rgba(37,99,235,0.35)",
        }}
      >
        Recaho Support
      </button>
    );
  }

  return (
    <div
      style={{
        position: "fixed",
        bottom: 24,
        right: 24,
        width: 380,
        height: 540,
        zIndex: 9999,
        background: "#fff",
        borderRadius: 14,
        boxShadow: "0 12px 36px rgba(0,0,0,0.18)",
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
        fontFamily: "sans-serif",
      }}
    >
      <div style={{ background: "#111827", color: "#fff", padding: "12px 16px", display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <span style={{ fontWeight: 600, fontSize: 14 }}>Recaho Support</span>
        <button onClick={() => setOpen(false)} style={{ background: "none", border: "none", color: "#9ca3af", cursor: "pointer", fontSize: 16 }}>
          ✕
        </button>
      </div>

      <div style={{ flex: 1, overflowY: "auto", padding: 14, display: "flex", flexDirection: "column", gap: 10 }}>
        <div style={{ background: "#f3f4f6", padding: "10px 12px", borderRadius: 10, fontSize: 13 }}>
          Hi{companyName ? ` (${companyName})` : ""}! Select an issue or describe your problem:
        </div>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
          {ISSUE_TYPES.map((issue) => (
            <button
              key={issue}
              type="button"
              onClick={() => sendText(`I need help with: ${issue}`)}
              style={{ padding: "6px 10px", borderRadius: 999, border: "1px solid #cbd5e1", background: "#f8fafc", fontSize: 12, cursor: "pointer" }}
            >
              {issue}
            </button>
          ))}
        </div>

        {messages.map((m) => (
          <div
            key={m.id}
            style={{
              alignSelf: m.role === "user" ? "flex-end" : "flex-start",
              background: m.role === "user" ? "#2563eb" : "#f3f4f6",
              color: m.role === "user" ? "#fff" : "#111827",
              padding: "8px 12px",
              borderRadius: 10,
              maxWidth: "82%",
              fontSize: 13,
              whiteSpace: "pre-wrap",
            }}
          >
            {m.text}
            {m.image && <img src={m.image} alt="attachment" style={{ display: "block", maxWidth: 180, borderRadius: 6, marginTop: 6 }} />}
          </div>
        ))}
        {typing && <div style={{ alignSelf: "flex-start", background: "#f3f4f6", padding: "8px 12px", borderRadius: 10, fontSize: 13, opacity: 0.6 }}>Typing...</div>}
        <div ref={bottomRef} />
      </div>

      {pendingImage && (
        <div style={{ padding: "6px 12px", borderTop: "1px solid #e5e7eb", fontSize: 12, display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <span>📎 {pendingImage.name}</span>
          <button type="button" onClick={() => setPendingImage(null)} style={{ border: "none", background: "none", cursor: "pointer" }}>Remove</button>
        </div>
      )}

      <form onSubmit={handleSubmit} style={{ display: "flex", gap: 6, padding: 10, borderTop: "1px solid #e5e7eb" }}>
        <input ref={fileRef} type="file" accept="image/*" style={{ display: "none" }} onChange={handleFile} />
        <button type="button" onClick={() => fileRef.current?.click()} style={{ padding: "8px 10px", borderRadius: 8, border: "1px solid #d1d5db", background: "#f9fafb", cursor: "pointer", fontSize: 12 }}>
          + Image
        </button>
        <input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Type your issue..."
          style={{ flex: 1, padding: "8px 10px", borderRadius: 8, border: "1px solid #d1d5db", fontSize: 13 }}
        />
        <button type="submit" style={{ padding: "8px 14px", borderRadius: 8, border: "none", background: "#2563eb", color: "#fff", fontWeight: 600, cursor: "pointer", fontSize: 13 }}>
          Send
        </button>
      </form>
    </div>
  );
}
