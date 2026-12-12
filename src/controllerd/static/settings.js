(() => {
  "use strict";

  // The Settings page: saves the form as JSON (with the CSRF header) and
  // reloads, so the page shows what's saved and where each value comes from.
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const form = document.getElementById("settings-form");
  const errorEl = document.getElementById("settings-error");
  const keyInput = document.getElementById("ai_api_key");
  const provider = document.getElementById("ai_provider");
  const baseUrl = document.getElementById("ai_base_url");
  const modelInput = document.getElementById("ai_model");
  const FLASH = "controllerd-settings-saved";
  const saveButton = form.querySelector('button[type="submit"]');
  // Firefox may restore a button's disabled state across a reload (the
  // reload after a save): start enabled.
  saveButton.disabled = false;

  function toast(message) {
    const el = document.getElementById("toast");
    el.textContent = message;
    el.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { el.hidden = true; }, 4500);
  }

  function keyAction() {
    const picked = form.querySelector('input[name="ai_api_key_action"]:checked');
    return picked ? picked.value : "keep";
  }

  function syncKey() {
    const entering = keyAction() === "set";
    keyInput.hidden = !entering;
    if (entering) keyInput.focus();
    else keyInput.value = "";
  }

  form.querySelectorAll('input[name="ai_api_key_action"]').forEach((r) => r.addEventListener("change", syncKey));

  // The base URL's placeholder follows the provider (empty = its own API).
  const urls = JSON.parse(provider.dataset.urls || "{}");
  provider.addEventListener("change", () => { baseUrl.placeholder = urls[provider.value] || ""; });

  // "Fill in for a service": puts a preset's provider, base URL and model
  // in the fields (nothing is saved until Save). A key isn't sent to a
  // server it wasn't entered for, so going to another server (or having no
  // key yet) opens "Enter a new key", with a link to the service's key page.
  const presetSelect = document.getElementById("ai_preset");
  const presetFill = document.getElementById("preset-fill");
  const presetNote = document.getElementById("preset-note");
  if (presetSelect && presetFill) {
    let presets = [];
    try { presets = JSON.parse(presetSelect.dataset.presets || "[]"); } catch (_) { presets = []; }
    const syncFill = () => { presetFill.disabled = !presetSelect.value; };
    presetSelect.addEventListener("change", syncFill);
    syncFill();
    presetFill.addEventListener("click", () => {
      const p = presets.find((x) => x.id === presetSelect.value);
      if (!p) return;
      // A key typed before Fill in was typed for whatever the form said
      // then (another service, or a URL edited by hand): it's always
      // cleared, never carried to the preset's server. Type it after.
      keyInput.value = "";
      provider.value = p.provider;
      provider.dispatchEvent(new Event("change"));
      baseUrl.value = p.base_url;
      modelInput.value = p.model;
      const newKey = p.endpoint !== presetSelect.dataset.endpoint || !presetSelect.dataset.hasKey;
      const pick = (value) => form.querySelector(`input[name="ai_api_key_action"][value="${value}"]`);
      const setRadio = pick("set");
      const keepRadio = pick("keep");
      if (newKey && setRadio && !setRadio.checked) {
        setRadio.checked = true;
        syncKey();
      } else if (newKey && setRadio) {
        keyInput.focus();
      } else if (!newKey && setRadio && setRadio.checked && !keyInput.value && keepRadio) {
        // Back on the key's own server (after filling in another one): keep it.
        keepRadio.checked = true;
        syncKey();
      }
      if (presetNote) {
        presetNote.textContent = `Filled in for ${p.label}, model ${p.model}. `;
        if (newKey) {
          const a = document.createElement("a");
          a.href = p.keys;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.textContent = p.keys.replace(/^https:\/\//, "");
          presetNote.append("Enter its API key below (get one at ", a, "), then Save.");
        } else if (keyAction() === "keep") {
          presetNote.append("The current key stays. Save to use it.");
        } else {
          presetNote.append("Check the API key choice below, then Save.");
        }
      }
    });
  }

  // "Use .env value": puts the .env value in the field; saving drops the override.
  form.addEventListener("click", (ev) => {
    const btn = ev.target.closest("button.set-reset");
    if (!btn) return;
    const el = document.getElementById(btn.dataset.field);
    if (el.type === "checkbox") el.checked = btn.dataset.env === "1";
    else el.value = btn.dataset.env;
    el.dispatchEvent(new Event("change"));
    el.focus();
  });

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    errorEl.hidden = true;
    const body = {
      ai_provider: provider.value,
      ai_base_url: baseUrl.value,
      ai_model: modelInput.value,
      ai_auto: document.getElementById("ai_auto").checked,
      ai_summarize_repos: document.getElementById("ai_summarize_repos").checked,
      ai_max_per_check: document.getElementById("ai_max_per_check").value,
      ai_max_items: document.getElementById("ai_max_items").value,
      ai_max_input: document.getElementById("ai_max_input").value,
      ai_release_chars: document.getElementById("ai_release_chars").value,
      ai_api_key_action: keyAction(),
    };
    if (body.ai_api_key_action === "set") body.ai_api_key = keyInput.value;
    const button = saveButton;
    button.disabled = true;
    try {
      const res = await fetch("/api/settings", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify(body),
      });
      if (res.status === 401) { location.href = "/login"; return; }
      let data = {};
      try { data = await res.json(); } catch (_) { /* empty body */ }
      if (!res.ok) throw new Error(data.error || res.statusText);
      keyInput.value = "";
      const changed = data.changed || [];
      // Saved: the page reloads to show it, even if the message can't be
      // kept for after the reload (storage off or full).
      try {
        sessionStorage.setItem(FLASH, changed.length ? "Saved: " + changed.join(", ") : "Nothing changed");
      } catch (_) { /* the reloaded page shows the new settings anyway */ }
      button.disabled = false;
      location.reload();
      return;
    } catch (err) {
      errorEl.textContent = err.message;
      errorEl.hidden = false;
      button.disabled = false;
    }
  });

  // "Load models": asks the server the form points at now (provider, base
  // URL, key choice: nothing is saved) which models it offers, and lists
  // them in a picker under the Model field. The field stays free text.
  const modelsLoad = document.getElementById("models-load");
  const modelPick = document.getElementById("ai_model_pick");
  const modelsNote = document.getElementById("models-note");
  if (modelsLoad && modelPick && modelsNote) {
    modelPick.addEventListener("change", () => {
      if (!modelPick.value) return;
      modelInput.value = modelPick.value;
      modelInput.dispatchEvent(new Event("change"));
    });
    modelsLoad.addEventListener("click", async () => {
      const body = { ai_provider: provider.value, ai_base_url: baseUrl.value, ai_api_key_action: keyAction() };
      if (body.ai_api_key_action === "set") body.ai_api_key = keyInput.value;
      modelsLoad.disabled = true;
      modelsNote.textContent = "Loading the models…";
      try {
        const res = await fetch("/api/settings/models", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
          body: JSON.stringify(body),
        });
        if (res.status === 401) { location.href = "/login"; return; }
        let data = {};
        try { data = await res.json(); } catch (_) { /* empty body */ }
        const why = data.key_left_out ? " (asked with no key: the key is for another server; enter it again for this one)"
          : data.keyless ? " (asked with no key)" : "";
        if (!res.ok) throw new Error((data.error || res.statusText) + why);
        const models = Array.isArray(data.models) ? data.models : [];
        modelPick.replaceChildren();
        const first = document.createElement("option");
        first.value = "";
        first.textContent = models.length ? `Choose one of ${models.length} models…` : "No models listed";
        modelPick.append(first);
        for (const m of models) {
          const opt = document.createElement("option");
          opt.value = m.id;
          opt.textContent = m.name ? `${m.id} (${m.name})` : m.id;
          if (m.id === modelInput.value) opt.selected = true;
          modelPick.append(opt);
        }
        modelPick.hidden = !models.length;
        let note = `${models.length} model${models.length === 1 ? "" : "s"} at ${data.endpoint || "the server"}${data.more ? " (the list was cut short)" : ""}${why}.`;
        if (models.length && modelInput.value && !models.some((m) => m.id === modelInput.value)) {
          note += ` The model in the field (${modelInput.value}) isn't among them.`;
        }
        if (models.length) note += " Pick one to put it in the Model field, then Save.";
        modelsNote.textContent = note;
      } catch (err) {
        modelPick.hidden = true;
        modelsNote.textContent = "Couldn't load the models: " + err.message;
      } finally {
        modelsLoad.disabled = false;
      }
    });
  }

  // Asks before a destructive action, in the page's own modal (as on the
  // dashboard, app.js): browsers let a user turn off native dialogs, which
  // then return false and the button silently does nothing. Resolves true
  // only for the confirm button.
  let asking = false;
  function ask(opts) {
    const dlg = document.getElementById("confirm-dialog");
    if (!dlg || typeof dlg.showModal !== "function") return Promise.resolve(window.confirm(opts.message));
    if (asking || dlg.open) return Promise.resolve(false);
    asking = true;
    const yes = document.getElementById("confirm-yes");
    const no = document.getElementById("confirm-no");
    const label = (text) => { const s = document.createElement("span"); s.textContent = text; return s; };
    document.getElementById("confirm-title").textContent = opts.title || "Are you sure?";
    document.getElementById("confirm-message").textContent = opts.message || "";
    const yesIcon = opts.icon || yes.querySelector("svg");
    yes.replaceChildren(...[yesIcon && yesIcon.cloneNode(true), label(opts.yes || "Continue")].filter(Boolean));
    yes.className = "btn btn-danger";
    const noIcon = no.querySelector("svg");
    no.replaceChildren(...[noIcon, label(no.dataset.default || "Cancel")].filter(Boolean));
    const back = document.activeElement;
    return new Promise((resolve) => {
      let downOnBackdrop = false;
      dlg.returnValue = "";
      yes.onclick = () => dlg.close("yes");
      no.onclick = () => dlg.close("no");
      dlg.onpointerdown = (ev) => { downOnBackdrop = ev.target === dlg; };
      dlg.onclick = (ev) => { if (ev.target === dlg && downOnBackdrop) dlg.close("no"); };
      dlg.onclose = () => {
        asking = false;
        yes.onclick = no.onclick = dlg.onpointerdown = dlg.onclick = dlg.onclose = null;
        if (back && back.isConnected && typeof back.focus === "function") back.focus();
        resolve(dlg.returnValue === "yes");
      };
      dlg.showModal();
      no.focus();  // signing sessions out is the risky side: start on "Cancel"
    });
  }

  // Sessions: sign out one other session, or every one (this one included,
  // which then goes to the sign-in page).
  const sessionsBox = document.getElementById("sessions");
  const sessionsError = document.getElementById("sessions-error");
  async function endSessions(btn, url, body) {
    const text = (btn.querySelector(":scope > span") || btn).textContent.trim();
    if (!(await ask({ title: text + "?", message: btn.dataset.confirm, yes: text, icon: btn.querySelector("svg") }))) return;
    btn.disabled = true;
    sessionsError.hidden = true;
    try {
      const res = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify(body || {}),
      });
      if (res.status === 401) { location.href = "/login"; return; }
      let data = {};
      try { data = await res.json(); } catch (_) { /* empty body */ }
      if (!res.ok) throw new Error(data.error || res.statusText);
      if (data.redirect === "/login") { location.href = "/login"; return; }
      const row = btn.closest("tr");
      if (row) row.remove();
      toast("Signed out that session.");
    } catch (err) {
      sessionsError.textContent = err.message;
      sessionsError.hidden = false;
      btn.disabled = false;
    }
  }
  if (sessionsBox && sessionsError) {
    sessionsBox.querySelectorAll(".session-revoke").forEach((btn) => {
      btn.addEventListener("click", () => endSessions(btn, "/api/sessions/revoke", { key: btn.dataset.key }));
    });
    const revokeAll = document.getElementById("revoke-all");
    if (revokeAll) {
      revokeAll.addEventListener("click", () => endSessions(revokeAll, "/api/sessions/revoke-all"));
    }
  }

  // Two-factor sign-in: start or cancel a setup (the page reloads to show
  // the new key), confirm it, turn it off or make new recovery codes (each
  // with the password and a code). New recovery codes are shown once, here,
  // from the answer that made them; they never go in the page's HTML.
  const totpError = document.getElementById("totp-error");
  async function totpPost(url, body) {
    if (totpError) totpError.hidden = true;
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
  function totpFail(err) {
    if (!totpError) return;
    totpError.textContent = err.message;
    totpError.hidden = false;
  }
  function showCodes(codes, note) {
    const box = document.getElementById("totp-codes");
    const list = document.getElementById("totp-code-list");
    if (!box || !list) return;
    list.replaceChildren(...codes.map((c) => { const li = document.createElement("li"); li.textContent = c; return li; }));
    for (const id of ["totp-confirm", "totp-manage"]) {
      const el = document.getElementById(id);
      if (el) el.hidden = true;
    }
    box.hidden = false;
    if (note) toast(note);
  }
  function signedOutNote(n) {
    if (n === null || n === undefined) return "Your other sessions couldn't all be signed out: check the Sessions list.";
    return n ? `Signed out ${n} other session${n === 1 ? "" : "s"}.` : "";
  }
  const totpSetup = document.getElementById("totp-setup");
  if (totpSetup) {
    totpSetup.addEventListener("click", async () => {
      totpSetup.disabled = true;
      try {
        if (await totpPost("/api/totp/setup", { action: "start" })) location.reload();
      } catch (err) { totpFail(err); totpSetup.disabled = false; }
    });
  }
  const totpCancel = document.getElementById("totp-cancel");
  if (totpCancel) {
    totpCancel.addEventListener("click", async () => {
      totpCancel.disabled = true;
      try {
        if (await totpPost("/api/totp/setup", { action: "cancel" })) location.reload();
      } catch (err) { totpFail(err); totpCancel.disabled = false; }
    });
  }
  const totpConfirm = document.getElementById("totp-confirm");
  if (totpConfirm) {
    totpConfirm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const button = totpConfirm.querySelector('button[type="submit"]');
      const password = document.getElementById("totp-confirm-password");
      const code = document.getElementById("totp-confirm-code");
      button.disabled = true;
      try {
        const data = await totpPost("/api/totp/confirm", { password: password.value, code: code.value });
        if (!data) return;
        password.value = "";
        code.value = "";
        showCodes(data.recovery || [], "Two-factor sign-in is on. " + signedOutNote(data.signed_out));
      } catch (err) { totpFail(err); button.disabled = false; }
    });
  }
  const totpManage = document.getElementById("totp-manage");
  if (totpManage) {
    totpManage.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const button = ev.submitter || totpManage.querySelector('button[type="submit"]');
      const action = button.dataset.action;
      const password = document.getElementById("totp-manage-password");
      const code = document.getElementById("totp-manage-code");
      if (action === "disable" && !(await ask({
        title: "Turn off two-factor sign-in?",
        message: "Signing in will need only the password again, and your other sessions are signed out.",
        yes: "Turn off", icon: button.querySelector("svg"),
      }))) return;
      button.disabled = true;
      try {
        const url = action === "disable" ? "/api/totp/disable" : "/api/totp/recovery-codes";
        const data = await totpPost(url, { password: password.value, code: code.value });
        if (!data) return;
        password.value = "";
        code.value = "";
        if (action === "disable") {
          try { sessionStorage.setItem(FLASH, "Two-factor sign-in is off. " + signedOutNote(data.signed_out)); } catch (_) { /* no message */ }
          location.reload();
          return;
        }
        showCodes(data.recovery || [], "New recovery codes made; the old ones no longer work.");
      } catch (err) { totpFail(err); button.disabled = false; }
    });
  }
  const totpDone = document.getElementById("totp-done");
  if (totpDone) totpDone.addEventListener("click", () => location.reload());

  let flash = null;
  try {
    flash = sessionStorage.getItem(FLASH);
    if (flash) sessionStorage.removeItem(FLASH);
  } catch (_) { /* storage off: no message */ }
  if (flash) toast(flash);
})();
