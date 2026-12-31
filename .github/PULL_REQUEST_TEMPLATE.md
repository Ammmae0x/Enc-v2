## Summary

<!-- Explain what this PR changes and why. Keep PRs focused on a single concern. -->

## Type of change

- [ ] Bug fix
- [ ] Feature / enhancement
- [ ] Performance / RAM / durability hardening
- [ ] Security hardening
- [ ] Documentation / CI / repository hygiene

## Verification

<!-- List the exact commands you ran and their results. -->

- [ ] `ruff check --select E9,F63,F7,F82,F401,F841,E713,E714 bot/` and `ruff check --select E9,F63,F7,F82 tests/`
- [ ] Isolated Ruff check for `bot/web` and RAM/lifecycle modules (if touched)
- [ ] `find bot/web -name '*.js' -print0 | xargs -0 -n1 node --check` (if touching `bot/web/`)
- [ ] Focused offline `pytest` suite covering the change

## Invariants checklist

- [ ] Zero `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, or `eval(` introduced in `bot/web/`
- [ ] `bot/utils/media_registry.py` and `bot/utils/media_naming.py` remain pure stdlib (no third-party or `bot` imports)
- [ ] Respects 1 GiB RAM cgroup bounds and keeps blocking file I/O off the asyncio event loop
- [ ] Fail-closed security boundaries preserved (SSRF validation, FFmpeg template allowlisting, CSRF/origin checks, log redaction)
- [ ] Documentation updated (`README.md` `@BotFather` menu, `docs/commands.md`, `docs/configuration.md`, `docs/openapi.yaml`) if user-facing behavior changed
- [ ] No changes mixed into dormant `v3/`, `milestone*/`, or `parity/` directories unless explicitly requested
