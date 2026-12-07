import { useCallback, useEffect, useState } from "react";
import { ApiError, Publications, RetryEntry } from "../api";
import { fmtTime } from "./Publications";

const CHANNEL: Record<string, string> = { beehiiv: "Beehiiv", linkedin: "LinkedIn", email: "Email" };

/**
 * Publications that failed transiently and are queued for automatic retry
 * (with backoff), plus recently abandoned ones. Hidden when there's nothing
 * to show.
 */
export default function RetryQueueCard({ refreshMs = 10000 }: { refreshMs?: number }) {
  const [entries, setEntries] = useState<RetryEntry[]>([]);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setEntries(await Publications.retryQueue(["pending", "processing", "abandoned"]));
    } catch {
      /* non-critical panel */
    }
  }, []);

  useEffect(() => {
    load();
    const t = setInterval(load, refreshMs);
    return () => clearInterval(t);
  }, [load, refreshMs]);

  async function retryNow() {
    setBusy(true);
    setMsg(null);
    try {
      const r = await Publications.retryNow();
      setMsg(
        r.processed === 0
          ? "Nothing to retry."
          : `Retried ${r.processed}: ${r.recovered} published, ${r.rescheduled} rescheduled, ${r.abandoned} gave up.`,
      );
      await load();
    } catch (err) {
      setMsg(err instanceof ApiError ? err.message : "Retry failed");
    } finally {
      setBusy(false);
    }
  }

  const open = entries.filter((e) => e.status === "pending" || e.status === "processing");
  const abandoned = entries.filter((e) => e.status === "abandoned").slice(0, 5);
  if (open.length === 0 && abandoned.length === 0 && !msg) return null;

  return (
    <div className="card" style={{ borderColor: open.length ? "#5a4710" : undefined }}>
      <div className="row" style={{ marginBottom: 12 }}>
        <h2 style={{ margin: 0 }}>Publishing retries</h2>
        {open.length > 0 && <span className="badge dot badge-awaiting_review">{open.length} queued</span>}
        <div className="spacer" />
        <button className="btn btn-sm" onClick={retryNow} disabled={busy || open.length === 0}>
          {busy ? <span className="spin" /> : "↻ Retry now"}
        </button>
      </div>
      <p className="muted" style={{ marginTop: 0 }}>
        Channels that failed for a temporary reason (timeout, rate limit, 5xx) are retried automatically with
        increasing delays. Already-published channels are never re-posted.
      </p>
      {msg && (
        <div className="notice" style={{ marginBottom: 12 }}>
          {msg}
        </div>
      )}
      {open.length + abandoned.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Channel</th>
              <th>State</th>
              <th>Attempts</th>
              <th>Next attempt</th>
              <th>Last error</th>
            </tr>
          </thead>
          <tbody>
            {[...open, ...abandoned].map((e) => (
              <tr key={e.id}>
                <td>{CHANNEL[e.channel] ?? e.channel}</td>
                <td>
                  <span className={`pub-chip ${e.status === "abandoned" ? "pub-failed" : "pub-retrying"}`}>
                    {e.status === "abandoned" ? "gave up" : e.status === "processing" ? "retrying now" : "queued"}
                  </span>
                </td>
                <td className="muted">
                  {e.attempt}/{e.max_retries}
                </td>
                <td className="faint">{e.status === "pending" ? fmtTime(e.next_attempt_at) : "—"}</td>
                <td className="faint" style={{ maxWidth: 320, overflow: "hidden", textOverflow: "ellipsis" }}>
                  {e.last_error ?? "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
