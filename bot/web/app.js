import { initStorePrefs, extractTelegramInitData, syncTelegramTheme } from "./js/store.js";
import { initUI, setTheme } from "./js/ui.js";
import { exchangeTelegramInitData } from "./js/api.js";
import { initNav, initQuickNav, initRouter, syncNav, connectSSE, refresh } from "./js/router.js";

initStorePrefs();
initUI();
syncTelegramTheme(scheme => setTheme(scheme, "telegram"));
initNav();
initQuickNav();
initRouter();

if ("serviceWorker" in navigator) {
 navigator.serviceWorker.register("/sw.js").catch(() => {});
}

async function boot() {
 const tgData = extractTelegramInitData();
 const fragment = new URLSearchParams(location.hash.slice(1));
 if (fragment.has("tgWebAppData")) {
  for (const key of [...fragment.keys()]) if (key.startsWith("tgWebApp")) fragment.delete(key);
  const rest = fragment.toString();
  history.replaceState(null, "", location.pathname + location.search + (rest ? "#" + rest : ""));
 }
 if (tgData) {
  try { await exchangeTelegramInitData(tgData); } catch (_) {}
 }
 syncNav();
 connectSSE();
 refresh();
}

boot();
