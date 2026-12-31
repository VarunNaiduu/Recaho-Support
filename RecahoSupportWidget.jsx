import React, { useEffect, useRef, useState } from "react";

const ISSUE_TYPES = [
  "Application Issue",
  "Data Issue",
  "Printer Issue",
  "Training Required",
  "Setup Pending",
  "Query",
];

const MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024;
const ALLOWED_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);

function stripInternalTags(raw) {
  return String(raw || "")
    .split("\n[Account Context:")[0]
    .replace(/\n\[Attachment:[^\]]*\| id=[^\]]*\]/g, "")
    .trim();
}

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
  const [errorNotice, setErrorNotice] = useState("");
  const fileRef = useRef(null);
  const bottomRef = useRef(null);
  const listRef = useRef(null);
  const imageCacheRef = useRef({});
  const sessionIdRef = useRef(null);
  const sessionPromiseRef = useRef(null);
  const seenAgentIdsRef = useRef(new Set());
  const awaitingReplyRef = useRef(false);
  const lastSignatureRef = useRef("");

  const base = serverUrl.replace(/\/+$/, "");

  useEffect(() => {
    const el = listRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (distanceFromBottom < 120) {
      bottomRef.current?.scrollIntoView({ behavior: "smooth" });
    }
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
            const role = ev.source === "customer" ? "user" : "agent";
            return {
              id: ev.id,
              role,
              text: role === "user" ? stripInternalTags(raw) : raw,
              image: imageCacheRef.current[raw] || null,
            };
          });

        if (ordered.length === 0) return;

        let sawNewAgentMsg = false;
        for (const m of ordered) {
          if (m.role === "agent" && !seenAgentIdsRef.current.has(m.id)) {
            seenAgentIdsRef.current.add(m.id);
            sawNewAgentMsg = true;
          }
        }
        if (sawNewAgentMsg && awaitingReplyRef.current) {
          awaitingReplyRef.current = false;
          setTyping(false);
        }

        const sig = ordered.map((m) => `${m.id}:${m.text.length}:${m.image ? 1 : 0}`).join("|");
        if (sig !== lastSignatureRef.current) {
          lastSignatureRef.current = sig;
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
    if (sessionIdRef.current) return sessionIdRef.current;
    if (sessionPromiseRef.current) return sessionPromiseRef.current;

    sessionPromiseRef.current = (async () => {
      const res = await fetch(`${base}/sessions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agent_id: "recaho-support", allow_greeting: false }),
      });
      if (!res.ok) throw new Error(`Failed to start session (HTTP ${res.status})`);
      const data = await res.json();
      if (!data?.id) throw new Error("Invalid session response from server");
      sessionIdRef.current = data.id;
      seenAgentIdsRef.current = new Set();
      awaitingReplyRef.current = false;
      lastSignatureRef.current = "";
      setSessionId(data.id);
      await syncAuthToken(data.id).catch(() => {});
      return data.id;
    })();

    try {
      return await sessionPromiseRef.current;
    } finally {
      sessionPromiseRef.current = null;
    }
  }

  async function sendText(text, imgObj = null) {
    if (!text && !imgObj) return;
    setErrorNotice("");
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

      awaitingReplyRef.current = true;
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
      awaitingReplyRef.current = false;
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
    const rawMime = (file.type || "").toLowerCase();
    const mime = rawMime === "image/jpg" ? "image/jpeg" : rawMime;
    if (!ALLOWED_IMAGE_TYPES.has(mime)) {
      setErrorNotice("Please select a PNG, JPEG, GIF, or WEBP image.");
      e.target.value = "";
      return;
    }
    if (file.size > MAX_ATTACHMENT_BYTES) {
      setErrorNotice("Image exceeds the 5 MB limit.");
      e.target.value = "";
      return;
    }
    setErrorNotice("");
    const reader = new FileReader();
    reader.onload = () => setPendingImage({ name: file.name, type: mime, dataUrl: reader.result });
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
          ensureSession().catch((err) => setErrorNotice(err.message));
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

      <div ref={listRef} style={{ flex: 1, overflowY: "auto", padding: 14, display: "flex", flexDirection: "column", gap: 10 }}>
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

      {errorNotice && (
        <div style={{ padding: "6px 12px", borderTop: "1px solid #fecaca", background: "#fef2f2", color: "#b91c1c", fontSize: 12 }}>
          {errorNotice}
        </div>
      )}

      {pendingImage && (
        <div style={{ padding: "6px 12px", borderTop: "1px solid #e5e7eb", fontSize: 12, display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <span>📎 {pendingImage.name}</span>
          <button
            type="button"
            onClick={() => {
              setPendingImage(null);
              if (fileRef.current) fileRef.current.value = "";
            }}
            style={{ border: "none", background: "none", cursor: "pointer" }}
          >
            Remove
          </button>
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
