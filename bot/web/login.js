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
  let timer;
  async function post(path, data) {
    const res = await fetch(path, {method:"POST", headers:{"Content-Type":"application/json", "X-Enc-Dashboard":"1"}, body:JSON.stringify(data)});
    if (!res.ok) throw new Error(res.status === 429 ? "Please wait before trying again." : "Sign-in failed. Request a fresh code or check your credentials.");
    return res.json();
  }
  send.onclick = async () => {
    clearTimeout(timer);
    send.disabled = true;
    try {
      const {challenge_id} = await post("/login/request_code", {});
      send.textContent = "Check Telegram to approve or enter the code";
      otp.focus();
      async function poll() {
        try {
          const res = await fetch("/login/poll?" + new URLSearchParams({challenge_id, remember:remember.checked}));
          if (res.status === 202) timer = setTimeout(poll, 2500);
          else if (res.ok) location.replace("/");
          else showError("Request expired or rejected.");
        } catch (_) { showError("Connection lost. Enter the code manually."); }
      }
      timer = setTimeout(poll, 2500);
    } catch (e) { showError(e.message); }
    finally { setTimeout(() => { send.disabled=false; send.textContent="Send Code to Telegram"; },30000); }
  };
  async function login(code) {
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
})();
