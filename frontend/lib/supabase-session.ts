import type { Session, SupabaseClient } from "@supabase/supabase-js";

const pendingRefreshes = new WeakMap<SupabaseClient, Promise<Session>>();

async function refreshSessionOnce(supabase: SupabaseClient): Promise<Session> {
  const pending = pendingRefreshes.get(supabase);
  if (pending) return pending;

  const refresh = (async () => {
    const { data, error } = await supabase.auth.refreshSession();
    if (!error && data.session) return data.session;

    const refreshDetail = error?.message ?? "Supabase tidak mengembalikan sesi baru";
    // A rejected refresh token cannot be reused. The user authorized creating a
    // replacement anonymous session so project loading can continue without a
    // login prompt. The new user is still subject to the existing RLS policies.
    const { data: anonymousData, error: anonymousError } = await supabase.auth.signInAnonymously();
    if (anonymousError || !anonymousData.session) {
      const anonymousDetail = anonymousError?.message ?? "Supabase tidak mengembalikan sesi anonim baru";
      throw new Error(
        `Sesi Supabase tidak dapat diperbarui (${refreshDetail}) dan sesi anonim baru gagal (${anonymousDetail}). Upload belum dikirim.`,
      );
    }
    return anonymousData.session;
  })();
  pendingRefreshes.set(supabase, refresh);
  try {
    return await refresh;
  } finally {
    if (pendingRefreshes.get(supabase) === refresh) pendingRefreshes.delete(supabase);
  }
}

export async function fetchWithSupabaseSession(
  supabase: SupabaseClient,
  session: Session,
  input: string,
  init: RequestInit = {},
): Promise<{ response: Response; session: Session }> {
  const send = (accessToken: string) => {
    const headers = new Headers(init.headers);
    headers.set("Authorization", `Bearer ${accessToken}`);
    return fetch(input, { ...init, headers });
  };

  let currentSession = session;
  let response = await send(currentSession.access_token);
  if (response.status === 401) {
    const { data } = await supabase.auth.getSession();
    if (data.session && data.session.access_token !== currentSession.access_token) {
      currentSession = data.session;
    } else {
      currentSession = await refreshSessionOnce(supabase);
    }
    response = await send(currentSession.access_token);
  }
  return { response, session: currentSession };
}
