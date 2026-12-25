"use client";

import { FormEvent, useEffect, useState } from "react";
import type { Session } from "@supabase/supabase-js";
import { getSupabaseBrowserClient } from "../lib/supabase-browser";
import { fetchWithSupabaseSession } from "../lib/supabase-session";

const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8001";

type Project = { id: string; name: string; description?: string };
type ProjectContextChange = (token: string | null, projectId: string | null) => void;

export default function ProjectSetup({
  onContextChange,
}: {
  onContextChange: ProjectContextChange;
}) {
  const supabase = getSupabaseBrowserClient();
  const [session, setSession] = useState<Session | null>(null);
  const [checkingSession, setCheckingSession] = useState(true);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [projects, setProjects] = useState<Project[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState("");
  const [loadedProjectsForUser, setLoadedProjectsForUser] = useState<string | null>(null);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");

  useEffect(() => {
    if (!supabase) {
      setCheckingSession(false);
      return;
    }
    let active = true;
    const { data: listener } = supabase.auth.onAuthStateChange((_event, nextSession) => {
      setSession(nextSession);
    });
    void (async () => {
      const { data, error: sessionError } = await supabase.auth.getSession();
      if (!active) return;
      if (sessionError) {
        setError("Tidak dapat membaca sesi Supabase.");
        setCheckingSession(false);
        return;
      }
      if (data.session) {
        setSession(data.session);
        setCheckingSession(false);
        return;
      }
      const { data: anonymousData, error: anonymousError } = await supabase.auth.signInAnonymously();
      if (!active) return;
      if (anonymousError || !anonymousData.session) {
        const detail = anonymousError?.message.toLowerCase() ?? "";
        if (detail.includes("anonymous") || detail.includes("disabled")) {
          setError("Aktifkan Anonymous Sign-Ins di Supabase Dashboard → Authentication → Settings, lalu muat ulang halaman.");
        } else {
          setError("Supabase belum membuat sesi otomatis. Periksa koneksi dan pengaturan Auth project.");
        }
      } else {
        setSession(anonymousData.session);
      }
      setCheckingSession(false);
    })().catch(() => {
      if (!active) return;
      setError("Tidak dapat terhubung ke Supabase Auth. Periksa URL dan anon key publik.");
      setCheckingSession(false);
    });
    return () => {
      active = false;
      listener.subscription.unsubscribe();
    };
  }, [supabase]);

  useEffect(() => {
    if (!session || !supabase) {
      setProjects([]);
      setSelectedProjectId("");
      setLoadedProjectsForUser(null);
      return;
    }
    let active = true;
    setProjects([]);
    setSelectedProjectId("");
    setLoadedProjectsForUser(null);
    setError("");
    void fetchWithSupabaseSession(supabase, session, `${apiUrl}/api/shared/projects`, {
      cache: "no-store",
    })
      .then(async ({ response, session: activeSession }) => {
        if (activeSession.access_token !== session.access_token) setSession(activeSession);
        const result = (await response.json().catch(() => null)) as
          | (Project[] & { detail?: string })
          | null;
        if (!response.ok) throw new Error(result?.detail ?? `Gagal memuat project (HTTP ${response.status}).`);
        return result ?? [];
      })
      .then((result) => {
        if (!active) return;
        setProjects(result);
        const storageKey = `createflow:project:${session.user.id}`;
        const preferred = localStorage.getItem(storageKey);
        const chosen = result.find((item) => item.id === preferred)
          ?? (result.length === 1 ? result[0] : undefined);
        setSelectedProjectId(chosen?.id ?? "");
        if (chosen) localStorage.setItem(storageKey, chosen.id);
        else localStorage.removeItem(storageKey);
        setLoadedProjectsForUser(session.user.id);
      })
      .catch((reason: unknown) => {
        if (active) {
          setProjects([]);
          setSelectedProjectId("");
          setLoadedProjectsForUser(session.user.id);
          setError(reason instanceof Error ? reason.message : "Project tidak dapat dimuat.");
        }
      });
    return () => {
      active = false;
    };
  }, [session, supabase]);

  useEffect(() => {
    if (checkingSession) return;
    if (session && loadedProjectsForUser !== session.user.id) return;
    const projectId = selectedProjectId || null;
    const selectedProject = session && projectId
      ? projects.find((project) => project.id === projectId)
      : undefined;
    const activeProjectId = selectedProject?.id ?? null;
    if (session && activeProjectId) {
      localStorage.setItem(`createflow:project:${session.user.id}`, activeProjectId);
    }
    onContextChange(
      session?.access_token ?? null,
      activeProjectId,
    );
  }, [checkingSession, loadedProjectsForUser, onContextChange, projects, selectedProjectId, session]);

  const createProject = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!supabase || !session) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const { data, error: sessionError } = await supabase.auth.getSession();
      const currentSession = data.session;
      if (sessionError || !currentSession) throw new Error("Sesi Supabase tidak tersedia.");

      const { response, session: activeSession } = await fetchWithSupabaseSession(
        supabase,
        currentSession,
        `${apiUrl}/api/shared/projects`,
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ name: name.trim(), description: description.trim() }),
        },
      );
      if (activeSession.access_token !== session.access_token) {
        setSession(activeSession);
        await supabase.auth.setSession({
          access_token: activeSession.access_token,
          refresh_token: activeSession.refresh_token,
        });
      }
      const result = (await response.json().catch(() => null)) as (Project & { detail?: string }) | null;
      if (!response.ok) throw new Error(result?.detail ?? `Pembuatan project gagal (HTTP ${response.status}).`);
      if (!result || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(result.id)) {
        throw new Error("Backend tidak mengembalikan UUID project yang valid.");
      }
      const created = { ...result, name: result.name || name.trim() };
      setProjects((current) => [created, ...current.filter((item) => item.id !== result.id)]);
      setSelectedProjectId(result.id);
      setNotice("Project berhasil dibuat.");
      setName("");
      setDescription("");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Project gagal dibuat.");
    } finally {
      setBusy(false);
    }
  };

  const linkAccount = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!supabase || !session) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const { error: linkError } = await supabase.auth.updateUser({
        email: email.trim(),
        password,
      });
      if (linkError) throw linkError;
      setNotice("Periksa email untuk mengonfirmasi akun. Setelah dikonfirmasi, project ini tetap terhubung ke akun Anda.");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Akun permanen tidak dapat ditautkan.");
    } finally {
      setPassword("");
      setBusy(false);
    }
  };

  const signIn = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!supabase) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const { error: signInError } = await supabase.auth.signInWithPassword({
        email: email.trim(),
        password,
      });
      if (signInError) throw signInError;
      setNotice("Berhasil masuk.");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Tidak dapat masuk ke akun.");
    } finally {
      setPassword("");
      setBusy(false);
    }
  };

  const signOut = async () => {
    if (!supabase) return;
    setBusy(true);
    setError("");
    try {
      const { error: signOutError } = await supabase.auth.signOut();
      if (signOutError) throw signOutError;
      setNotice("Anda sudah keluar. Masuk kembali untuk membuka project tersimpan.");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Tidak dapat keluar dari akun.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="project-setup" aria-labelledby="project-setup-heading">
      <div className="project-setup-heading">
        <div>
          <div className="section-kicker">SUPABASE WORKSPACE</div>
          <h2 id="project-setup-heading">Project penyimpanan media</h2>
          <p>Pilih project tujuan penyimpanan. File gambar tetap diunggah dari perangkat melalui bagian “Bring your media”.</p>
        </div>
      </div>

      {!supabase && <p className="project-message project-error" role="alert">Konfigurasi Supabase frontend belum lengkap. Isi URL project dan anon key publik di `frontend/.env.local`, lalu mulai ulang frontend.</p>}
      {supabase && checkingSession && <p className="project-message">Menyambungkan ke Supabase…</p>}
      {session && (
        <>
          <div className="project-session">
            Session aktif <strong>{session.user.is_anonymous ? "· anonim" : "· akun permanen"}</strong>
            {!session.user.is_anonymous && (
              <button type="button" className="project-secondary-button" onClick={() => void signOut()} disabled={busy}>
                Keluar
              </button>
            )}
          </div>
          {projects.length > 0 && (
            <label className="project-selector">Project aktif
              <select value={selectedProjectId} onChange={(event) => setSelectedProjectId(event.target.value)}>
                {projects.length > 1 && <option value="">Pilih project…</option>}
                {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </select>
            </label>
          )}
          {loadedProjectsForUser === session.user.id && projects.length === 0 && (
            <p className="project-message" role="status">
              Sesi aktif tidak memiliki project yang dapat diakses. Project dari sesi lama hanya bisa dipakai jika user ini memiliki membership sesuai RLS; masuk dengan akun pemilik lama atau buat project secara manual.
            </p>
          )}
          <form className="project-form" onSubmit={(event) => void createProject(event)}>
            <label>Nama project<input required minLength={1} maxLength={160} value={name} onChange={(event) => setName(event.target.value)} placeholder="Contoh: AI Content Workspace" /></label>
            <label>Deskripsi (opsional)<textarea maxLength={4000} rows={2} value={description} onChange={(event) => setDescription(event.target.value)} placeholder="Tujuan project ini" /></label>
            <button className="project-primary-button" type="submit" disabled={busy || !name.trim()}>{busy ? "Membuat project…" : "Buat project"}</button>
          </form>
        </>
      )}
      {!session && supabase && !checkingSession && (
        <form className="project-form" onSubmit={(event) => void signIn(event)}>
          <label>Email akun<input type="email" autoComplete="email" required value={email} onChange={(event) => setEmail(event.target.value)} /></label>
          <label>Password<input type="password" autoComplete="current-password" minLength={8} required value={password} onChange={(event) => setPassword(event.target.value)} /></label>
          <button className="project-primary-button" type="submit" disabled={busy}>{busy ? "Memproses…" : "Masuk ke akun permanen"}</button>
        </form>
      )}

      {error && <p className="project-message project-error" role="alert">{error}</p>}
      {notice && <p className="project-message project-success" role="status">{notice}</p>}
      {session?.user.is_anonymous && (
        <>
          <form className="project-form" onSubmit={(event) => void linkAccount(event)}>
            <strong>Tautkan project anonim ke akun permanen</strong>
            <label>Email akun<input type="email" autoComplete="email" required value={email} onChange={(event) => setEmail(event.target.value)} /></label>
            <label>Password baru<input type="password" autoComplete="new-password" minLength={8} required value={password} onChange={(event) => setPassword(event.target.value)} /></label>
            <button className="project-secondary-button" type="submit" disabled={busy}>{busy ? "Memproses…" : "Tautkan email dan password"}</button>
          </form>
          <form className="project-form" onSubmit={(event) => void signIn(event)}>
            <strong>Sudah memiliki akun?</strong>
            <label>Email<input type="email" autoComplete="email" required value={email} onChange={(event) => setEmail(event.target.value)} /></label>
            <label>Password<input type="password" autoComplete="current-password" minLength={8} required value={password} onChange={(event) => setPassword(event.target.value)} /></label>
            <button className="project-secondary-button" type="submit" disabled={busy}>{busy ? "Memproses…" : "Masuk ke akun"}</button>
          </form>
        </>
      )}
    </section>
  );
}
