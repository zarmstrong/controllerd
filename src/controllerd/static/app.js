(() => {
  "use strict";

  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const $ = (sel) => document.querySelector(sel);
  const logEl = $("#log");
  const titleEl = $("#console-title");
  const subEl = $("#console-sub");
  const statusEl = $("#console-status");
  const cancelBtn = $("#cancel-job");
  let source = null;
  let shownJob = null;
  let filter = "all";
  const TABS = ["all", "source", "image"];
  const wanted = String(location.hash || "").slice(1);
  let tab = TABS.includes(wanted) ? wanted : "all";

  // ---------- helpers ----------
  function toast(message, isError) {
    const el = $("#toast");
    el.textContent = message;
    el.classList.toggle("error", !!isError);
    el.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { el.hidden = true; }, 4500);
  }

  function reltime(ts) {
    const d = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (d < 60) return "just now";
    if (d >= 86400) return Math.floor(d / 86400) + "d ago";
    if (d >= 3600) return Math.floor(d / 3600) + "h ago";
    return Math.floor(d / 60) + "m ago";
  }

  function tickTimes() {
    document.querySelectorAll("time[data-ts]").forEach((t) => {
      const ts = Number(t.dataset.ts);
      if (ts) t.textContent = reltime(ts);
    });
  }

  async function post(url, body) {
    const res = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify(body || {}),
    });
    if (res.status === 401) { location.href = "/login"; return null; }
    let data = {};
    try { data = await res.json(); } catch (_) { /* empty body */ }
    if (!res.ok) throw new Error(data.error || res.statusText);
    return data;
  }

  async function refresh(name) {
    const res = await fetch("/partials/" + name, { credentials: "same-origin" });
    if (res.status === 401) { location.href = "/login"; return; }
    if (!res.ok) return;
    const el = $("#" + name);
    const html = await res.text();
    // Changelogs and commit lists the reader opened stay open across refreshes
    // (read once the new HTML is in hand: the reader may toggle one meanwhile).
    const open = new Set(Array.from(el.querySelectorAll("details[open][data-key]"), (d) => d.dataset.key));
    el.innerHTML = html;
    el.querySelectorAll("details[data-key]").forEach((d) => { if (open.has(d.dataset.key)) d.open = true; });
    if (name === "repos" || name === "tabs") applyFilter();
    if (name === "jobs") markActiveJob();
    tickTimes();
  }

  function refreshAll() {
    return Promise.all([refresh("repos"), refresh("summary"), refresh("tabs"), refresh("jobs"), refresh("checked-at")]);
  }

  function applyFilter() {
    document.querySelectorAll(".tab[data-tab]").forEach((t) => {
      const on = t.dataset.tab === tab;
      t.classList.toggle("active", on);
      t.setAttribute("aria-selected", on ? "true" : "false");
    });
    const title = $("#tab-title");
    if (title) title.textContent = title.dataset[tab] || title.dataset.all;
    document.querySelectorAll("[data-tabs]").forEach((el) => {
      el.hidden = !el.dataset.tabs.split(" ").includes(tab);
    });
    document.querySelectorAll("#repos [data-kind]").forEach((el) => {
      const kindOff = tab !== "all" && el.dataset.kind !== tab;
      // Section titles only help when both kinds are listed together.
      if (el.classList.contains("section-title")) { el.hidden = tab !== "all"; return; }
      el.hidden = kindOff || (el.classList.contains("repo") && filter !== "all" && el.dataset.group !== filter);
    });
  }

  function markActiveJob() {
    document.querySelectorAll(".job").forEach((b) => b.classList.toggle("active", b.dataset.job === shownJob));
  }

  // ---------- console ----------
  function classify(line) {
    const text = line.replace(/^\d\d:\d\d:\d\d /, "");
    if (text.startsWith("$ ")) return "l-cmd";
    if (text.startsWith("== succeeded") || text.startsWith("Built and restarted")) return "l-ok";
    if (text.startsWith("==")) return "l-head";
    if (/^(Failed|Not started|docker compose exited|skipped:|error|ERROR)/i.test(text) || text.startsWith("== failed")) return "l-err";
    return "";
  }

  function appendLine(line) {
    const atBottom = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 40;
    const span = document.createElement("span");
    const cls = classify(line);
    if (cls) span.className = cls;
    span.textContent = line + "\n";
    logEl.appendChild(span);
    if (atBottom) logEl.scrollTop = logEl.scrollHeight;
  }

  function setStatus(status) {
    statusEl.dataset.status = status;
    cancelBtn.hidden = status !== "running";
  }

  function showJob(id, title, status) {
    if (source) { source.close(); source = null; }
    shownJob = id;
    markActiveJob();
    logEl.textContent = "";
    titleEl.textContent = title || "Job";
    subEl.textContent = status === "running" ? "Running…" : (status || "");
    setStatus(status || "running");
    source = new EventSource("/api/jobs/" + encodeURIComponent(id) + "/stream");
    source.onmessage = (ev) => appendLine(JSON.parse(ev.data));
    source.addEventListener("done", (ev) => {
      const job = JSON.parse(ev.data || "{}");
      source.close();
      source = null;
      setStatus(job.status || "succeeded");
      subEl.textContent = (job.status || "done") + (job.summary ? " · " + job.summary : "");
      if (status === "running" || !status) {
        refreshAll();
        if (job.status === "failed") toast(job.title + " failed", true);
        else if (job.status === "succeeded") toast(job.title + " finished");
      }
    });
    source.onerror = () => {
      if (source && source.readyState === EventSource.CLOSED) {
        // Closed for good (signed out, say): the job may still be running.
        // Drop the stream so polling resumes; a refresh shows the real state
        // (or goes to the sign-in page).
        source.close();
        source = null;
        setStatus("interrupted");
        subEl.textContent = "Lost the live log; reopen the job to follow it";
        refreshAll();
      }
    };
  }

  // ---------- events ----------
  document.addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-endpoint], button[data-action], button[data-image]");
    if (btn && !btn.disabled) {
      if (btn.dataset.confirm && !window.confirm(btn.dataset.confirm)) return;
      let url = btn.dataset.endpoint || "/api/repo/" + btn.dataset.action;
      let body = btn.dataset.repo ? { repo: btn.dataset.repo } : {};
      if (btn.dataset.image) { url = "/api/image/pull"; body = { ref: btn.dataset.image }; }
      btn.disabled = true;
      try {
        const data = await post(url, body);
        if (data && data.job) {
          showJob(data.job.id, data.job.title, "running");
          refresh("jobs");
        }
      } catch (err) {
        toast(err.message, true);
      } finally {
        btn.disabled = false;
      }
      return;
    }
    const job = ev.target.closest("button[data-job]");
    if (job) { showJob(job.dataset.job, job.dataset.title, job.dataset.status); return; }
    const tabBtn = ev.target.closest(".tab[data-tab]");
    if (tabBtn) {
      tab = tabBtn.dataset.tab;
      history.replaceState(null, "", tab === "all" ? location.pathname : "#" + tab);
      applyFilter();
      return;
    }
    const chip = ev.target.closest(".chip[data-filter]");
    if (chip) {
      filter = chip.dataset.filter;
      document.querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === chip));
      applyFilter();
    }
  });

  cancelBtn.addEventListener("click", async () => {
    if (!shownJob || !window.confirm("Cancel this job? A build that is half-way through stops where it is.")) return;
    try { await post("/api/jobs/" + encodeURIComponent(shownJob) + "/cancel"); }
    catch (err) { toast(err.message, true); }
  });

  // ---------- start ----------
  const current = $("#console").dataset.current;
  if (current) {
    const btn = document.querySelector('.job[data-job="' + CSS.escape(current) + '"]');
    showJob(current, btn ? btn.dataset.title : "Running job", "running");
  }
  applyFilter();
  tickTimes();
  setInterval(tickTimes, 30000);
  // Pick up scheduled checks and jobs started from another tab.
  setInterval(() => { if (!source && document.visibilityState === "visible") refreshAll(); }, 60000);
})();
