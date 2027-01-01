# Contributing to Enc-v2

Thanks for helping improve Enc-v2. The active production codebase lives under `bot/` and targets Python 3.11+ (CI and the container image run Python 3.13) with FFmpeg 8.x.

> **Note:** The inactive V3 rollout prototype has been removed from the active tree. Its complete source and qualification evidence remain in the [retired prototype snapshot](docs/archive/V3-EXPERIMENT.md). Keep V2 pull requests focused on `bot/`, `bot/web/`, `tests/`, `scripts/`, and `docs/`.

## Local Development Setup

### Prerequisites

- **Python:** 3.11+ recommended (`3.13` matches CI and [`Dockerfile`](./Dockerfile))
- **Media tools:** `ffmpeg` (8.x in production; `Dockerfile` pins `8.1`), `ffprobe`, and `mediainfo`
- **Node.js:** 22+ (for dashboard JavaScript syntax and regression checks)

### Environment Setup

```bash
git clone https://github.com/Ammmae0x/Enc-v2.git
cd Enc-v2
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip install ruff pytest pytest-asyncio
mkdir -p temp
```

> Never commit `.env`, `*.session`, SQLite databases, logs, or temporary media files.

## Fast Local Checks

Run the same lightweight gates enforced by [`.github/workflows/ci.yml`](./.github/workflows/ci.yml) before opening a PR:

### 1. Python Lint (Ruff)

```bash
ruff check --select E9,F63,F7,F82,F401,F841,E713,E714 bot/
ruff check --select E9,F63,F7,F82 tests/
ruff check --isolated bot/web \
  bot/utils/encode_ram_governor.py bot/utils/encode_ram_state.py \
  bot/utils/encode_staging.py bot/utils/process_lifecycle.py \
  tests/test_ram_budget_and_governor.py tests/test_encode_staging.py \
  tests/test_encode_structure.py tests/test_encode_process_lifecycle.py \
  tests/test_dashboard.py tests/test_stage1_hd_media.py \
  tests/test_stage2_dashboard_realtime.py tests/test_stage3_enqueue_rss.py \
  tests/test_stage4_facade_decomposition.py \
  tests/test_video_intel_v2.py tests/test_chapters_and_anilist_cover.py \
  tests/test_ladder_and_probe.py
```

### 2. Dashboard JS Syntax

```bash
find bot/web -name '*.js' -print0 | xargs -0 -n1 node --check
```

### 3. Focused Tests

By default, [`pytest.ini`](./pytest.ini) skips `slow` and `integration` markers (`-m "not slow and not integration"`) and writes temporary artifacts to `temp/pytest-tmp`. Run the tests covering your area:

```bash
# Example: command catalog & README @BotFather sync
pytest -q tests/test_bot_commands.py

# Strict ResourceWarning suite (same check run on CI shard 1)
pytest -q -W error::ResourceWarning \
  tests/test_dashboard.py \
  tests/test_stage1_hd_media.py \
  tests/test_stage2_dashboard_realtime.py \
  tests/test_stage3_enqueue_rss.py \
  tests/test_stage4_facade_decomposition.py \
  tests/test_video_intel_v2.py \
  tests/test_chapters_and_anilist_cover.py \
  tests/test_ladder_and_probe.py
```

## CI Overview (9 Checks)

Every push and pull request targeting `main` runs 9 GitHub Actions checks defined in [`.github/workflows/ci.yml`](./.github/workflows/ci.yml):

1. **`lint`:** Ruff repository checks, isolated Ruff checks for `bot/web` and RAM/lifecycle modules, and `node --check` on every `bot/web/**/*.js` file.
2. **`Test shard 1/7` – `Test shard 7/7`:** Parallel test execution via `scripts/ci_parallel_shard.py --index <N> --count 7 --workers 4 -- -q`. Shard 1 additionally runs the dashboard, Stage 1–4, and Video Intel suites with `-W error::ResourceWarning`.
3. **`test`:** Aggregator gate that passes only when all 7 test shards succeed.

All 9 checks must be green before merge.

## Architectural Invariants

Changes that violate these invariants will fail tests or be rejected in review:

- **Zero `innerHTML` in `bot/web/`:** Never introduce `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, or `eval(`. Build DOM elements exclusively through `createElement`, `textContent`, and `createElementNS` helpers in `bot/web/js/ui.js`. Keep Content Security Policy headers strict in `bot/web/server.py`.
- **Pure-stdlib `media_registry.py` and `media_naming.py`:** `bot/utils/media_registry.py` and `bot/utils/media_naming.py` must have zero third-party, `yt_dlp`, or `bot` imports so isolated `python3 -I` workers (`bot/utils/ytdlp_worker.py`) can load them directly. AST and isolation tests enforce this contract.
- **1 GiB RAM cgroup discipline:** Enc-v2 runs on memory-constrained containers (including 1 GiB Railway instances). Respect cgroup v2 memory limits, PSI pressure, and tmpfs staging budgets in `bot/utils/encode_ram_governor.py` and `bot/utils/encode_staging.py`. Never reconfigure a running codec mid-encode, and keep blocking file I/O off the asyncio event loop via `bot/utils/file_io.py`.
- **Isolated subprocess lifecycle:** Untrusted extractors and optional visual NSFW classifiers must run under `python3 -I` and be supervised through `bot/utils/process_lifecycle.py` so cancellations and timeouts do not leak child processes.
- **Fail-closed security boundaries:** Route untrusted outbound HTTP through `bot/utils/public_http.py`, validate custom FFmpeg flags/muxers in `bot/utils/preset_utils.py`, enforce CSRF/origin checks on dashboard writes (`bot/web/security.py`), and scrub secrets in logs (`scrub_log_secrets` in `bot/utils/log_utils.py`).
- **Docs and command menu sync:** When changing Telegram commands, keep the `### @BotFather command menu` block in [`README.md`](./README.md) aligned with `bot/utils/bot_commands.py` (`tests/test_bot_commands.py` verifies parity). When changing dashboard API endpoints, update [`docs/openapi.yaml`](./docs/openapi.yaml).
- **Bounded 50k-queue paths:** Avoid unbounded full-queue scans or blocking event-loop serialization on hot dashboard, scheduler, or persistence paths.

See [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) for the full system design and diagrams.

## Pull Request Checklist

- Keep PRs small, focused, and easy to review; separate refactors from behavioral changes.
- Do not change unrelated formatting or comments, or reintroduce retired prototype directories in V2 pull requests.
- Add or update focused offline unit tests covering new behavior or bug fixes (no live network dependencies).
- Verify Ruff checks, `node --check` (if touching `bot/web/`), and relevant `pytest` targets pass locally.
- Update documentation (`README.md`, `docs/commands.md`, `docs/configuration.md`, `docs/operations.md`, `docs/openapi.yaml`) when user-facing behavior changes.
- Ensure all 9/9 CI checks pass on your pull request.

## License

By contributing to Enc-v2, you agree that your contributions will be licensed under the [GNU General Public License v3.0](./License).
