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

  // Asks before an action runs, in an in-page modal: browsers let a user turn
  // off a page's window.confirm() dialogs, which then return false and the
  // button silently does nothing. Resolves true only for the confirm button;
  // Escape, the backdrop and the dismiss button all resolve false.
  //   opts: {title, message, yes: {label, icon, danger}, no}
  let asking = false;  // from showModal() until the dialog's close event has run

  function ask(opts) {
    const dlg = document.getElementById("confirm-dialog");
    if (!dlg || typeof dlg.showModal !== "function") return Promise.resolve(window.confirm(opts.message));
    // close() clears dlg.open at once but fires its close event later: a click
    // in between must not take over the dialog (and its handlers) from the
    // question still being answered.
    if (asking || dlg.open) return Promise.resolve(false);
    asking = true;
    const yes = document.getElementById("confirm-yes");
    const no = document.getElementById("confirm-no");
    const label = (text) => { const s = document.createElement("span"); s.textContent = text; return s; };
    document.getElementById("confirm-title").textContent = opts.title || "Are you sure?";
    document.getElementById("confirm-message").textContent = opts.message || "";
    const yesIcon = (opts.yes && opts.yes.icon) || yes.querySelector("svg");
    yes.replaceChildren(...[yesIcon && yesIcon.cloneNode(true), label((opts.yes && opts.yes.label) || "Continue")].filter(Boolean));
    yes.className = "btn " + (opts.yes && opts.yes.danger ? "btn-danger" : "btn-primary");
    const noIcon = no.querySelector("svg");
    no.replaceChildren(...[noIcon, label(opts.no || no.dataset.default || "Cancel")].filter(Boolean));
    const back = document.activeElement;  // where the keyboard user was
    return new Promise((resolve) => {
      let downOnBackdrop = false;
      dlg.returnValue = "";
      yes.onclick = () => dlg.close("yes");
      no.onclick = () => dlg.close("no");
      // A click on the dimmed backdrop lands on the <dialog> itself (it has no
      // padding); a drag that starts inside the box and ends outside doesn't count.
      dlg.onpointerdown = (ev) => { downOnBackdrop = ev.target === dlg; };
      dlg.onclick = (ev) => { if (ev.target === dlg && downOnBackdrop) dlg.close("no"); };
      dlg.onclose = () => {
        asking = false;
        yes.onclick = no.onclick = dlg.onpointerdown = dlg.onclick = dlg.onclose = null;
        // Browsers mostly do this themselves; not all do, and not after a refresh
        // replaced the element (then there's nothing to go back to).
        if (back && back.isConnected && typeof back.focus === "function") back.focus();
        resolve(dlg.returnValue === "yes");
      };
      dlg.showModal();
      // Stopping something is the risky side, so that dialog starts on "keep it".
      ((opts.yes && opts.yes.danger) ? no : yes).focus();
    });
  }

  // The confirm dialog for an action button: its own verb label and icon on
  // the confirm button, its data-confirm text as the question.
  function askFor(btn) {
    const name = btn.querySelector(".btn-text > span") || btn.querySelector(":scope > span");
    const text = (name ? name.textContent : btn.textContent).trim();
    return ask({ title: text + "?", message: btn.dataset.confirm, yes: { label: text, icon: btn.querySelector("svg") } });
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
    paginate(el);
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

  // ---------- paged lists ----------
  // Long lists (incoming commits) show one page at a time. A page the reader
  // picked is remembered by its first commit, and only a page turn moves that
  // anchor: each refresh shows whichever page holds it.
  const pageAt = new Map();  // list key -> sha of the first commit on the picked page

  function pageNumbers(page, count) {
    // First, last, and two either side of the current page; null is a gap.
    const keep = [];
    for (let p = 0; p < count; p++) {
      if (p === 0 || p === count - 1 || Math.abs(p - page) <= 2) keep.push(p);
    }
    const out = [];
    keep.forEach((p, i) => {
      const prev = i ? keep[i - 1] : p;
      if (p - prev === 2) out.push(prev + 1);  // a one-page gap shows the page itself
      else if (p - prev > 2) out.push(null);
      out.push(p);
    });
    return out;
  }

  function perPage(ol) { return Math.max(1, Math.floor(Number(ol.dataset.perPage)) || 15); }

  // Shows one page of the list (clamped) with its pager; returns the page shown.
  function showPage(ol, wanted) {
    const items = Array.from(ol.children);
    const per = perPage(ol);
    const count = Math.ceil(items.length / per);
    let nav = ol.nextElementSibling;
    if (!nav || !nav.classList.contains("pager")) {
      nav = document.createElement("nav");
      nav.className = "pager";
      ol.parentNode.insertBefore(nav, ol.nextSibling);
    }
    nav.textContent = "";
    if (count <= 1) {
      // The pick is kept, so the list growing again goes back to it.
      items.forEach((li) => { li.hidden = false; });
      nav.hidden = true;
      return 0;
    }
    const page = Math.min(Math.max(0, Math.floor(Number(wanted)) || 0), count - 1);
    items.forEach((li, i) => { li.hidden = Math.floor(i / per) !== page; });
    nav.hidden = false;
    nav.setAttribute("aria-label", "Pages");
    const add = (text, target, role, label, disabled) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = text;
      b.dataset.goto = String(target);
      b.dataset.role = role;
      b.setAttribute("aria-label", label);
      if (role === "page" && target === page) b.setAttribute("aria-current", "page");
      b.disabled = !!disabled;
      nav.appendChild(b);
    };
    add("‹ Newer", page - 1, "prev", "Newer commits", page === 0);
    pageNumbers(page, count).forEach((p) => {
      if (p === null) {
        const gap = document.createElement("span");
        gap.className = "gap";
        gap.textContent = "…";
        nav.appendChild(gap);
      } else {
        add(String(p + 1), p, "page", "Page " + (p + 1) + " of " + count, false);
      }
    });
    add("Older ›", page + 1, "next", "Older commits", page === count - 1);
    const range = document.createElement("span");
    range.className = "range";
    range.textContent = (page * per + 1) + "–" + Math.min(items.length, (page + 1) * per) + " of " + items.length;
    nav.appendChild(range);
    return page;
  }

  function paginate(root) {
    root.querySelectorAll("ol[data-paged]").forEach((ol) => {
      // A list without the picked commit (pulled, or a new batch) opens on its
      // newest page. The pick is kept, not dropped: refreshes can arrive out
      // of order, and the next one that lists the commit goes back to it.
      const at = pageAt.has(ol.dataset.paged)
        ? Array.from(ol.children).findIndex((li) => li.dataset.sha === pageAt.get(ol.dataset.paged))
        : -1;
      showPage(ol, at < 0 ? 0 : Math.floor(at / perPage(ol)));
    });
  }

  function turnPage(btn) {
    const nav = btn.parentNode;
    const ol = nav.previousElementSibling;
    if (!ol || !ol.dataset.paged) return;
    const role = btn.dataset.role;
    const before = nav.getBoundingClientRect().top;
    const page = showPage(ol, Number(btn.dataset.goto));
    if (page > 0) pageAt.set(ol.dataset.paged, ol.children[page * perPage(ol)].dataset.sha || "");
    else pageAt.delete(ol.dataset.paged);
    // A shorter last page would pull the pager out from under the pointer.
    const moved = nav.getBoundingClientRect().top - before;
    if (moved) window.scrollBy(0, moved);
    const again = role === "page" ? null : nav.querySelector('button[data-role="' + role + '"]:not(:disabled)');
    const focus = again || nav.querySelector('button[aria-current="page"]');
    if (focus) focus.focus();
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
      // Read the action before asking: a refresh may replace the button meanwhile.
      let url = btn.dataset.endpoint || "/api/repo/" + btn.dataset.action;
      let body = btn.dataset.repo ? { repo: btn.dataset.repo } : {};
      if (btn.dataset.target) body = { target: btn.dataset.target };
      if (btn.dataset.image) { url = "/api/image/pull"; body = { ref: btn.dataset.image }; }
      // Not disabled while asking (ask() already allows one dialog at a time):
      // a disabled button can't take the focus back when the dialog closes.
      if (btn.dataset.confirm && !(await askFor(btn))) return;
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
    const pg = ev.target.closest(".pager button[data-goto]");
    if (pg) { if (!pg.disabled) turnPage(pg); return; }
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
    const job = shownJob;
    if (!job) return;
    const ok = await ask({
      title: "Cancel this job?",
      message: "A build that is half-way through stops where it is.",
      yes: { label: "Cancel job", icon: cancelBtn.querySelector("svg"), danger: true },
      no: "Keep running",
    });
    // Cancel the job the question was about. If it finished meanwhile the
    // server says so ("not running"); the page's view of it may be stale.
    if (!ok) return;
    try { await post("/api/jobs/" + encodeURIComponent(job) + "/cancel"); }
    catch (err) { toast(err.message, true); }
  });

  // ---------- start ----------
  const current = $("#console").dataset.current;
  if (current) {
    const btn = document.querySelector('.job[data-job="' + CSS.escape(current) + '"]');
    showJob(current, btn ? btn.dataset.title : "Running job", "running");
  }
  applyFilter();
  paginate(document);
  tickTimes();
  setInterval(tickTimes, 30000);
  // Pick up scheduled checks and jobs started from another tab.
  setInterval(() => { if (!source && document.visibilityState === "visible") refreshAll(); }, 60000);
})();
