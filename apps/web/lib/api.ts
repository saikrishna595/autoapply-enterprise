import { createClient } from "@supabase/supabase-js";

export const devAuth = process.env.NEXT_PUBLIC_DEV_AUTH === "true";
const url = process.env.NEXT_PUBLIC_SUPABASE_URL;
const key = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;
export const supabase = url && key ? createClient(url, key) : null;
export const apiUrl = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  if (devAuth) {
    const id = localStorage.getItem("autoapply.tenant");
    if (id) headers.set("X-Tenant-Id", id);
  } else if (supabase) {
    const { data } = await supabase.auth.getSession();
    if (data.session) headers.set("Authorization", "Bearer " + data.session.access_token);
  }
  if (options.body && !(options.body instanceof FormData)) headers.set("Content-Type", "application/json");
  const response = await fetch(apiUrl + path, { ...options, headers, cache: "no-store" });
  if (!response.ok) throw new Error(response.status === 401 ? "Select a workspace or sign in to continue." : "Request failed (" + response.status + ").");
  return response.json() as Promise<T>;
}

export type Page<T> = { items: T[]; total: number; has_next: boolean; page: number; page_size: number };
export type Job = { id: string; title: string; company_slug: string; location: string; url: string; ats: string; discovered_at: string };
export type Application = { id: string; job_id: string; status: string; match_score: number | null; screenshot_s3_key: string | null; created_at: string };
export type User = { id: string; full_name: string; email: string; profile_json: Record<string, unknown> };
