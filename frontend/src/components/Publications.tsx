import { Publication, RetryEntry } from "../api";

export function fmtTime(iso: string | null): string {
  if (!iso) return "—";
  return new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

export function retryHint(r: RetryEntry): string {
  const parts = [`Automatic retry ${r.attempt}/${r.max_retries} attempts used`];
  if (r.status === "pending" && r.next_attempt_at) parts.push(`next attempt ${fmtTime(r.next_attempt_at)}`);
  if (r.status === "processing") parts.push("retrying now");
  if (r.status === "abandoned") parts.push("gave up");
  if (r.last_error) parts.push(`last error: ${r.last_error}`);
  return parts.join(" · ");
}

const CHANNEL_LABEL: Record<string, string> = {
  beehiiv: "Beehiiv",
  linkedin: "LinkedIn",
  email: "Email",
};

/** One chip per channel: a live link when the post is public, otherwise its state. */
export function PublicationLinks({ pubs }: { pubs: Publication[] | undefined }) {
  if (!pubs || pubs.length === 0) return <span className="faint">—</span>;
  return (
    <div className="pub-chips">
      {pubs.map((p) => {
        const name = CHANNEL_LABEL[p.channel ?? ""] ?? p.channel ?? "?";
        if (p.status !== "published") {
          const retrying = p.retry && (p.retry.status === "pending" || p.retry.status === "processing");
          const label = retrying ? "retrying" : p.retry?.status === "abandoned" ? "gave up" : (p.status ?? "pending");
          return (
            <span
              key={p.channel}
              className={`pub-chip ${retrying ? "pub-retrying" : "pub-failed"}`}
              title={p.retry ? retryHint(p.retry) : (p.error ?? undefined)}
            >
              {name} · {label}
            </span>
          );
        }
        if (p.url) {
          return (
            <a
              key={p.channel}
              className="pub-chip pub-live"
              href={p.url}
              target="_blank"
              rel="noopener noreferrer"
              title={p.external_id ?? undefined}
            >
              {name} ↗
            </a>
          );
        }
        const note = p.simulated ? (p.channel === "email" ? "prepared" : "simulated") : "published";
        const hint = p.simulated
          ? p.channel === "email"
            ? "Email package prepared; no email provider is wired, so nothing was sent."
            : "Simulated publish (ENABLE_REAL_PUBLISHING is off), so there is no public post URL."
          : (p.external_id ?? undefined);
        return (
          <span key={p.channel} className="pub-chip pub-sim" title={hint}>
            {name} · {note}
          </span>
        );
      })}
    </div>
  );
}
