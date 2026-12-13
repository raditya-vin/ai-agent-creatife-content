"use client";

import { useEffect, useMemo, useState } from "react";

type MediaAsset = {
  id: string;
  original_filename: string;
  content_type: string;
  size_bytes: number;
  created_at: string;
};

type LocalOutputResponse = {
  generated_asset: MediaAsset;
  preview_url: string;
  download_url: string;
  processing: string;
};

type GraphicBrief = {
  headline: string;
  subheadline: string;
  background_color: string;
  text_color: string;
  accent_color: string;
};

type Props = {
  assets: MediaAsset[];
  onGenerated: (asset: MediaAsset) => void;
  plannerBrief?: GraphicBrief;
};

const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8001";
const imageTypes = new Set(["image/jpeg", "image/png", "image/webp", "image/gif"]);
const videoTypes = new Set([
  ...imageTypes,
  "video/mp4",
  "video/quicktime",
  "video/webm",
  "video/x-msvideo",
  "video/avi",
]);

export default function LocalProcessingPanel({ assets, onGenerated, plannerBrief }: Props) {
  const images = useMemo(
    () => assets.filter((asset) => imageTypes.has(asset.content_type)),
    [assets],
  );
  const videoSources = useMemo(
    () => assets.filter((asset) => videoTypes.has(asset.content_type)),
    [assets],
  );
  const audioSources = useMemo(
    () => assets.filter((asset) => asset.content_type.startsWith("audio/")),
    [assets],
  );
  const subtitleSources = useMemo(
    () => assets.filter((asset) => asset.content_type === "text/plain" && asset.original_filename.toLowerCase().endsWith(".srt")),
    [assets],
  );

  const [imageId, setImageId] = useState("");
  const [logoId, setLogoId] = useState("");
  const [platform, setPlatform] = useState<"tiktok" | "instagram">("instagram");
  const [headline, setHeadline] = useState("Kopi Susu Kekinian");
  const [subheadline, setSubheadline] = useState("Teman segar untuk harimu");
  const [backgroundColor, setBackgroundColor] = useState("#101020");
  const [textColor, setTextColor] = useState("#FFFFFF");
  const [accentColor, setAccentColor] = useState("#A080FF");
  const [brightness, setBrightness] = useState(1);
  const [contrast, setContrast] = useState(1);
  const [saturation, setSaturation] = useState(1);
  const [sharpness, setSharpness] = useState(1);
  const [outputFormat, setOutputFormat] = useState<"png" | "jpg">("png");
  const [selectedClips, setSelectedClips] = useState<string[]>([]);
  const [startSeconds, setStartSeconds] = useState(0);
  const [clipDuration, setClipDuration] = useState(3);
  const [audioId, setAudioId] = useState("");
  const [subtitleId, setSubtitleId] = useState("");
  const [transition, setTransition] = useState<"fade" | "cut">("fade");
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const [outputs, setOutputs] = useState<LocalOutputResponse[]>([]);

  useEffect(() => {
    if (!images.some((asset) => asset.id === imageId) && images[0]) {
      setImageId(images[0].id);
    }
    if (!images.some((asset) => asset.id === logoId)) setLogoId("");
    setSelectedClips((current) => current.filter((id) => videoSources.some((asset) => asset.id === id)));
  }, [assets, imageId, images, logoId, videoSources]);

  const runLocal = async (path: string, payload: Record<string, unknown>) => {
    setWorking(true);
    setError("");
    try {
      const response = await fetch(`${apiUrl}/api/local-processing/${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const result = (await response.json().catch(() => null)) as
        | (LocalOutputResponse & { detail?: string })
        | null;
      if (!response.ok) {
        throw new Error(result?.detail ?? `Local processing failed (HTTP ${response.status}).`);
      }
      if (!result?.generated_asset || !result.preview_url || !result.download_url) {
        throw new Error("Local processing returned an invalid output response.");
      }
      setOutputs((current) => [result, ...current].slice(0, 6));
      onGenerated(result.generated_asset);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Local processing failed.");
    } finally {
      setWorking(false);
    }
  };

  const processImage = () => {
    if (!imageId) return;
    void runLocal("image", {
      media_id: imageId,
      platform,
      brightness,
      contrast,
      saturation,
      sharpness,
      output_format: outputFormat,
    });
  };

  const createPoster = () => {
    if (!imageId || !headline.trim()) return;
    void runLocal("poster", {
      product_image_id: imageId,
      logo_image_id: logoId || null,
      platform,
      headline: headline.trim(),
      subheadline: subheadline.trim(),
      background_color: backgroundColor,
      text_color: textColor,
      accent_color: accentColor,
    });
  };

  const applyPlannerBrief = () => {
    if (!plannerBrief) return;
    setHeadline(plannerBrief.headline);
    setSubheadline(plannerBrief.subheadline);
    setBackgroundColor(plannerBrief.background_color);
    setTextColor(plannerBrief.text_color);
    setAccentColor(plannerBrief.accent_color);
  };

  const createAnimation = () => {
    if (!imageId || !headline.trim()) return;
    void runLocal("animation", {
      media_id: imageId,
      headline: headline.trim(),
      subheadline: subheadline.trim(),
      text_color: textColor,
      accent_color: accentColor,
      duration_seconds: 5,
    });
  };

  const exportVideo = () => {
    if (selectedClips.length === 0) return;
    void runLocal("video", {
      clips: selectedClips.map((media_id) => ({
        media_id,
        start_seconds: startSeconds,
        duration_seconds: clipDuration,
      })),
      transition,
      audio_media_id: audioId || null,
      subtitle_media_id: subtitleId || null,
    });
  };

  const toggleClip = (id: string) => {
    setSelectedClips((current) => current.includes(id)
      ? current.filter((clipId) => clipId !== id)
      : current.length < 4 ? [...current, id] : current);
  };

  return (
    <section className="local-processing-section" aria-labelledby="local-processing-heading">
      <div className="section-heading">
        <div>
          <div className="section-kicker">LOCAL TOOLS · NO AI API CALLS</div>
          <h2 id="local-processing-heading">Photo, poster &amp; video tools</h2>
          <p>Source files remain unchanged. New exports are saved separately and can be previewed or downloaded.</p>
        </div>
        <span className="step-badge">ON THIS DEVICE</span>
      </div>

      {images.length === 0 ? (
        <p className="local-empty">Upload a JPEG, PNG, WebP, or GIF image to enable image and poster processing.</p>
      ) : (
        <>
          <div className="local-common-fields">
            <label>Product/source image
              <select value={imageId} onChange={(event) => setImageId(event.target.value)} disabled={working}>
                {images.map((asset) => <option key={asset.id} value={asset.id}>{asset.original_filename}</option>)}
              </select>
            </label>
            <label>Layout ratio
              <select value={platform} onChange={(event) => setPlatform(event.target.value as "tiktok" | "instagram")} disabled={working}>
                <option value="instagram">Instagram feed · 4:5</option>
                <option value="tiktok">TikTok / Reels · 9:16</option>
              </select>
            </label>
          </div>

          <div className="local-tool-grid">
            <section className="local-tool-card">
              <h3>Image adjustments</h3>
              <p>Center crop, resize, and tune the image locally. GIF processing uses its first frame.</p>
              <div className="local-sliders">
                {([
                  ["Brightness", brightness, setBrightness, 0.25, 2],
                  ["Contrast", contrast, setContrast, 0.25, 2],
                  ["Saturation", saturation, setSaturation, 0, 2],
                  ["Sharpness", sharpness, setSharpness, 0, 3],
                ] as const).map(([label, value, setter, min, max]) => (
                  <label key={label}>
                    <span>{label}<output>{value.toFixed(2)}×</output></span>
                    <input type="range" min={min} max={max} step="0.05" value={value} onChange={(event) => setter(Number(event.target.value))} disabled={working} />
                  </label>
                ))}
              </div>
              <label className="local-field">Export format
                <select value={outputFormat} onChange={(event) => setOutputFormat(event.target.value as "png" | "jpg")} disabled={working}>
                  <option value="png">PNG</option>
                  <option value="jpg">JPG</option>
                </select>
              </label>
              <button className="run-workflow-button" type="button" onClick={processImage} disabled={working || !imageId}>
                {working ? "Processing…" : "Process image"}
              </button>
              <small className="local-note">Background removal is not installed; no fake cutout is generated.</small>
            </section>

            <section className="local-tool-card">
              <div className="local-card-heading">
                <h3>Template poster</h3>
                {plannerBrief && <button className="local-text-button" type="button" onClick={applyPlannerBrief} disabled={working}>Use Content Planner brief</button>}
              </div>
              <p>Build a real PNG poster from the chosen product image, local fonts, text, logo, and colors.</p>
              <label className="local-field">Headline
                <input value={headline} maxLength={100} onChange={(event) => setHeadline(event.target.value)} disabled={working} />
              </label>
              <label className="local-field">Subheadline
                <input value={subheadline} maxLength={160} onChange={(event) => setSubheadline(event.target.value)} disabled={working} />
              </label>
              <label className="local-field">Logo image (optional)
                <select value={logoId} onChange={(event) => setLogoId(event.target.value)} disabled={working}>
                  <option value="">No logo</option>
                  {images.filter((asset) => asset.id !== imageId).map((asset) => <option key={asset.id} value={asset.id}>{asset.original_filename}</option>)}
                </select>
              </label>
              <div className="local-colors">
                <label>Background<input type="color" value={backgroundColor} onChange={(event) => setBackgroundColor(event.target.value)} disabled={working} /></label>
                <label>Text<input type="color" value={textColor} onChange={(event) => setTextColor(event.target.value)} disabled={working} /></label>
                <label>Accent<input type="color" value={accentColor} onChange={(event) => setAccentColor(event.target.value)} disabled={working} /></label>
              </div>
              <div className="local-action-row">
                <button className="run-workflow-button" type="button" onClick={createPoster} disabled={working || !imageId || !headline.trim()}>Create PNG poster</button>
                <button className="local-secondary-button" type="button" onClick={createAnimation} disabled={working || !imageId || !headline.trim()}>Animate to MP4</button>
              </div>
            </section>
          </div>

          <section className="local-tool-card local-video-card">
            <h3>FFmpeg video editor</h3>
            <p>Choose up to four clips. Each selected source uses the trim values below; output is vertical 720×1280 at 24 fps.</p>
            {videoSources.length === 0 ? <p className="local-empty">Upload image or video sources to edit.</p> : (
              <div className="local-clip-list">
                {videoSources.map((asset) => (
                  <label key={asset.id} className="local-clip-option">
                    <input type="checkbox" checked={selectedClips.includes(asset.id)} onChange={() => toggleClip(asset.id)} disabled={working || (!selectedClips.includes(asset.id) && selectedClips.length >= 4)} />
                    <span>{asset.original_filename}</span>
                    <small>{asset.content_type}</small>
                  </label>
                ))}
              </div>
            )}
            <div className="local-video-fields">
              <label>Trim start (seconds)<input type="number" min="0" max="600" step="0.1" value={startSeconds} onChange={(event) => setStartSeconds(Math.max(0, Number(event.target.value)))} disabled={working} /></label>
              <label>Clip length (seconds)<input type="number" min="0.25" max="60" step="0.1" value={clipDuration} onChange={(event) => setClipDuration(Math.min(60, Math.max(0.25, Number(event.target.value))))} disabled={working} /></label>
              <label>Transition<select value={transition} onChange={(event) => setTransition(event.target.value as "cut" | "fade")} disabled={working}><option value="fade">Fade</option><option value="cut">Cut</option></select></label>
              <label>Audio track (optional)<select value={audioId} onChange={(event) => setAudioId(event.target.value)} disabled={working}><option value="">No added audio</option>{audioSources.map((asset) => <option key={asset.id} value={asset.id}>{asset.original_filename}</option>)}</select></label>
              <label>SRT subtitles (optional)<select value={subtitleId} onChange={(event) => setSubtitleId(event.target.value)} disabled={working}><option value="">No subtitles</option>{subtitleSources.map((asset) => <option key={asset.id} value={asset.id}>{asset.original_filename}</option>)}</select></label>
            </div>
            <button className="run-workflow-button" type="button" onClick={exportVideo} disabled={working || selectedClips.length === 0}>{working ? "Rendering locally…" : `Export MP4 (${selectedClips.length} clips)`}</button>
            <small className="local-note">MP4 is saved only after FFmpeg creates it and FFprobe validates the video stream. OS execution policies may block these tools.</small>
          </section>
        </>
      )}

      {error && <div className="error-banner" role="alert"><span>!</span>{error}<button type="button" onClick={() => setError("")} aria-label="Dismiss local processing error">×</button></div>}
      {outputs.length > 0 && (
        <div className="local-output-list" aria-live="polite">
          <h3>Local exports</h3>
          {outputs.map((output) => {
            const previewUrl = `${apiUrl}${output.preview_url}`;
            return (
              <article className="local-output-card" key={output.generated_asset.id}>
                <div className="local-output-preview">
                  {output.generated_asset.content_type.startsWith("video/")
                    ? <video controls preload="metadata" src={previewUrl} />
                    : <img src={previewUrl} alt={`Preview of ${output.generated_asset.original_filename}`} />}
                </div>
                <div className="local-output-info">
                  <strong>{output.generated_asset.original_filename}</strong>
                  <small>{output.processing}</small>
                  <a href={`${apiUrl}${output.download_url}`}>Download original output</a>
                </div>
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}
