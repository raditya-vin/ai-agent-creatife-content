"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";

type Capability = "text" | "image_generation" | "video_generation";

type Provider = {
  id: string;
  name: string;
  capabilities: string[];
  key_status: string;
  key_source: string;
  connection_status: Record<string, string>;
  model_status: Record<string, string>;
  generation_status: Record<string, string>;
  models: Record<string, string>;
  quota_info: unknown;
  pricing_note: string;
  status_detail: Record<string, string>;
};

type Preference = {
  capability: Capability;
  primary_provider: string;
  fallback_provider: string | null;
  allow_fallback: number;
};

type ProviderSnapshot = {
  providers: Provider[];
  preferences: Preference[];
  key_storage: string;
  live_tests_are_manual: boolean;
};

type GenerationResult = {
  provider_id: string;
  capability: Capability;
  model: string;
  generation_status: string;
  text?: string | null;
  generated_asset?: {
    id: string;
    original_filename: string;
    content_type: string;
  } | null;
};

const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8001";
const capabilityLabels: Record<string, string> = {
  text: "Text",
  image_understanding: "Image understanding",
  video_understanding: "Video understanding",
  image_generation: "Image generation",
  video_generation: "Video generation",
};

const generationPrompts: Record<Capability, string> = {
  text: 'Return a JSON object with a concise "message" field confirming the text generation test.',
  image_generation:
    "Create an original premium editorial Instagram visual for a fictional Indonesian lifestyle brand. Use a distinctive composition, restrained color palette, realistic texture, intentional negative space, and no visible text or logos.",
  video_generation: "A gentle cinematic view of a small paper boat floating on calm water at sunrise.",
};

async function responseError(response: Response) {
  const result = (await response.json().catch(() => null)) as { detail?: string } | null;
  return new Error(result?.detail ?? `Provider request failed (HTTP ${response.status}).`);
}

function statusClass(value: string) {
  return value.toLowerCase().replace(/[^a-z]+/g, "-");
}

export default function ProviderSettingsPage() {
  const [snapshot, setSnapshot] = useState<ProviderSnapshot | null>(null);
  const [preferences, setPreferences] = useState<Preference[]>([]);
  const [keys, setKeys] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [generationResults, setGenerationResults] = useState<Record<string, GenerationResult>>({});

  const refresh = useCallback(async () => {
    setError("");
    try {
      const response = await fetch(`${apiUrl}/api/providers`, { cache: "no-store" });
      if (!response.ok) throw await responseError(response);
      const result = (await response.json()) as ProviderSnapshot;
      setSnapshot(result);
      setPreferences(result.preferences);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not load provider settings.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const connectProvider = async (event: FormEvent<HTMLFormElement>, providerId: string) => {
    event.preventDefault();
    const apiKey = keys[providerId] ?? "";
    if (!apiKey.trim()) return;
    setBusy(`${providerId}:connect`);
    setError("");
    setNotice("");
    try {
      const response = await fetch(`${apiUrl}/api/providers/${providerId}/key`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: apiKey }),
      });
      if (!response.ok) throw await responseError(response);
      setNotice("Key saved in the backend Windows Credential Manager. No provider request was made.");
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not save this provider key.");
    } finally {
      setKeys((current) => ({ ...current, [providerId]: "" }));
      setBusy("");
    }
  };

  const testConnection = async (provider: Provider) => {
    if (!window.confirm(`Contact ${provider.name} to verify the key and list available models? This will not generate content.`)) return;
    setBusy(`${provider.id}:connection`);
    setError("");
    setNotice("");
    try {
      const response = await fetch(`${apiUrl}/api/providers/${provider.id}/test-connection`, {
        method: "POST",
      });
      if (!response.ok) throw await responseError(response);
      setNotice(`${provider.name} connection test completed. Model availability is reported per capability.`);
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Provider connection test failed.");
      await refresh();
    } finally {
      setBusy("");
    }
  };

  const disconnectProvider = async (provider: Provider) => {
    if (!window.confirm(`Remove ${provider.name}'s key from Windows Credential Manager?`)) return;
    setBusy(`${provider.id}:disconnect`);
    setError("");
    setNotice("");
    try {
      const response = await fetch(`${apiUrl}/api/providers/${provider.id}/key`, {
        method: "DELETE",
      });
      if (!response.ok) throw await responseError(response);
      const result = (await response.json()) as { message: string };
      setNotice(result.message);
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not disconnect provider.");
    } finally {
      setBusy("");
    }
  };

  const testGeneration = async (provider: Provider, capability: Capability) => {
    if (!window.confirm(
      `Send a real ${capabilityLabels[capability].toLowerCase()} generation request to ${provider.name}? This uses provider quota and may incur charges.`,
    )) return;
    setBusy(`${provider.id}:${capability}`);
    setError("");
    setNotice("");
    try {
      const response = await fetch(`${apiUrl}/api/providers/${provider.id}/generation-test`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ capability, prompt: generationPrompts[capability] }),
      });
      if (!response.ok) throw await responseError(response);
      const result = (await response.json()) as GenerationResult;
      setGenerationResults((current) => ({ ...current, [`${provider.id}:${capability}`]: result }));
      setNotice(`${capabilityLabels[capability]} generation succeeded with ${result.model}.`);
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Generation test failed.");
      await refresh();
    } finally {
      setBusy("");
    }
  };

  const saveTextPreferences = async () => {
    const textPreference = preferences.find((item) => item.capability === "text");
    if (!textPreference) return;
    setBusy("preferences");
    setError("");
    setNotice("");
    try {
      const response = await fetch(`${apiUrl}/api/providers/preferences`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(textPreference),
      });
      if (!response.ok) throw await responseError(response);
      setNotice("Provider routing preferences saved. Paid fallback remains opt-in.");
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not save provider preferences.");
    } finally {
      setBusy("");
    }
  };

  const updateTextPreference = (field: keyof Preference, value: string | number) => {
    setPreferences((current) => current.map((item) => item.capability === "text"
      ? {
          ...item,
          [field]: field === "fallback_provider" && value === ""
            ? null
            : value,
          ...(field === "primary_provider" && item.fallback_provider === value
            ? { fallback_provider: null }
            : {}),
        }
      : item));
  };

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
        <a href="/" className="nav-item"><span className="nav-icon">✳</span>AI Studio</a>
        <a href="/#library" className="nav-item"><span className="nav-icon">▧</span>Media Library</a>
        <div className="nav-label">CONFIGURE</div>
        <a href="/settings/providers" className="nav-item active"><span className="nav-icon">⚙</span>AI Providers<span className="nav-dot" /></a>
      </aside>

      <section className="main-panel">
        <header className="topbar">
          <div className="breadcrumbs"><a href="/">Workspace</a><span className="crumb-slash">/</span><strong>AI Provider Settings</strong></div>
          <div className="topbar-right"><span className="status-pill"><span />Local-only settings</span><span className="top-avatar">A</span></div>
        </header>

        <div className="content provider-settings">
          <div className="welcome-row">
            <div>
              <div className="eyebrow"><span className="sparkle">✳</span> PROVIDER CONTROL CENTER</div>
              <h1>AI Provider <span>Settings.</span></h1>
              <p className="intro">Manage backend credentials, model compatibility, and explicit provider tests.</p>
            </div>
          </div>

          <div className="provider-security-note">
            API keys are sent only to this backend and stored in Windows Credential Manager. They are never returned to the browser or written to the app database.
            Connecting stores a key only. Connection and generation tests contact the selected provider only after you confirm.
          </div>
          {error && <div className="error-banner" role="alert"><span>!</span>{error}<button type="button" onClick={() => setError("")} aria-label="Dismiss error">×</button></div>}
          {notice && <div className="provider-notice" role="status">{notice}</div>}
          {loading && <div className="empty-state">Loading provider settings…</div>}

          {snapshot && (
            <>
              <section className="provider-routing">
                <div className="section-kicker">AUTOMATIC TEXT ROUTING</div>
                <h2>Primary and backup provider</h2>
                <p>Backup runs only after a compatible provider failure and only when enabled. Groq usage may be paid.</p>
                {(() => {
                  const textPreference = preferences.find((item) => item.capability === "text");
                  if (!textPreference) return null;
                  const textProviders = snapshot.providers.filter((provider) => provider.capabilities.includes("text"));
                  return (
                    <div className="provider-routing-fields">
                      <label>Primary
                        <select value={textPreference.primary_provider} onChange={(event) => updateTextPreference("primary_provider", event.target.value)}>
                          {textProviders.map((provider) => <option key={provider.id} value={provider.id}>{provider.name}</option>)}
                        </select>
                      </label>
                      <label>Backup
                        <select
                          value={textPreference.fallback_provider ?? ""}
                          onChange={(event) => updateTextPreference("fallback_provider", event.target.value || "")}
                        >
                          <option value="">None</option>
                          {textProviders.filter((provider) => provider.id !== textPreference.primary_provider).map((provider) => (
                            <option key={provider.id} value={provider.id}>{provider.name}</option>
                          ))}
                        </select>
                      </label>
                      <label className="provider-fallback-toggle">
                        <input
                          type="checkbox"
                          checked={Boolean(textPreference.allow_fallback)}
                          onChange={(event) => updateTextPreference("allow_fallback", Number(event.target.checked))}
                        />
                        Allow automatic fallback (may use provider quota or billing)
                      </label>
                      <button className="run-workflow-button" type="button" onClick={() => void saveTextPreferences()} disabled={busy !== ""}>
                        Save routing
                      </button>
                    </div>
                  );
                })()}
              </section>

              <section className="provider-card-list" aria-label="AI providers">
                {snapshot.providers.map((provider) => (
                  <article className="provider-card" key={provider.id}>
                    <div className="provider-card-heading">
                      <div>
                        <div className="section-kicker">AI PROVIDER</div>
                        <h2>{provider.name}</h2>
                      </div>
                      <span className={`provider-key-status status-${statusClass(provider.key_status)}`}>{provider.key_status}</span>
                    </div>
                    <div className="provider-capability-list">
                      {provider.capabilities.map((capability) => (
                        <div className="provider-capability" key={capability}>
                          <div>
                            <strong>{capabilityLabels[capability] ?? capability}</strong>
                            <small>{provider.models[capability] ?? "No model configured"}</small>
                          </div>
                          <span className={`provider-state state-${statusClass(provider.connection_status[capability] ?? "Not Tested")}`}>
                            Connection: {provider.connection_status[capability] ?? "Not Tested"}
                          </span>
                          <span className={`provider-state state-${statusClass(provider.model_status[capability] ?? "Not Tested")}`}>
                            Model: {provider.model_status[capability] ?? "Not Tested"}
                          </span>
                          {["text", "image_generation", "video_generation"].includes(capability) && (
                            <span className={`provider-state state-${statusClass(provider.generation_status[capability] ?? "Not Tested")}`}>
                              Generation: {provider.generation_status[capability] ?? "Not Tested"}
                            </span>
                          )}
                          {provider.status_detail[capability] && <small className="provider-detail">{provider.status_detail[capability]}</small>}
                        </div>
                      ))}
                    </div>
                    <div className="provider-meta">
                      <div><strong>Quota</strong><span>{typeof provider.quota_info === "string" ? provider.quota_info : JSON.stringify(provider.quota_info)}</span></div>
                      <p>{provider.pricing_note}</p>
                      <small>Key source: {provider.key_source}</small>
                    </div>
                    <form className="provider-connect-form" onSubmit={(event) => void connectProvider(event, provider.id)}>
                      <label htmlFor={`provider-key-${provider.id}`}>API Key</label>
                      <input
                        id={`provider-key-${provider.id}`}
                        type="password"
                        autoComplete="new-password"
                        spellCheck={false}
                        value={keys[provider.id] ?? ""}
                        onChange={(event) => setKeys((current) => ({ ...current, [provider.id]: event.target.value }))}
                        placeholder={provider.key_status === "Key Configured" ? "Enter a new key to replace the saved key" : "Paste provider API key"}
                        aria-label={`${provider.name} API key`}
                      />
                      <div className="provider-actions">
                        <button className="run-workflow-button" type="submit" disabled={busy !== "" || !(keys[provider.id] ?? "").trim()}>
                          {busy === `${provider.id}:connect` ? "Saving…" : "Connect"}
                        </button>
                        <button className="refresh-button" type="button" onClick={() => void testConnection(provider)} disabled={busy !== "" || provider.key_status !== "Key Configured"}>
                          {busy === `${provider.id}:connection` ? "Testing…" : "Test Connection"}
                        </button>
                        <button className="refresh-button" type="button" onClick={() => void disconnectProvider(provider)} disabled={busy !== "" || provider.key_source === "Environment" || provider.key_status !== "Key Configured"}>
                          Disconnect
                        </button>
                      </div>
                    </form>

                    {(provider.id === "gemini" || provider.id === "groq") && (
                      <div className="provider-generation-tests">
                        <strong>Explicit generation tests</strong>
                        {(["text", "image_generation", "video_generation"] as Capability[])
                          .filter((capability) => provider.capabilities.includes(capability))
                          .map((capability) => (
                            <div className="provider-generation-row" key={capability}>
                              <span>{capabilityLabels[capability]}</span>
                              <button
                                className="refresh-button"
                                type="button"
                                onClick={() => void testGeneration(provider, capability)}
                                disabled={
                                  busy !== ""
                                  || provider.key_status !== "Key Configured"
                                  || provider.model_status[capability] !== "Available"
                                }
                              >
                                {busy === `${provider.id}:${capability}` ? "Generating…" : `Test ${capabilityLabels[capability]}`}
                              </button>
                              {generationResults[`${provider.id}:${capability}`]?.text && (
                                <small>{generationResults[`${provider.id}:${capability}`].text}</small>
                              )}
                              {generationResults[`${provider.id}:${capability}`]?.generated_asset && (
                                <a
                                  href={`${apiUrl}/api/media/${generationResults[`${provider.id}:${capability}`].generated_asset?.id}/content`}
                                >
                                  Open generated file: {generationResults[`${provider.id}:${capability}`].generated_asset?.original_filename}
                                </a>
                              )}
                            </div>
                          ))}
                      </div>
                    )}
                  </article>
                ))}
              </section>
            </>
          )}
          <footer className="footer"><span>CREATEFLOW <i>·</i> PROVIDER SETTINGS</span><a href="/">Back to Studio</a></footer>
        </div>
      </section>
    </main>
  );
}
