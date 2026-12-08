import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, Visual, Visuals } from "../api";

const METHOD: Record<string, string> = {
  programmatic: "drawn by code",
  ai_image: "AI image",
  uploaded: "uploaded",
};
const ORDER = ["summary_card", "tool_card", "research_card", "benchmark_card", "takeaway_card"];

/** Cover, LinkedIn carousel and cards for an issue, with upload / re-render actions. */
export default function VisualsCard({
  newsletterId,
  editable,
  refreshKey = 0,
}: {
  newsletterId: string;
  editable: boolean;
  refreshKey?: number;
}) {
  const [visuals, setVisuals] = useState<Visual[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);

  const load = useCallback(async () => {
    try {
      setVisuals(await Visuals.list(newsletterId));
    } catch {
      /* visuals may not exist yet */
    }
  }, [newsletterId]);

  useEffect(() => {
    load();
  }, [load, refreshKey]);

  async function run(label: string, action: () => Promise<unknown>, done: string) {
    setBusy(label);
    setMsg(null);
    try {
      await action();
      await load();
      setMsg({ kind: "ok", text: done });
    } catch (err) {
      setMsg({ kind: "err", text: err instanceof ApiError ? err.message : `${label} failed` });
    } finally {
      setBusy(null);
    }
  }

  function onFile(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    run("Upload", () => Visuals.uploadCover(newsletterId, file), "Cover uploaded (cropped to 1200×630).");
  }

  const cover = visuals.find((v) => v.visual_kind === "cover");
  const slides = visuals
    .filter((v) => v.visual_kind === "carousel_slide")
    .sort((a, b) => (a.slide_number ?? 0) - (b.slide_number ?? 0));
  const cards = visuals
    .filter((v) => v.visual_kind && ORDER.includes(v.visual_kind))
    .sort((a, b) => ORDER.indexOf(a.visual_kind!) - ORDER.indexOf(b.visual_kind!));

  if (visuals.length === 0) return null;

  return (
    <div className="card">
      <div className="row" style={{ marginBottom: 12 }}>
        <h2 style={{ margin: 0 }}>Visuals</h2>
        <div className="spacer" />
        {editable && (
          <>
            <input ref={fileInput} type="file" accept="image/png,image/jpeg,image/webp" hidden onChange={onFile} />
            <button
              className="btn btn-sm"
              disabled={!!busy}
              onClick={() => fileInput.current?.click()}
              title="Use an image you made in ChatGPT, Gemini, Canva, … (PNG, JPEG or WebP)"
            >
              {busy === "Upload" ? <span className="spin" /> : "⬆ Upload cover"}
            </button>
            <button
              className="btn btn-ghost btn-sm"
              disabled={!!busy}
              onClick={() => run("Re-draw", () => Visuals.regenerateCover(newsletterId), "Cover regenerated.")}
              title="Replace the cover with a newly generated one (drawn by code, or AI if enabled in Settings)"
            >
              {busy === "Re-draw" ? <span className="spin" /> : "↻ New cover"}
            </button>
            <button
              className="btn btn-ghost btn-sm"
              disabled={!!busy}
              onClick={() =>
                run("Refresh", () => Visuals.refresh(newsletterId), "Carousel and cards re-rendered from the text.")
              }
              title="Re-render the LinkedIn carousel and cards from the current text (keeps the cover)"
            >
              {busy === "Refresh" ? <span className="spin" /> : "↻ Carousel & cards"}
            </button>
          </>
        )}
      </div>
      {msg && (
        <div className={msg.kind === "err" ? "error-banner" : "notice"} style={{ marginBottom: 12 }}>
          {msg.text}
        </div>
      )}

      {cover?.preview_url && (
        <figure className="visual-cover">
          <a href={cover.preview_url} target="_blank" rel="noopener noreferrer">
            <img src={cover.preview_url} alt="Cover" />
          </a>
          <figcaption className="faint">
            Cover · {METHOD[cover.generation_method ?? ""] ?? cover.generation_method} · v{cover.version} ·{" "}
            {cover.width}×{cover.height}
          </figcaption>
        </figure>
      )}

      {slides.length > 0 && (
        <>
          <h3>LinkedIn carousel ({slides.length} slides)</h3>
          <div className="thumb-grid">
            {slides.map((v) => (
              <Thumb key={v.visual_id} v={v} label={`Slide ${v.slide_number ?? ""}`} />
            ))}
          </div>
        </>
      )}
      {cards.length > 0 && (
        <>
          <h3>Cards</h3>
          <div className="thumb-grid">
            {cards.map((v) => (
              <Thumb key={v.visual_id} v={v} label={(v.visual_kind ?? "").replace("_", " ")} />
            ))}
          </div>
        </>
      )}
    </div>
  );
}

function Thumb({ v, label }: { v: Visual; label: string }) {
  if (!v.preview_url) return null;
  return (
    <a className="thumb" href={v.preview_url} target="_blank" rel="noopener noreferrer" title={v.title ?? label}>
      <img src={v.preview_url} alt={label} loading="lazy" />
      <span>{label}</span>
    </a>
  );
}
