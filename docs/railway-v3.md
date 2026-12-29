# Enc-v3 Railway runtime

Run one replica. Railway selects `Dockerfile.v3`, identical to the root Dockerfile. The Fedora 42 image starts `/usr/local/bin/daemon` as an unprivileged user with no arguments. The image includes FFmpeg and ffprobe 8.1.3, native Whisper CLI and model files, fonts, filters, dashboard assets, and the isolated Python extractor. Use `--offline` or `ENC_OFFLINE=1` only for the loopback fixture harness. It requires the local test replica and reads its fixture key on stdin.

## Required Railway variables

- `BOT_TOKEN`, `API_ID` (or `APP_ID`), `API_HASH`, and `OWNER_ID` (or the first ID in `OWNER`). The owner is the Telegram delivery and login-code recipient. Start the private bot chat before requesting a code.
- One of `DATABASE_URL`, `MONGO_URL`, or `MONGODB_URI`, in that order. Use MongoDB SRV with TLS or a standard MongoDB URI with explicit `tls=true`. The driver verifies certificates. Grant read and write access to the selected database. Set `DBNAME` to the V2 database name, default `ENC`.
- `WEB_ORIGIN` or `WEB_DASHBOARD_URL` with an HTTPS origin, or Railway's `RAILWAY_PUBLIC_DOMAIN` hostname. HTTPS terminates at Railway. Configure one canonical origin for browser writes.

## Optional settings

- `PORT` defaults to `WEB_DASHBOARD_PORT` or 8080. Axum listens on all IPv4 interfaces after MongoDB hydration and Telegram login. Railway checks `/healthz`. `/health` also supports a lightweight HTTP check.
- V2 `WEB_DASHBOARD_TOKEN` accepts a nonempty trimmed token. Use at least 32 random bytes for new tokens. The fallback `WEB_SECRET` requires 32 bytes or more. Shorter fallback values leave key login disabled. Otherwise use Telegram OTP or signed Mini App login. Keep secret values in Railway's private variable store.
- `AUTH_CHATS` or `TEMP_USERS` grants limited queue and status reads to comma or space separated numeric IDs. `CMD_SUFFIX` defaults to empty. `QUEUE_MODE` or `QUEUE_SCHEDULER` accepts fifo, sjf or smart_hybrid. A saved scheduler selection takes precedence. The image defaults `TZ` to Africa/Cairo.
- `UPLOAD_TARGETS` defaults to telegram. Select telegram, turbo or both separated by a comma. Legacy `UPLOAD_MODE=both` also works. Turbo requires `TURBO_API_KEY` and accepts numeric `TURBO_FOLDER_ID` or a legacy name or number in `TURBO_FOLDER_NAME`.

## Data safety and rollback

Test on an isolated staging bot and a copy of a quiescent database. Never run two consumers against the same bot. First boot reads the five legacy collections using the token's numeric ID prefix. A restricted pickle interpreter converts the data in a private scratch directory. V3 publishes a separate generation manifest under a prefixed key. Subsequent boots hydrate that manifest. A failed read or conversion aborts startup. SQLite WAL, session keys and media files live on ephemeral disk. Expect a new Telegram login after container replacement.

On shutdown, the worker stops claiming jobs. An interrupted encode returns to the queue on the next boot and starts from the beginning. Inspect provider receipts before retrying an uncertain upload. Automatic replay could duplicate a delivered file. MongoDB retains up to 128 recent receipt summaries. The local per-target receipt journal is ephemeral.

For image rollback, set `dockerfilePath = "Dockerfile.v2"` in `railway.toml`. Keep V2's original variables available. V2 sees its last original documents. Reconcile V3-only work before resuming V2 to prevent duplicate sends or missed changes.

## Staging checks before cutover

Build the image, confirm both binary versions, and test the dashboard and a private Telegram round trip. Verify a signed-in restart, queue hydration after replacing the container, both delivery targets with isolated credentials, and graceful SIGTERM during an encode. Measure connected idle RSS against 35 MiB and run the 24-hour staging soak. Local replay cannot certify provider connectivity or the Railway memory budget.
