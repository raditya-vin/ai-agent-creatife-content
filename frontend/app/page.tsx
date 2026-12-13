"use client";

import { ChangeEvent, DragEvent, useCallback, useEffect, useRef, useState } from "react";
import LocalProcessingPanel from "./local-processing-panel";

type MediaAsset = {
  id: string;
  original_filename: string;
  content_type: string;
  size_bytes: number;
  created_at: string;
};

type ContentAnalysis = {
  summary: string;
  visible_subjects: string[];
  setting: string;
  visual_style: string;
  mood: string[];
  dominant_colors: string[];
  composition: string;
  content_opportunities: string[];
  video_key_moments: string[];
  uncertainties: string[];
};

type MediaAnalysisResponse = {
  media_id: string;
  provider: string;
  model: string;
  analysis: ContentAnalysis;
};

type WorkflowCapability = {
  id: string;
  status: string;
  message: string;
};

type WorkflowModuleResult = {
  module: string;
  status: string;
  summary: string;
  details: Record<string, unknown>;
  generated_asset_ids: string[];
};

type WorkflowResult = {
  workflow_id: string;
  status: "completed" | "partial";
  platform: string;
  source_media_ids: string[];
  modules: WorkflowModuleResult[];
  generated_assets: MediaAsset[];
};

type GraphicBrief = {
  headline: string;
  subheadline: string;
  background_color: string;
  text_color: string;
  accent_color: string;
};

const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8001";
const accept = "image/jpeg,image/png,image/webp,image/gif,video/mp4,video/quicktime,video/webm,video/x-msvideo,audio/mpeg,audio/mp4,audio/wav,audio/ogg,text/plain";
const analyzableTypes = new Set(["image/jpeg", "image/png", "image/webp", "image/gif", "video/mp4", "video/quicktime", "video/webm", "video/x-msvideo", "video/avi"]);
const previewableTypes = new Set(["image/jpeg", "image/png", "image/webp", "image/gif", "video/mp4", "video/quicktime", "video/webm"]);

function formatBytes(bytes: number) {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatDate(value: string) {
  return new Intl.DateTimeFormat("id-ID", { dateStyle: "medium", timeStyle: "short" }).format(new Date(value));
}

function getPlannerBrief(result: WorkflowResult | null): GraphicBrief | undefined {
  const value = result?.modules.find((module) => module.module === "content_planner")?.details.graphic_brief;
  if (!value || typeof value !== "object") return undefined;
  const brief = value as Record<string, unknown>;
  if (
    typeof brief.headline !== "string"
    || typeof brief.subheadline !== "string"
    || typeof brief.background_color !== "string"
    || typeof brief.text_color !== "string"
    || typeof brief.accent_color !== "string"
  ) return undefined;
  return {
    headline: brief.headline,
    subheadline: brief.subheadline,
    background_color: brief.background_color,
    text_color: brief.text_color,
    accent_color: brief.accent_color,
  };
}

export default function Home() {
  const inputRef = useRef<HTMLInputElement>(null);
  const [assets, setAssets] = useState<MediaAsset[]>([]);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [apiReady, setApiReady] = useState(false);
  const [error, setError] = useState("");
  const [analysisError, setAnalysisError] = useState("");
  const [analyzingId, setAnalyzingId] = useState<string | null>(null);
  const [analyses, setAnalyses] = useState<Record<string, MediaAnalysisResponse>>({});
  const [capabilities, setCapabilities] = useState<WorkflowCapability[]>([]);
  const [capabilityError, setCapabilityError] = useState("");
  const [selectedMediaIds, setSelectedMediaIds] = useState<string[]>([]);
  const [workflowPlatform, setWorkflowPlatform] = useState<"tiktok" | "instagram">("instagram");
  const [workflowBrief, setWorkflowBrief] = useState("");
  const [workflowRunning, setWorkflowRunning] = useState(false);
  const [workflowError, setWorkflowError] = useState("");
  const [workflowResult, setWorkflowResult] = useState<WorkflowResult | null>(null);

  const refreshAssets = useCallback(async (clearError = true) => {
    if (clearError) setError("");
    try {
      const response = await fetch(`${apiUrl}/api/media`);
      if (!response.ok) throw new Error(`Gagal memuat media (HTTP ${response.status}).`);
      setAssets((await response.json()) as MediaAsset[]);
      setApiReady(true);
    } catch (reason) {
      setApiReady(false);
      setError(reason instanceof Error ? reason.message : "Tidak dapat terhubung ke API.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshAssets();
  }, [refreshAssets]);

  useEffect(() => {
    let active = true;
    fetch(`${apiUrl}/api/workflow/capabilities`)
      .then(async (response) => {
        if (!response.ok) throw new Error(`Could not load workflow status (HTTP ${response.status}).`);
        return (await response.json()) as { modules: WorkflowCapability[] };
      })
      .then((result) => {
        if (active) setCapabilities(result.modules);
      })
      .catch((reason: unknown) => {
        if (active) setCapabilityError(reason instanceof Error ? reason.message : "Workflow status is unavailable.");
      });
    return () => {
      active = false;
    };
  }, []);

  const uploadFiles = async (files: FileList | File[]) => {
    if (!files.length) return;
    setUploading(true);
    setError("");
    let uploadError = "";
    try {
      for (const file of Array.from(files)) {
        const body = new FormData();
        body.append("file", file);
        const response = await fetch(`${apiUrl}/api/media`, { method: "POST", body });
        if (!response.ok) {
          const result = (await response.json().catch(() => null)) as { detail?: string } | null;
          throw new Error(result?.detail ?? `Gagal mengunggah ${file.name} (HTTP ${response.status}).`);
        }
      }
    } catch (reason) {
      uploadError = reason instanceof Error ? reason.message : "Unggah gagal.";
    } finally {
      if (uploadError) await refreshAssets(false);
      setUploading(false);
      if (inputRef.current) inputRef.current.value = "";
      if (uploadError) setError(uploadError);
    }
    if (!uploadError) await refreshAssets();
  };

  const onFileChange = (event: ChangeEvent<HTMLInputElement>) => {
    if (event.target.files) void uploadFiles(event.target.files);
  };

  const onDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragging(false);
    void uploadFiles(event.dataTransfer.files);
  };

  const analyzeAsset = async (asset: MediaAsset) => {
    setAnalyzingId(asset.id);
    setAnalysisError("");
    try {
      const response = await fetch(`${apiUrl}/api/media/${asset.id}/analyze`, { method: "POST" });
      const result = (await response.json().catch(() => null)) as
        | (MediaAnalysisResponse & { detail?: string })
        | null;
      if (!response.ok) {
        throw new Error(result?.detail ?? `Analisis gagal (HTTP ${response.status}).`);
      }
      if (!result?.analysis) throw new Error("Respons analisis dari server tidak valid.");
      setAnalyses((current) => ({ ...current, [asset.id]: result }));
    } catch (reason) {
      setAnalysisError(reason instanceof Error ? reason.message : "Analisis media gagal.");
    } finally {
      setAnalyzingId(null);
    }
  };

  const toggleMediaSelection = (assetId: string) => {
    setSelectedMediaIds((current) => current.includes(assetId)
      ? current.filter((id) => id !== assetId)
      : current.length < 4 ? [...current, assetId] : current);
  };

  const runWorkflow = async () => {
    if (selectedMediaIds.length === 0) return;
    setWorkflowRunning(true);
    setWorkflowError("");
    setWorkflowResult(null);
    try {
      const response = await fetch(`${apiUrl}/api/workflow/run`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          media_ids: selectedMediaIds,
          platform: workflowPlatform,
          brief: workflowBrief.trim(),
        }),
      });
      const result = (await response.json().catch(() => null)) as
        | (WorkflowResult & { detail?: string })
        | null;
      if (!response.ok) {
        throw new Error(result?.detail ?? `Workflow failed (HTTP ${response.status}).`);
      }
      if (!result?.modules) throw new Error("Workflow returned an invalid response.");
      setWorkflowResult(result);
      setAssets((current) => [...result.generated_assets, ...current]);
    } catch (reason) {
      setWorkflowError(reason instanceof Error ? reason.message : "Content workflow failed.");
    } finally {
      setWorkflowRunning(false);
    }
  };

  const totalBytes = assets.reduce((sum, asset) => sum + asset.size_bytes, 0);

  return (
    <main className="shell">
      <aside className="sidebar">
        <a className="brand" href="/" aria-label="Content Studio home">
          <span className="brand-mark">C</span>
          <span>create<span className="brand-light">flow</span><small>CONTENT STUDIO</small></span>
        </a>
        <div className="workspace-label">WORKSPACE</div>
        <div className="workspace-card">
          <span className="workspace-avatar">S</span>
          <span><strong>My workspace</strong><small>Personal space</small></span>
        </div>
        <div className="nav-label">PRODUCE</div>
        <a href="#studio" className="nav-item active"><span className="nav-icon">✳</span>AI Studio<span className="nav-dot" /></a>
        <a href="#local-processing" className="nav-item"><span className="nav-icon">◩</span>Local Processing</a>
        <a href="#library" className="nav-item"><span className="nav-icon">▧</span>Media Library</a>
        <div className="nav-label">CONFIGURE</div>
        <a href="/settings/providers" className="nav-item"><span className="nav-icon">⚙</span>AI Providers</a>
        <div className="sidebar-bottom">
          <div className="storage-card">
            <div className="storage-heading"><span>Media stored</span><span>{formatBytes(totalBytes)}</span></div>
            <small>Total size of uploaded files</small>
          </div>
          <div className="profile">
            <span className="profile-avatar">A</span>
            <span><strong>Creator</strong><small>Workspace owner</small></span>
          </div>
        </div>
      </aside>

      <section className="main-panel" id="studio">
        <header className="topbar">
          <div className="breadcrumbs"><span>Workspace</span><span className="crumb-slash">/</span><strong>AI Studio</strong></div>
          <div className="topbar-right"><span className={`status-pill ${apiReady ? "" : "status-offline"}`}><span />{loading ? "Connecting to API" : apiReady ? "API connected" : "API unavailable"}</span><span className="top-avatar">A</span></div>
        </header>

        <div className="content">
          <div className="welcome-row">
            <div>
              <div className="eyebrow"><span className="sparkle">✳</span> YOUR CREATIVE WORKSPACE</div>
              <h1>Make something <span>remarkable.</span></h1>
              <p className="intro">Start with your media. Your creative workflow begins here.</p>
            </div>
            <div className="date-chip"><span className="calendar-icon">▦</span>{new Intl.DateTimeFormat("id-ID", { weekday: "long", day: "numeric", month: "long" }).format(new Date())}</div>
          </div>

          <div className="stats">
            <div className="stat-card"><span className="stat-icon violet">▧</span><div><span className="stat-label">MEDIA ASSETS</span><strong>{loading ? "—" : assets.length}</strong><small>in your library</small></div><span className="stat-decoration">▤</span></div>
            <div className="stat-card"><span className="stat-icon mint">◷</span><div><span className="stat-label">STORAGE USED</span><strong>{loading ? "—" : formatBytes(totalBytes)}</strong><small>across all uploads</small></div><span className="stat-decoration">◌</span></div>
            <div className="stat-card"><span className="stat-icon amber">✳</span><div><span className="stat-label">MEDIA ANALYSIS</span><strong>Gemini provider</strong><small>requires backend API key</small></div><span className="stat-decoration">✺</span></div>
          </div>

          <section className="upload-section" aria-labelledby="upload-heading">
            <div className="section-heading">
              <div><div className="section-kicker">STEP 01 <span>·</span> GET STARTED</div><h2 id="upload-heading">Bring your media</h2><p>Upload the source material for your next piece of content.</p></div>
              <span className="step-badge">MEDIA INTAKE</span>
            </div>
            <div className={`dropzone ${dragging ? "dragging" : ""}`} onDragOver={(event) => { event.preventDefault(); setDragging(true); }} onDragLeave={() => setDragging(false)} onDrop={onDrop}>
              <div className="upload-illustration"><div className="upload-orbit orbit-one" /><div className="upload-orbit orbit-two" /><span className="upload-arrow">↑</span><span className="file-chip chip-image">▧</span><span className="file-chip chip-video">▷</span></div>
              <h3>{uploading ? "Uploading your media…" : "Drop your files here"}</h3>
              <p>Drag and drop, or <button className="text-button" type="button" onClick={() => inputRef.current?.click()} disabled={uploading}>browse files</button> from your device</p>
              <div className="file-types"><span>JPG</span><span>PNG</span><span>WEBP</span><span>MP4</span><span>MOV</span><span>AVI</span><span>MP3</span><span>TXT</span><i>Up to 100 MB per file</i></div>
              <input ref={inputRef} className="file-input" type="file" accept={accept} multiple onChange={onFileChange} />
            </div>
            {error && <div className="error-banner" role="alert"><span>!</span>{error}<button type="button" onClick={() => setError("")} aria-label="Dismiss error">×</button></div>}
            <div className="privacy-note"><span>◈</span> Your files are stored in your configured workspace storage.</div>
          </section>

          <section className="workflow-section" aria-labelledby="workflow-heading">
            <div className="section-heading">
              <div><div className="section-kicker">AI PRODUCTION PIPELINE</div><h2 id="workflow-heading">Create a content package</h2><p>Select up to four source photos/videos in the library, then run the connected workflow.</p></div>
              <label className="platform-picker">Platform
                <select value={workflowPlatform} onChange={(event) => setWorkflowPlatform(event.target.value as "tiktok" | "instagram")}>
                  <option value="instagram">Instagram</option>
                  <option value="tiktok">TikTok</option>
                </select>
              </label>
            </div>
            <label className="workflow-brief-field">
              Creative brief (optional)
              <textarea
                value={workflowBrief}
                onChange={(event) => setWorkflowBrief(event.target.value)}
                maxLength={1000}
                rows={3}
                disabled={workflowRunning}
                placeholder="Describe the idea, audience, tone, or message you want the content to convey."
              />
              <small>{workflowBrief.length}/1000 characters</small>
            </label>
            <div className="workflow-capabilities">
              {capabilities.map((capability) => (
                <div className="workflow-capability" key={capability.id}>
                  <span className={`capability-status capability-${capability.status.replace(/_/g, "-")}`} />
                  <strong>{capability.id.replace(/_/g, " ")}</strong>
                  <small>{capability.status.replace(/_/g, " ")}</small>
                  <p>{capability.message}</p>
                </div>
              ))}
              {capabilityError && <p className="workflow-error" role="alert">{capabilityError}</p>}
            </div>
            <button className="run-workflow-button" type="button" onClick={() => void runWorkflow()} disabled={workflowRunning || selectedMediaIds.length === 0}>
              {workflowRunning ? "Running workflow…" : `Run workflow (${selectedMediaIds.length} selected)`}
            </button>
            {workflowError && <div className="error-banner" role="alert"><span>!</span>{workflowError}</div>}
            {workflowResult && (
              <section className="workflow-result" aria-live="polite">
                <div className="workflow-result-heading">
                  <strong>{workflowResult.status === "completed" ? "Workflow completed" : "Workflow completed with unavailable stages"}</strong>
                  <span>{workflowResult.platform} · {workflowResult.workflow_id}</span>
                </div>
                <div className="workflow-module-list">
                  {workflowResult.modules.map((module) => (
                    <details className="workflow-module" key={module.module}>
                      <summary><strong>{module.module.replace(/_/g, " ")}</strong><span className={`module-state module-${module.status}`}>{module.status}</span><small>{module.summary}</small></summary>
                      <pre>{JSON.stringify(module.details, null, 2)}</pre>
                    </details>
                  ))}
                </div>
                {workflowResult.generated_assets.length > 0 && (
                  <div className="workflow-assets">
                    <strong>Generated files</strong>
                    {workflowResult.generated_assets.map((asset) => (
                      <a key={asset.id} href={`${apiUrl}/api/media/${asset.id}/content`}>
                        {asset.original_filename} <span>({asset.content_type})</span>
                      </a>
                    ))}
                  </div>
                )}
              </section>
            )}
          </section>

          <div id="local-processing">
            <LocalProcessingPanel
              assets={assets}
              plannerBrief={getPlannerBrief(workflowResult)}
              onGenerated={(asset) => setAssets((current) => [asset, ...current])}
            />
          </div>

          <section className="library-section" id="library">
            <div className="library-heading"><div><div className="section-kicker">YOUR WORKSPACE</div><h2>Recent media <span className="count-badge">{assets.length}</span></h2></div><button className="refresh-button" type="button" onClick={() => void refreshAssets()} disabled={loading || uploading}>↻ <span>Refresh</span></button></div>
            {analysisError && <div className="error-banner" role="alert"><span>!</span>{analysisError}<button type="button" onClick={() => setAnalysisError("")} aria-label="Dismiss analysis error">×</button></div>}
            {loading ? <div className="empty-state">Loading your saved media…</div> : assets.length === 0 ? <div className="empty-state"><span className="empty-icon">▧</span><strong>Your library is ready</strong><span>Uploaded files will appear here.</span></div> : (
              <div className="media-list">
                {assets.map((asset) => {
                  const isAnalyzable = analyzableTypes.has(asset.content_type);
                  const isPreviewable = previewableTypes.has(asset.content_type);
                  const result = analyses[asset.id];
                  return (
                    <div className="media-entry" key={asset.id}>
                      <article className="media-row">
                        {isAnalyzable && <input className="media-select" type="checkbox" aria-label={`Select ${asset.original_filename} for workflow`} checked={selectedMediaIds.includes(asset.id)} onChange={() => toggleMediaSelection(asset.id)} disabled={!selectedMediaIds.includes(asset.id) && selectedMediaIds.length >= 4} />}
                        <span className={`media-kind ${asset.content_type.startsWith("image/") ? "kind-image" : asset.content_type.startsWith("video/") ? "kind-video" : asset.content_type.startsWith("audio/") ? "kind-audio" : "kind-text"}`}>{asset.content_type.startsWith("image/") ? "▧" : asset.content_type.startsWith("video/") ? "▷" : asset.content_type.startsWith("audio/") ? "♫" : "≡"}</span>
                        <div className="media-info"><strong title={asset.original_filename}>{asset.original_filename}</strong><span>{asset.content_type} · {formatBytes(asset.size_bytes)}</span></div>
                        <span className="media-date">{formatDate(asset.created_at)}</span>
                        <span className="saved-badge"><span />Saved</span>
                        <div className="media-actions">
                          {isPreviewable && <a href={`${apiUrl}/api/media/${asset.id}/preview`} target="_blank" rel="noreferrer">Preview</a>}
                          <a href={`${apiUrl}/api/media/${asset.id}/content`}>Download</a>
                        </div>
                        {isAnalyzable && <button className="analyze-button" type="button" onClick={() => void analyzeAsset(asset)} disabled={analyzingId !== null}>{analyzingId === asset.id ? "Analyzing…" : result ? "Analyze again" : "Analyze"}</button>}
                      </article>
                      {result && (
                        <section className="analysis-result" aria-label={`AI analysis for ${asset.original_filename}`}>
                          <div className="analysis-result-heading"><strong>AI content analysis</strong><span>{result.provider} · {result.model}</span></div>
                          <p>{result.analysis.summary}</p>
                          <div className="analysis-detail"><strong>Content opportunities</strong><ul>{result.analysis.content_opportunities.map((idea, index) => <li key={`${asset.id}-idea-${index}`}>{idea}</li>)}</ul></div>
                          {result.analysis.video_key_moments.length > 0 && <div className="analysis-detail"><strong>Video moments</strong><ul>{result.analysis.video_key_moments.map((moment, index) => <li key={`${asset.id}-moment-${index}`}>{moment}</li>)}</ul></div>}
                          {result.analysis.uncertainties.length > 0 && <p className="analysis-caveat"><strong>Notes:</strong> {result.analysis.uncertainties.join(" · ")}</p>}
                        </section>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </section>
          <footer className="footer"><span>CREATEFLOW <i>·</i> CREATIVE WORKSPACE</span><span>Media upload &amp; library <i>·</i> 0.1.0</span></footer>
        </div>
      </section>
    </main>
  );
}
