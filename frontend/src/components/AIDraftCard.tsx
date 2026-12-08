import { useState } from "react";
import { AIDraftResult, ApiError, Newsletters } from "../api";

/**
 * At review: rewrite the draft with the configured LLM, or copy a prompt into
 * your own ChatGPT / Claude / Gemini and paste the reply back ($0 extra).
 */
export default function AIDraftCard({
  newsletterId,
  writtenBy,
  onUpdated,
}: {
  newsletterId: string;
  writtenBy: string | null;
  onUpdated: () => void;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const [manual, setManual] = useState(false);
  const [prompt, setPrompt] = useState<string | null>(null);
  const [reply, setReply] = useState("");

  function done(r: AIDraftResult, how: string) {
    setMsg({
      kind: "ok",
      text: `${how}: ${r.fields_applied} fields updated (draft v${r.version})${
        r.visuals_refreshed ? "; carousel and cards re-rendered" : ""
      }.`,
    });
    onUpdated();
  }

  async function rewriteNow() {
    setBusy("rewrite");
    setMsg(null);
    try {
      done(await Newsletters.aiRewrite(newsletterId), "Rewritten with AI");
    } catch (err) {
      setMsg({ kind: "err", text: err instanceof ApiError ? err.message : "AI rewrite failed" });
    } finally {
      setBusy(null);
    }
  }

  async function copyPrompt() {
    setBusy("prompt");
    setMsg(null);
    try {
      const p = prompt ?? (await Newsletters.aiPrompt(newsletterId)).prompt;
      setPrompt(p);
      try {
        await navigator.clipboard.writeText(p);
        setMsg({ kind: "ok", text: "Prompt copied. Paste it into ChatGPT, Claude or Gemini, then paste the reply below." });
      } catch {
        setMsg({ kind: "ok", text: "Select the prompt below and copy it into your chat app." });
      }
    } catch (err) {
      setMsg({ kind: "err", text: err instanceof ApiError ? err.message : "Could not build the prompt" });
    } finally {
      setBusy(null);
    }
  }

  async function applyReply() {
    setBusy("apply");
    setMsg(null);
    try {
      done(await Newsletters.importAiDraft(newsletterId, reply), "Reply applied");
      setReply("");
    } catch (err) {
      setMsg({ kind: "err", text: err instanceof ApiError ? err.message : "Could not apply the reply" });
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="card">
      <div className="row" style={{ marginBottom: 6 }}>
        <h2 style={{ margin: 0 }}>AI draft</h2>
        <span className={`pub-chip ${writtenBy ? "pub-live" : "pub-sim"}`}>
          {writtenBy ? `written by ${writtenBy}` : "template text"}
        </span>
      </div>
      <p className="muted" style={{ marginTop: 6 }}>
        Rewrite every section from the collected sources. Links always come from the sources and are never
        invented by the AI.
      </p>
      {msg && (
        <div className={msg.kind === "err" ? "error-banner" : "notice"} style={{ marginBottom: 12 }}>
          {msg.text}
        </div>
      )}
      <div className="row">
        <button className="btn btn-primary" disabled={!!busy} onClick={rewriteNow} title="Uses the LLM set in Settings">
          {busy === "rewrite" ? <span className="spin" /> : "✨ Rewrite with AI"}
        </button>
        <button className="btn" disabled={!!busy} onClick={() => setManual((m) => !m)}>
          {manual ? "Hide" : "Use my ChatGPT / Claude / Gemini"}
        </button>
      </div>

      {manual && (
        <div style={{ marginTop: 16 }}>
          <ol className="muted steps">
            <li>Copy the prompt and paste it into a new chat in your chat app.</li>
            <li>Copy the whole reply (the JSON) and paste it below.</li>
            <li>Click <b>Apply reply</b>. The draft updates and the carousel and cards are re-rendered.</li>
          </ol>
          <div className="row" style={{ marginBottom: 10 }}>
            <button className="btn btn-sm" disabled={!!busy} onClick={copyPrompt}>
              {busy === "prompt" ? <span className="spin" /> : "📋 Copy prompt"}
            </button>
          </div>
          {prompt && <textarea className="prompt-box" readOnly value={prompt} onFocus={(e) => e.target.select()} />}
          <div className="field" style={{ marginTop: 10 }}>
            <label>Paste the reply here</label>
            <textarea
              value={reply}
              onChange={(e) => setReply(e.target.value)}
              placeholder='{"executive_summary": "...", "top_stories": [...], ...}'
              rows={8}
            />
          </div>
          <button className="btn btn-green" disabled={!!busy || reply.trim().length < 2} onClick={applyReply}>
            {busy === "apply" ? <span className="spin" /> : "Apply reply"}
          </button>
        </div>
      )}
    </div>
  );
}
