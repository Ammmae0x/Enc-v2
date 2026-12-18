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

  toggle.addEventListener("click", () => {
    const showing = input.type === "text";
    input.type = showing ? "password" : "text";
    toggle.textContent = showing ? "Show" : "Hide";
    toggle.setAttribute("aria-pressed", String(!showing));
    toggle.setAttribute("aria-label", showing ? "Show token" : "Hide token");
    input.focus();
  });

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const token = input.value.trim();
    if (!token) {
      showError("Please enter the owner token.");
      input.focus();
      return;
    }
    showError("");
    submitBtn.disabled = true;
    submitBtn.textContent = "Signing in…";
    try {
      const res = await fetch("/login", {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          Accept: "application/json",
        },
        body: new URLSearchParams({ token }),
      });
      if (res.ok) {
        location.replace("/");
        return;
      }
      if (res.status === 401) {
        showError("Invalid owner token. Double-check WEB_DASHBOARD_TOKEN and try again.");
      } else if (res.status === 429) {
        showError("Too many failed attempts. Wait 60 seconds and try again.");
      } else if (res.status === 403) {
        showError("Request blocked by origin policy. Reload this page and retry.");
      } else {
        showError("Sign-in failed (" + res.status + "). Please try again.");
      }
      input.select();
    } catch (_) {
      showError("Network error while contacting dashboard server.");
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = "Sign in";
    }
  });
})();
