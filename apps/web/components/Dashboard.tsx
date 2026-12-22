"use client";

import Link from "next/link";
import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { api, devAuth, supabase, type Application, type Job, type Page, type User } from "../lib/api";

type View = "overview" | "applications" | "jobs" | "profile";
const nav: { id: View; label: string; icon: string }[] = [
  { id: "overview", label: "Overview", icon: "grid" },
  { id: "applications", label: "Applications", icon: "layers" },
  { id: "jobs", label: "Job board", icon: "brief" },
  { id: "profile", label: "Profile", icon: "user" },
];
const paths: Record<string, string> = {
  grid: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  layers: "M3 8l9-5 9 5-9 5-9-5z M3 12l9 5 9-5 M3 16l9 5 9-5",
  brief: "M3 7h18v13H3z M8 7V4h8v3 M3 12h18 M10 12v2h4v-2",
  user: "M16 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0z M4 21v-2a8 8 0 0 1 16 0v2",
  arrow: "M5 12h14 M13 6l6 6-6 6",
  check: "M5 12l4 4L19 6",
  clock: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z M12 7v5l3 2",
  alert: "M12 3l10 18H2L12 3z M12 9v5 M12 17v1",
  skip: "M4 12h14 M14 8l4 4-4 4 M20 5v14",
  upload: "M12 16V4 M7 9l5-5 5 5 M4 16v5h16v-5",
};
function Icon({ name, size = 20 }: { name: string; size?: number }) {
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden><path d={paths[name] || ""} /></svg>;
}
function Badge({ status }: { status: string }) {
  return <span className={"badge badge-" + status}><i />{status.replaceAll("_", " ")}</span>;
}
function Panel({ title, subtitle, action, children }: { title: string; subtitle?: string; action?: ReactNode; children: ReactNode }) {
  return <section className="panel"><div className="panel-head"><div><h2>{title}</h2>{subtitle && <p>{subtitle}</p>}</div>{action}</div>{children}</section>;
}
function Empty({ children }: { children: ReactNode }) { return <div className="empty">{children}</div>; }

export default function Dashboard({ view }: { view: View }) {
  const [tenant, setTenant] = useState("");
  const [saved, setSaved] = useState<string[]>([]);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState("");
  const [apps, setApps] = useState<Page<Application> | null>(null);
  const [jobs, setJobs] = useState<Page<Job> | null>(null);
  const [jobMap, setJobMap] = useState<Record<string, Job>>({});
  const [user, setUser] = useState<User | null>(null);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [filter, setFilter] = useState("");
  const [page, setPage] = useState(1);
  const [revision, setRevision] = useState(0);
  const [shot, setShot] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [draftId, setDraftId] = useState("");
  const [notice, setNotice] = useState("");
  const [signedIn, setSignedIn] = useState(false);

  useEffect(() => {
    if (devAuth) {
      const id = localStorage.getItem("autoapply.tenant") || "";
      setTenant(id); setDraftId(id);
      try { setSaved(JSON.parse(localStorage.getItem("autoapply.tenants") || "[]")); } catch { setSaved([]); }
      setReady(true);
    } else if (supabase) {
      supabase.auth.getSession().then(({ data }) => { setSignedIn(!!data.session); setReady(true); });
      const { data } = supabase.auth.onAuthStateChange((_event, session) => { setSignedIn(!!session); setRevision(v => v + 1); });
      return () => data.subscription.unsubscribe();
    } else setReady(true);
  }, []);

  useEffect(() => {
    if (!ready || (devAuth ? !tenant : !signedIn)) return;
    let active = true;
    setError("");
    const load = async () => {
      if (view === "overview") {
        const statuses = ["queued", "applied", "needs_action", "skipped"];
        const [recent, totals] = await Promise.all([
          api<Page<Application>>("/applications?page_size=6"),
          Promise.all(statuses.map(s => api<Page<Application>>("/applications?status=" + s + "&page_size=1")))
        ]);
        if (!active) return;
        setApps(recent); setCounts(Object.fromEntries(statuses.map((s, i) => [s, totals[i].total])));
        await loadJobNames(recent.items, active, setJobMap);
      } else if (view === "applications") {
        const result = await api<Page<Application>>("/applications?page=" + page + "&page_size=20" + (filter ? "&status=" + filter : ""));
        if (!active) return;
        setApps(result); await loadJobNames(result.items, active, setJobMap);
      } else if (view === "jobs") {
        const result = await api<Page<Job>>("/jobs?page=" + page + "&page_size=20");
        if (active) setJobs(result);
      } else {
        const result = await api<User>("/me");
        if (active) setUser(result);
      }
    };
    load().catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [view, ready, tenant, signedIn, page, filter, revision]);

  function selectTenant(id: string) {
    localStorage.setItem("autoapply.tenant", id);
    const next = [...new Set([...saved, id].filter(Boolean))];
    localStorage.setItem("autoapply.tenants", JSON.stringify(next));
    setSaved(next); setTenant(id); setDraftId(id); setRevision(v => v + 1);
  }
  async function createUser(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); const form = new FormData(e.currentTarget);
    try {
      const result = await api<User>("/users", { method: "POST", body: JSON.stringify({ full_name: form.get("name"), email: form.get("email") }) });
      selectTenant(result.id); setShowCreate(false); setNotice("Workspace created.");
    } catch (e) { setError((e as Error).message); }
  }
  async function login(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); const form = new FormData(e.currentTarget);
    if (!supabase) return;
    const { error } = await supabase.auth.signInWithPassword({ email: String(form.get("email")), password: String(form.get("password")) });
    if (error) setError("Sign in failed. Check your credentials.");
  }
  async function retry(id: string) {
    try { await api("/applications/" + id + "/retry", { method: "POST" }); setNotice("Application queued."); setRevision(v => v + 1); }
    catch (e) { setError((e as Error).message); }
  }
  async function screenshot(id: string) {
    try { const data = await api<{url: string}>("/applications/" + id + "/screenshot-url"); setShot(data.url); }
    catch (e) { setError((e as Error).message); }
  }
  async function saveProfile(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); const form = new FormData(e.currentTarget);
    const list = (key: string) => String(form.get(key) || "").split(",").map(s => s.trim()).filter(Boolean);
    try {
      const result = await api<User>("/me", { method: "PATCH", body: JSON.stringify({
        target_roles: list("target_roles"), keywords: list("keywords"), exclude_keywords: list("exclude_keywords"),
        preferred_locations: list("preferred_locations"), remote_ok: form.get("remote_ok") === "on",
        phone: form.get("phone"), linkedin_url: form.get("linkedin_url"), github_url: form.get("github_url"), portfolio_url: form.get("portfolio_url")
      }) });
      setUser(result); setNotice("Profile saved.");
    } catch (e) { setError((e as Error).message); }
  }
  async function upload(e: FormEvent<HTMLFormElement>) {
    e.preventDefault(); const element = e.currentTarget; const form = new FormData(element); form.set("is_primary", "true");
    try { await api("/resumes", { method: "POST", body: form }); setNotice("Resume uploaded."); element.reset(); }
    catch (e) { setError((e as Error).message); }
  }
  const current = nav.find(n => n.id === view)!;
  const connected = ready && (devAuth ? !!tenant : signedIn);
  const p = user?.profile_json || {};
  const value = (key: string) => Array.isArray(p[key]) ? (p[key] as string[]).join(", ") : String(p[key] || "");

  return <div className="shell">
    <aside className="sidebar">
      <Link href="/" className="brand"><span className="brand-mark"><svg viewBox="0 0 32 32" fill="none"><path d="M7 23L15.5 7 25 23H19L15.5 16 12 23Z" fill="white"/><path d="M7 26h18" stroke="white" strokeWidth="2" strokeLinecap="round"/></svg></span><span>Autoapply<small>Workspace</small></span></Link>
      <div className="nav-label">WORKSPACE</div>
      <nav>{nav.map(n => <Link key={n.id} className={"nav-item " + (view === n.id ? "selected" : "")} href={n.id === "overview" ? "/" : "/" + n.id}><Icon name={n.icon}/>{n.label}</Link>)}</nav>
      <div className="side-bottom">
        <div className="nav-label">{devAuth ? "LOCAL WORKSPACE" : "ACCOUNT"}</div>
        {devAuth ? <><select aria-label="Select workspace" value={tenant} onChange={e => selectTenant(e.target.value)}><option value="">Select workspace</option>{saved.map(id => <option key={id} value={id}>{id.slice(0, 8)}…</option>)}</select>
          <button className="side-button" onClick={() => setShowCreate(true)}>+ Create Dev User</button></> :
          <span className="muted">{signedIn ? "Signed in" : "Sign in to continue"}</span>}
        {!devAuth && signedIn && <button className="side-button" onClick={() => supabase?.auth.signOut()}>Sign out</button>}
      </div>
    </aside>
    <main className="main">
      <header className="topbar"><div className="crumb">Workspace <span>/</span> <strong>{current.label}</strong></div><span className="workspace-pill"><i/> {devAuth ? "Local workspace" : "Workspace"}</span></header>
      <div className="content">
        {error && <div className="message error" role="alert">{error}<button onClick={() => setError("")}>Dismiss</button></div>}
        {notice && <div className="message" role="status">{notice}<button onClick={() => setNotice("")}>Dismiss</button></div>}
        <div className="page-heading"><div className="eyebrow"><span/> AUTOAPPLY WORKSPACE</div>
          <h1>{view === "overview" ? "Overview" : view === "jobs" ? "Job board" : view === "profile" ? "Your profile" : "Applications"}</h1>
          <p>{({overview: "A clear view of your application activity.", applications: "Track your applications and take action when needed.", jobs: "Explore roles discovered across your selected companies.", profile: "Manage your preferences and primary resume."})[view]}</p>
        </div>
        {!connected && ready && <Panel title={devAuth ? "Select a workspace" : "Sign in"} subtitle={devAuth ? "Choose a local user in the sidebar or create one." : "Access your application workspace."}>
          {!devAuth && supabase && <form className="form-body" onSubmit={login}><input name="email" type="email" placeholder="Email" required/><input name="password" type="password" placeholder="Password" required/><button className="primary">Sign in</button></form>}
        </Panel>}
        {connected && view === "overview" && <>
          <div className="stats">{[
            ["queued", "Queued", "clock"], ["applied", "Applied", "check"], ["needs_action", "Needs action", "alert"], ["skipped", "Skipped", "skip"]
          ].map(([key, label, icon]) => <div className={"stat stat-" + key} key={key}><div className="stat-icon"><Icon name={icon}/></div><div className="stat-number">{counts[key] ?? "—"}</div><div className="stat-label">{label}</div></div>)}</div>
          <Panel title="Recent activity" subtitle="Your latest applications in one place." action={<Link className="text-link" href="/applications">View all <Icon name="arrow" size={16}/></Link>}>
            <ApplicationTable items={apps?.items || []} jobs={jobMap} onShot={screenshot} onRetry={retry}/>
          </Panel>
        </>}
        {connected && view === "applications" && <Panel title="Application history" subtitle="Filter and manage your applications." action={<select value={filter} onChange={e => { setFilter(e.target.value); setPage(1); }}><option value="">All statuses</option>{["queued","applying","applied","needs_action","skipped","failed"].map(s => <option key={s} value={s}>{s.replaceAll("_", " ")}</option>)}</select>}>
          <ApplicationTable items={apps?.items || []} jobs={jobMap} onShot={screenshot} onRetry={retry}/>
          <Pagination page={page} hasNext={!!apps?.has_next} setPage={setPage}/>
        </Panel>}
        {connected && view === "jobs" && <Panel title="Discovered jobs" subtitle="Roles from your monitored job boards.">
          {!jobs?.items.length ? <Empty>No jobs found yet.</Empty> : <div className="table-wrap"><table><thead><tr><th>Role</th><th>Company</th><th>Location</th><th>Source</th></tr></thead><tbody>{jobs.items.map(j => <tr key={j.id}><td><a href={j.url} target="_blank" rel="noreferrer">{j.title} ↗</a></td><td>{j.company_slug}</td><td>{j.location || "—"}</td><td>{j.ats}</td></tr>)}</tbody></table></div>}
          <Pagination page={page} hasNext={!!jobs?.has_next} setPage={setPage}/>
        </Panel>}
        {connected && view === "profile" && user && <>
          <Panel title="Matching preferences" subtitle={user.full_name + " · " + user.email}>
            <form className="form-body" onSubmit={saveProfile} key={user.id}>
              <div className="form-grid">{[
                ["target_roles","Target roles"], ["keywords","Keywords"], ["exclude_keywords","Exclude keywords"], ["preferred_locations","Preferred locations"],
                ["phone","Phone"], ["linkedin_url","LinkedIn URL"], ["github_url","GitHub URL"], ["portfolio_url","Portfolio URL"]
              ].map(([key, label]) => <label key={key}>{label}<input name={key} defaultValue={value(key)} /></label>)}</div>
              <label className="check"><input type="checkbox" name="remote_ok" defaultChecked={p.remote_ok !== false}/> Accept remote roles</label>
              <button className="primary">Save profile</button>
            </form>
          </Panel>
          <Panel title="Primary resume" subtitle="Upload a PDF to use for matching and applications."><form className="form-body" onSubmit={upload}><input name="file" type="file" accept="application/pdf" required/><button className="primary"><Icon name="upload" size={17}/> Upload PDF</button></form></Panel>
        </>}
      </div>
    </main>
    {showCreate && <div className="overlay"><div className="modal"><h2>Create Dev User</h2><form className="form-body" onSubmit={createUser}><label>Full name<input name="name" required/></label><label>Email<input name="email" type="email" required/></label><div className="actions"><button type="button" onClick={() => setShowCreate(false)}>Cancel</button><button className="primary">Create workspace</button></div></form></div></div>}
    {shot && <div className="overlay" onClick={() => setShot("")}><div className="modal screenshot" onClick={e => e.stopPropagation()}><div className="panel-head"><h2>Application screenshot</h2><button onClick={() => setShot("")}>Close</button></div><img src={shot} alt="Application form screenshot"/></div></div>}
  </div>;
}

async function loadJobNames(items: Application[], active: boolean, setter: (v: Record<string, Job>) => void) {
  const ids = [...new Set(items.map(a => a.job_id))];
  const jobs = await Promise.all(ids.map(id => api<Job>("/jobs/" + id).catch(() => null)));
  if (active) setter(Object.fromEntries(jobs.filter((j): j is Job => !!j).map(j => [j.id, j])));
}
function ApplicationTable({ items, jobs, onShot, onRetry }: { items: Application[]; jobs: Record<string, Job>; onShot: (id: string) => void; onRetry: (id: string) => void }) {
  if (!items.length) return <Empty>No applications yet. Discovered matches will appear here.</Empty>;
  return <div className="table-wrap"><table><thead><tr><th>Role</th><th>Match</th><th>Status</th><th>Actions</th></tr></thead><tbody>{items.map(a => <tr key={a.id}>
    <td><strong>{jobs[a.job_id]?.url ? <a href={jobs[a.job_id].url} target="_blank" rel="noreferrer">{jobs[a.job_id].title} ↗</a> : "Application"}</strong><small>{jobs[a.job_id]?.company_slug || ""}</small></td>
    <td>{a.match_score == null ? "—" : Math.round(a.match_score) + "%"}</td><td><Badge status={a.status}/></td>
    <td><div className="actions">{a.screenshot_s3_key && <button onClick={() => onShot(a.id)}>View</button>}{["failed","needs_action"].includes(a.status) && <button onClick={() => onRetry(a.id)}>Retry</button>}</div></td>
  </tr>)}</tbody></table></div>;
}
function Pagination({ page, hasNext, setPage }: { page: number; hasNext: boolean; setPage: (n: number) => void }) {
  return <div className="pagination"><button disabled={page <= 1} onClick={() => setPage(page - 1)}>Previous</button><span>Page {page}</span><button disabled={!hasNext} onClick={() => setPage(page + 1)}>Next</button></div>;
}
