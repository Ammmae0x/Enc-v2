import { initStorePrefs, extractTelegramInitData, syncTelegramTheme } from "./js/store.js";
import { initUI } from "./js/ui.js";
import { exchangeTelegramInitData } from "./js/api.js";
import { initNav, initQuickNav, initRouter, syncNav, connectSSE, refresh } from "./js/router.js";

initStorePrefs();
syncTelegramTheme();
initUI();
initNav();
initQuickNav();
initRouter();

if ("serviceWorker" in navigator) {
 navigator.serviceWorker.register("/sw.js").catch(() => {});
}

async function boot() {
 const tgData = extractTelegramInitData();
 if (tgData) {
  try { await exchangeTelegramInitData(tgData); } catch (_) {}
 }
 syncNav();
 connectSSE();
 refresh();
}

boot();
