import { Publication } from "../api";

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
          return (
            <span key={p.channel} className="pub-chip pub-failed" title={p.error ?? undefined}>
              {name} · {p.status ?? "pending"}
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
