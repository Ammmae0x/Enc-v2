# Retired V3 experiment

The active application is the Python V2 bot and dashboard. The experimental Rust V3 rollout, milestone workspaces and parity evidence had been dormant after the rollback; the active Docker build and release configuration already excluded those directories. The qualification report explicitly stated that V2 remained authoritative and that V3 was not qualified.

The complete archived prototype, reports, raw measurements and test fixtures are preserved at the immutable [pre-cleanup Git snapshot](https://github.com/Ammmae0x/Enc-v2/tree/c62880d29bc8aa813b82e7d3a17dce933d504dd0):

- [V3 source](https://github.com/Ammmae0x/Enc-v2/tree/c62880d29bc8aa813b82e7d3a17dce933d504dd0/v3)
- [Architecture proposal](https://github.com/Ammmae0x/Enc-v2/blob/c62880d29bc8aa813b82e7d3a17dce933d504dd0/ARCHITECTURE_V3.md)
- [Qualification decision and milestone reports](https://github.com/Ammmae0x/Enc-v2/blob/c62880d29bc8aa813b82e7d3a17dce933d504dd0/milestone7/REPORT.md)
- [Parity and remaining obligations](https://github.com/Ammmae0x/Enc-v2/tree/c62880d29bc8aa813b82e7d3a17dce933d504dd0/parity)

This cleanup removes the dormant prototype and two obsolete maintenance scripts from the active tree (185 tracked files, 6,512,910 bytes). The source-obfuscating `encode_banned.py` and Fedora 37 Dockerfile generator `scripts/update_docker.py` had no active references; neither is needed to build or run Enc-v2.

Current V2 source, tests, data durability code, active build/launch configuration, and all AV1 research documentation remain. Existing build/archive exclusions for retired prototype path names remain defensive against stale local worktrees. No repository history was rewritten, and no production data or deployment was changed.
