"use strict";
(() => {
  try {
    const saved = localStorage.getItem("enc_theme");
    if (saved === "light" || saved === "dark") {
      document.documentElement.dataset.theme = saved;
    }
  } catch (_) {}

  const form = document.getElementById("login-form");
  const input = document.getElementById("token-input");
  const toggle = document.getElementById("toggle-token");
  const errBox = document.getElementById("login-error");
  const submitBtn = document.getElementById("submit-btn");

  const showError = (msg) => {
    errBox.textContent = msg;
    errBox.hidden = !msg;
  };

  toggle?.addEventListener("click", () => {
    const showing = input.type === "text";
    input.type = showing ? "password" : "text";
    toggle.textContent = showing ? "Show" : "Hide";
    toggle.setAttribute("aria-pressed", String(!showing));
    toggle.setAttribute("aria-label", showing ? "Show token" : "Hide token");
    input.focus();
  });

  const otp = document.getElementById("otp");
  const remember = document.getElementById("remember");
  const send = document.getElementById("send");
  let timer, challenge;
  async function post(path, data, signal) {
    const res = await fetch(path, {signal, method:"POST", headers:{"Content-Type":"application/json", "X-Enc-Dashboard":"1"}, body:JSON.stringify(data)});
    if (!res.ok) throw new Error(res.status === 429 ? "Please wait before trying again." : "Sign-in failed. Request a fresh code or check your credentials.");
    return res.json();
  }
  send.onclick = async () => {
    challenge?.abort();
    const ctrl = challenge = new AbortController();
    clearTimeout(timer);
    showError("");
    send.disabled = true;
    let failed = false;
    try {
      const {challenge_id} = await post("/login/request_code", {}, ctrl.signal);
      if (ctrl.signal.aborted) return;
      send.textContent = "Check Telegram to approve or enter the code";
      otp.focus();
      async function poll() {
        try {
          const res = await fetch("/login/poll", {
            method:"POST", signal:ctrl.signal,
            headers:{"Content-Type":"application/json", "X-Enc-Dashboard":"1"},
            body:JSON.stringify({challenge_id, remember:remember.checked})
          });
          if (ctrl.signal.aborted) return;
          if (res.status === 202) timer = setTimeout(poll, 2500);
          else if (res.ok) location.replace("/");
          else showError("Request expired or rejected.");
        } catch (_) { if (!ctrl.signal.aborted) showError("Connection lost. Enter the code manually."); }
      }
      timer = setTimeout(poll, 2500);
    } catch (e) {
      failed = true;
      if (!ctrl.signal.aborted) {
        showError(e.message);
        send.disabled = false;
        send.textContent = "Send Code to Telegram";
      }
    } finally {
      if (!failed && !ctrl.signal.aborted) {
        setTimeout(() => {
          if (challenge !== ctrl) return;
          send.disabled = false;
          send.textContent = "Send Code to Telegram";
        }, 30000);
      }
    }
  };
  async function login(code) {
    challenge?.abort();
    clearTimeout(timer);
    submitBtn.disabled = true;
    try {
      await post("/login", {code, token:code ? "" : input?.value.trim(), remember:remember.checked});
      location.replace("/");
    } catch (e) { showError(e.message); }
    finally { submitBtn.disabled=false; }
  }
  form.onsubmit = ev => {ev.preventDefault(); login(otp.value.trim());};
  const magic = new URLSearchParams(location.search).get("code");
  if (magic) {
    history.replaceState(null, "", "/login");
    login(magic);
  }

  function readTelegramInitData() {
    const win = typeof window !== "undefined" ? window : null;
    const sdkData = win && win.Telegram && win.Telegram.WebApp && win.Telegram.WebApp.initData;
    if (typeof sdkData === "string" && sdkData.trim()) return sdkData.trim();
    try {
      const hash = (location.hash || "").replace(/^#/, "");
      if (hash) {
        const fromHash = new URLSearchParams(hash).get("tgWebAppData");
        if (fromHash && fromHash.trim()) return fromHash.trim();
      }
      const fromQuery = new URLSearchParams(location.search || "").get("tgWebAppData");
      if (fromQuery && fromQuery.trim()) return fromQuery.trim();
    } catch (_) {}
    return "";
  }

  const tgInitData = !magic ? readTelegramInitData() : "";
  if (tgInitData) {
    if (location.hash || location.search) {
      try { history.replaceState(null, "", "/login"); } catch (_) {}
    }
    try { (typeof window !== "undefined" ? window : null)?.Telegram?.WebApp?.ready?.(); } catch (_) {}
    submitBtn.disabled = true;
    post("/api/auth/telegram", {init_data: tgInitData, remember: true})
      .then(() => location.replace("/"))
      .catch((e) => {
        showError(e && e.message ? e.message : "Telegram Mini App sign-in failed.");
        submitBtn.disabled = false;
      });
  }
})();
