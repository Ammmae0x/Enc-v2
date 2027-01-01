# Source access: owner diagnostic (not website login)

![Source access security boundary](assets/source-access-boundary.svg)

Open **Dashboard → Settings → Source Access** as the owner. The panel reports whether the existing deployment's `YTDLP_COOKIES_FILE` is unconfigured, inaccessible, or readable, without returning the file location or contents. Readable does **not** mean that cookies are valid or that a website can be accessed. The panel makes no network request to any source, does not alter playback, does not enqueue or retry anything, and does not introduce any credential input.

The existing support boundary is unchanged: the URL intake supports public, non-paywalled media. A website login is separate from the dashboard's Telegram/session login. For authorized local media, use the source's own supported download/export features and upload the resulting file. Do not paste credentials into URL fields or share a cookie export in an issue or support chat.

## Why there is no website-login button yet

* The current legacy cookie file is selected globally by `bot/utils/ytdlp_utils.py` and shared with non-mirror extraction/download jobs. `YTDLP_EXTRA_HEADERS` is also a global deployment setting.
* The isolated `yt_dlp` worker resolves and validates destinations and redirects; its cookie handling is delegated to the library. Although it does not rewrite the cookie file, that is **not** proof of strict per-owner, per-job, exact-origin cookie confinement. A broad browser cookie export must never be accepted blindly.
* Direct HTTP intake uses `DummyCookieJar` and strips sensitive headers across origins. Public mirror downloads must remain unauthenticated.
* No new session store, backup data, cookie upload, or remote credential forwarding is implemented.

Before any future legitimate source-session feature, first settle whether the supported-source policy permits that site and method. A future design would require owner-only authorization, explicit HTTPS origin and bounded expiry, strict denial for protected/private/paywalled sources and anti-bot challenges, cookie isolation at **every** outbound request (including redirects, media fragments and retries), revocation and bounded in-memory storage, no secrets in the UI response or logs, no automatic retry, and offline security tests. Do not widen host scope or weaken SSRF, TLS or worker isolation to accommodate a site. No browser passwords should be collected.

The diagram is explanatory, not a screenshot or a report of authenticated source testing.
