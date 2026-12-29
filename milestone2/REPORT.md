# Enc-v3 Milestone 2 · Durable queue, storage and scheduler

**Review requested.** Standalone Linux workspace `enc-state` 0.2.0, based on `a12394bc` on `feat/enc-v3-architecture`. The V2 oracle is a disposable archive of `6d5b82a5c5aec21a7dee86d798ee24e3dda56111`. No production migration or service integration. Milestone 3 has not started. The mandatory live Telegram gate before Milestone 6 remains open. See [ADR 001](../ARCHITECTURE_V3.md).

## What passed

* All four abrupt process deaths recovered the expected state on a fresh local disk. Across these runs there were **zero lost acknowledged writes and zero phantom uncommitted records**. An operation committed just before death can appear without a caller acknowledgement.
* The pinned oracle passed [290 checks](results/oracle.json) including 144 selection comparisons and exact restore of all 18 stores. This is evidence for the cases below. General equivalence on every possible V2 input remains unproven.
* The tests used MongoDB **8.0.40** on a real, disposable, journaled single-member replica set bound to loopback. No simulated CAS backend. Replica failover, wide-area latency and Railway resource limits were outside this experiment.

## Measurements

| Jobs | Policy | Pick p95 | Claim p50 | Claim p95 | RSS plateau | RSS peak | Hydrated WAL | WAL growth | Hydrate | Cold wall |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2500 | fifo | 0.86 | 6.18 | 11.37 | 16.11 | 16.11 | 3.12 | 0.00 | 161.41 | 183.04 |
| 2500 | sjf | 0.97 | 8.03 | 16.73 | 15.98 | 15.98 | 3.12 | 0.00 | 145.35 | 173.18 |
| 2500 | smart_hybrid | 1.66 | 5.14 | 10.49 | 16.10 | 16.10 | 3.12 | 0.00 | 176.14 | 243.71 |
| 25000 | fifo | 0.30 | 3.32 | 6.87 | 16.62 | 16.84 | 29.96 | 0.00 | 2332.69 | 2351.91 |
| 25000 | sjf | 0.24 | 4.97 | 9.40 | 16.72 | 16.72 | 29.96 | 0.00 | 1907.90 | 1930.57 |
| 25000 | smart_hybrid | 5.48 | 14.71 | 30.05 | 16.42 | 16.55 | 29.96 | 0.00 | 2408.73 | 2426.75 |

All times in milliseconds. Memory and physical WAL sizes in MiB. Pick is read-only selection. Claim includes selection, local FULL staging commit, majority journaled manifest CAS and local FULL publication. Release has its own commit and latency series. Each row uses a fresh process, empty SQLite directory, 100 claims paired with releases of the same job, then 100 picks. The input already has timestamps. The repeat loop holds queue size constant and reuses the current immutable data epoch. These are steady-state claims. Imports, completion, undo, quick-lane markers and the first hybrid stamp with missing ages can require full data replication.

Nearest-rank p95, last 25 post-release VmRSS median for plateau, maximum process VmHWM through those pairs for peak. WAL is file size after hydration with maximum additional physical growth during the loop. Reuse of checkpointed frames still generates writes. Hydrate includes fetching manifest and chunks, verification, rebuilding indexes and publishing the first local snapshot. Cold wall includes process creation, initial database setup and the driver round trip. Mongo and host caches were warm. No cache flush. Driver timers exclude stdin and stdout.

Initial imports took 178.02 ms for 2,500 jobs and 2,069.39 ms for 25,000. Import process HWM reached 19.23 and 21.54 MiB respectively. The largest read-only p95 was 5.48 ms. Durable claims reached 30.05 ms p95 and cold restoration exceeded two seconds in two of the three large runs. Cold restoration at scale is a material startup risk. The samples exclude the Mongo server, Python driver and kernel page cache.

The earlier [exploratory samples](results/initial.json) recorded 114.98 ms p95 on 25,000 hybrid jobs during concurrent compilation. The final build locates the highest eligible tier and scores it through a covering index, uses the front-aware cost index for SJF, and indexes missing ages. The final run had no concurrent build. The runs differ in load, so their difference cannot be attributed solely to SQL. These results measure a local queue harness. They do not establish dashboard latency, total daemon memory or the production boot target.

[Raw JSON](results/raw.json) records each size's import time, import sample, three hydration rows in policy order, per-policy claim rows and selection milliseconds. A resource sample is [RSS KiB, HWM KiB, WAL bytes]. Hydration rows prefix that tuple with [hydrate ms, cold wall ms]. Claim rows prefix it with [claim ms, release ms]. The exploratory file omits import samples and read-only series. Synthetic workload uses a fixed clock, one bot per size, cyclic costs, three priorities, composite identities, one batch and nonempty streams across all five collections. Host was Debian 13 x86-64, AMD EPYC 9V74, two-vCPU quota and 8 GiB memory.max. Rust 1.101.0 release, Python 3.13.5 and PyMongo 4.20.3.

## Persistence and recovery

The driver accepts one local NDJSON command at a time. SQLite has one writer and two query-only readers, WAL with FULL sync, an exclusive process lock, a V3 application ID and bounded statement/page caches. Readers pin the head and records in one transaction. Job keys and values retain the V2 tagged JSON text. Indexed projection fields are separate. A queue entry, its metadata and its batch are admitted together. The generation serves as the revision, so even a control change invalidates a stale review.

| Mongo collection | V2 logical stores |
|---|---|
| queue | queue, queue_meta, batches and the one bot manifest |
| users | users encoded as t_users on the wire |
| code | overrides |
| rss | rss |
| filter | adaptive_calibration, alerts_hub, api_keys, cus_rename, history, history_manual_tags, job_timelines, memory_blackbox, thumb, web_sessions, webhooks, workflows |

1. Stage under BEGIN IMMEDIATE. Check base generation and operation ID, validate the request, write a transactionally coupled outbox receipt and keep the published head unchanged.
2. For changed data, stream five deterministic sequences of newline-framed records in at most 1 MiB binary payloads. Each chunk is insert-only, with bot, epoch and sequence identity. A row can span chunks. The manifest includes collection digests, row counts and part counts. A pre-write sweep removes older unreferenced epochs while protecting the observed head. Failed attempts can leave unreachable chunks pending a later sweep.
3. Replace one manifest conditional on bot and base generation with majority write concern and journaling. A missing or ambiguous acknowledgement triggers majority read-back of the full expected manifest including operation ID and request digest. A differing head is a conflict. Control-only writes reuse the same data epoch.
4. Publish and clear the receipt in one FULL transaction before replying. A failed write leaves the last published snapshot readable. Reconcile a pending receipt before another mutation. A rejected write is never silently replayed. Retrying the exact request at its original base is idempotent while that operation is the head. A later revision requires explicit reconciliation.
5. Hydrate only the referenced epoch. Verify every part, all stream digests and counts, rebuild the projection and check the head again inside the local transaction. Failure rolls back and fences mutations. An empty database requires an explicit initial import. A missing remote head cannot reset a published database.

| Fault in generation 2 | Last acknowledged | Restored | Queue rows | Expected visibility |
|---|---:|---:|---:|---|
| Before SQLite staging commit | 1 | 1 | 3 | No change |
| After staging, before chunks | 1 | 1 | 3 | No change |
| After chunks, before CAS | 1 | 1 | 3 | Ignore unreachable chunks |
| After CAS, before local publication | 1 | 2 | 4 | Committed, caller saw no reply |

Each case uses SIGABRT without unwinding, checks the child's exit signal and lack of response, discards the original SQLite directory, hydrates in another process, and compares the entire canonical export byte for byte. Generation 2 retains the acknowledged rows. Other checks cover suppressed CAS reply, replay, stale writer, simulated outage after staging, refused loopback connection, missing committed chunk, write fencing, a multi-chunk record and the BSON size ceiling. These tests exercise process failure, not host power loss.

## Contracts and limits

* `oracle.sh` unpacks the pinned commit into temporary storage and clears inherited configuration. It runs real V2 scheduling, selection, bulk, sort, undo, quarantine, pause and drain code with fixture identities. Persistence, Telegram notifications, prefetch effects and external cleanup use test doubles in handler comparisons. A mismatch fails the process. `registry.py` regenerates the fixed local dedup maps from the same commit.
* A deterministic seed of 821 exercises 24 queues with FIFO, SJF, Smart Hybrid, quick wins and series grouping. The plain FIFO worker returns the first processable item. Optional scheduling ranks within the highest eligible priority. Cost uses history buckets, positive duration, decimal MB then infinity. Hybrid uses cost divided by 1 + age/1800. At 21,600 s the oldest promoted rows precede front jobs within their tier. Original order breaks ties. Missing ages are persisted on hybrid claims.
* Handler traces compare queue entries in order, metadata and batch contents across bulk actions, five sort modes, undo and priority admission. Additional checks cover ten filters, protected slot zero, upload ownership, stale moves, completion exclusion from undo, quarantine threshold/reset, pressure clearing and expiry. A single local undo image is capped at 128 MiB of key/value data and 600 s. Pressure is supplied by the caller. Hydration discards undo. The harness accepts resolved preset and target values and a precomputed day/night preference.
* `shadow.py` reads checkpointed SQLite V2 schema 1 in immutable query-only mode. It refuses live WAL/journal files. The pickle path interprets symbolic data opcodes with a fixed type list, rejects arbitrary globals, hooks, extensions, cycles and trailing bytes, then uses the pinned V2 normalizers. It never resolves a callable supplied by a pickle. Protocols 2, 4 and 5 were exercised. Both source paths were restored through V2 State.read, including bytes, legacy numbers, permissions, tombstones and ordered nested mappings. Reverse output is a fresh mode-0600 V2 SQLite file. The harness also restored post-edit queue, batch and metadata values from Mongo alone.
* Bounds include a 1 MiB command, 16 MiB encoded record, 16 MiB pickle input plus decoded-tree limits, 4,096 chunks per collection, a manifest below 128 KiB and 5,000 selected jobs. Oversized inputs are rejected. Queue snapshots are on disk. Record-changing mutations still copy the epoch, rebuild the projection and rewrite streams. This write amplification, old/orphan chunk retention until cleanup, and the manifest budget for quarantine and ownership need review before cutover.
* The native natural/series sort uses numeric filename tokens. V2 also uses anitopy for complex releases. Rust regex and URL parsing can differ from Python for unusual patterns, Unicode or malformed URLs. The tested examples matched. Full equivalence for these cases, arbitrary interleavings of undo with later metadata edits, every host alias and every legacy object shape has not been demonstrated. Unknown pickle classes fail closed. Active owners recovered after a crash require explicit reconciliation before release. No mid-encode resume.

## Reproduction

Run from `milestone2/` in a Git checkout containing the pinned V2 commit. Use a Linux host, Rust with rustfmt and Clippy, Python 3.13 with the repository's V2 test dependencies and Ruff, and a **disposable** MongoDB 8.0.40 installation. The driver is hardwired to loopback replica set m2, database enc_m2_shadow. Keep port 27862 free. The test intentionally deletes a chunk in a random fixture namespace. Do not point this at production. The following starts an isolated server and waits for election.

```bash
set -euo pipefail
cargo build --release --locked
cargo fmt --check
cargo clippy --all-targets --all-features -- -D warnings
cargo test --workspace --locked
(cd .. && ruff check .)
./pytest.sh

dbdir="$(mktemp -d)"
mongod --bind_ip 127.0.0.1 --port 27862 --replSet m2 --dbpath "$dbdir" \
  --oplogSize 64 --wiredTigerCacheSizeGB 0.25 --quiet --fork --logpath "$dbdir/mongod.log"
trap 'mongod --dbpath "$dbdir" --shutdown' EXIT
python - <<'PY'
import time
from pymongo import MongoClient
with MongoClient("mongodb://127.0.0.1:27862/?directConnection=true") as client:
    client.admin.command("replSetInitiate", {
        "_id":"m2","members":[{"_id":0,"host":"127.0.0.1:27862"}]})
    for _ in range(100):
        if client.admin.command("hello")["isWritablePrimary"]:
            break
        time.sleep(0.2)
    else:
        raise RuntimeError("primary election timed out")
PY
./oracle.sh
python verify.py --bench
python summarize.py
```

The oracle prints counts after all comparisons pass. Omit `--bench` to run only the Mongo, mutation and crash checks. The benchmark overwrites `results/raw.json`. Rebuild after regenerating the dedup maps with `./oracle.sh registry.py`. Keep Python assertions enabled.

### Shadow interchange

Use absolute paths and new output names. Only the pickle path depends on the pinned V2 modules. Supply a dedicated directory containing one `<store>.pickle` per store. Legacy `meta.pickle` and `t_users.pickle` are recognized. Exported JSONL and databases contain private state and must stay in the isolated sandbox.

```bash
python shadow.py sqlite /absolute/v2.db /absolute/fixture.jsonl
./oracle.sh shadow.py pickles /absolute/pickle-dir /absolute/legacy.jsonl
python shadow.py reverse /absolute/export.jsonl /absolute/restored-v2.db
```

`target/release/enc-state DIRECTORY BOT [PORT]` expects a private existing directory, a fresh alphanumeric or hyphenated fixture ID, and newline-delimited JSON. The driver admits complete snapshots explicitly. Use `driver.py` for SHA-256, generation and command handling. For example, with the disposable replica set running and a new converted fixture available, this creates an independent bot namespace, restores from Mongo only and exports the resulting V2 file.

```python
from pathlib import Path
from driver import Driver, load_action
from shadow import reverse

with Driver() as writer:
    writer.apply(**load_action(Path("/absolute/fixture.jsonl")))
with Driver(writer.bot) as fresh:
    fresh.ask("hydrate")
    reverse(fresh.export(), Path("/absolute/checked-v2.db"))
```

### Verification record

All requested Rust formatting, strict Clippy, locked workspace tests (6 integration tests) and repository Ruff checks passed. The first combined V2 pytest invocation produced 862 passes and one codec-label assertion with a custom filename override. Running the batch family and the queue, SQLite, persistence, quarantine and scheduler family in separate clean pinned archives passed 159 and 730 tests respectively. The selections overlap, so these are 863 distinct tests. The mixed-process order dependency remains a V2 test isolation risk. No V2 code or test was changed.

The live transport check `enc-transport-probe live` is still a mandatory blocker before Milestone 6. The ADR also requires bounded transport admission and SQLite-backed session and peer persistence. Legacy TurboViPlay remains in scope. All permanent exclusions remain in force. Stop for review before Milestone 3.
