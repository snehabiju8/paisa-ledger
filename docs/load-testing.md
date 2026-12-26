# Load testing

Status: **Complete**. Warm-up and all three measured stages passed.

## Scope

- Database: `paisa_load` only
- Not used: `paisa`, `paisa_test`
- Payment route: `POST /transfers`
- API container: `paisa-ledger-load-api-1`
- API port: `18000`
- Locust image: `locustio/locust:2.42.1`
- LLM provider: `mock`
- Worker: not started
- Outbox publishing: not measured
- Warm-up: 10 users for 30 seconds
- Measured stages: 10 users for 2 minutes, 20 users for 2 minutes, 50 users for 2 minutes

## Machine

- Windows 11 Home Single Language, version 10.0.26300, 64-bit
- Host RAM: 16,541,925,376 bytes (approximately 16 GB)
- Host CPU: AMD Ryzen 5 5600H
- Host logical processors: 12
- Host cores: 6
- Docker Desktop client: 29.5.3
- Docker engine: `DockerDesktop`, `x86_64`, 12 CPUs, 8,009,699,328 bytes RAM

## Setup commands

```powershell
Set-Location C:\dev\paisa-ledger
docker compose up -d --wait postgres
docker compose --profile load run --rm load-db
docker compose --profile load run --rm load-migrate
docker compose --profile load up -d --build --wait load-api
docker compose --profile load run --rm load-seed
```

Setup completed:

- `paisa_load` was created.
- All migrations `001` through `010` applied.
- The load API was healthy on port `18000`.
- 200 users and 200 wallets were created.
- Every wallet was funded with 1,000,000 paise.
- The risk rules remained enabled.
- Thresholds were raised above all test payments:
  - `LARGE_AMOUNT.threshold_paise`: 1,000,000,000,000
  - `VELOCITY.max_count`: 100,000; `VELOCITY.window_minutes`: 10,080
  - `NEW_PAYEE_HIGH_VALUE.threshold_paise`: 1,000,000,000,000
  - `KYC_DAILY_LIMIT.limit_paise`: 1,000,000,000,000

## Warm-up command

```powershell
docker compose --profile load run --rm -e LOCUST_RUN_LABEL=warmup load-locust -f /load/locustfile.py --host http://load-api:8000 --headless --users 10 --spawn-rate 5 --run-time 30s --csv /load/results/warmup --only-summary
```

The Locust image entrypoint is `locust`, so the argument list starts with `-f`.
The earlier command incorrectly added a second `locust` argument and is not reused.

```text
Starting Locust 2.42.1
ERROR/locust.main: Unknown User(s): locust
```

Earlier captured raw output: [warmup.log](./load-results/warmup.log).

## Measured commands

```powershell
docker compose --profile load run --rm -e LOCUST_RUN_LABEL=users10 load-locust -f /load/locustfile.py --host http://load-api:8000 --headless --users 10 --spawn-rate 5 --run-time 2m --csv /load/results/users10 --only-summary
docker compose --profile load run --rm -e LOCUST_RUN_LABEL=users20 load-locust -f /load/locustfile.py --host http://load-api:8000 --headless --users 20 --spawn-rate 10 --run-time 2m --csv /load/results/users20 --only-summary
docker compose --profile load run --rm -e LOCUST_RUN_LABEL=users50 load-locust -f /load/locustfile.py --host http://load-api:8000 --headless --users 50 --spawn-rate 25 --run-time 2m --csv /load/results/users50 --only-summary
```

## Results

| Stage | Users | Duration | Requests | RPS | p95 ms | Error rate |
|---|---:|---:|---:|---:|---:|---:|
| Warm-up | 10 | 30 s | 1,690 | 57.88 | 120 | 0.00% |
| Measured | 10 | 2 min | 7,877 | 66.28 | 95 | 0.00% |
| Measured | 20 | 2 min | 9,759 | 82.14 | 220 | 0.00% |
| Measured | 50 | 2 min | 9,189 | 77.38 | 710 | 0.00% |

The result counts and p95 values above use the raw Locust aggregate CSV rows.

## Transfer and idempotency outcomes

| Stage | Posted | Held | Failed | WALLET_BUSY | Idempotency replay | In-progress |
|---|---:|---:|---:|---:|---:|---:|
| Warm-up | 1,703 | 0 | 0 | 0 | 49 | 0 |
| 10 users | 7,904 | 0 | 0 | 0 | 578 | 0 |
| 20 users | 9,809 | 0 | 0 | 0 | 594 | 0 |
| 50 users | 9,242 | 0 | 0 | 0 | 313 | 0 |

Final database totals after the original four captured runs and before the
20-key replay rerun:

- Posted P2P transfers: `27164`
- Held P2P transfers: `0`
- Locust-marked failed HTTP requests: `0`
- `WALLET_BUSY` responses: `0`
- Idempotency replay responses counted by Locust: `1485` across measured stages
- Idempotency keys applied twice: `0`
- One idempotency key mapped to multiple transfers: `0`

### Request, transfer, and replay reconciliation

The Locust aggregate CSVs show `28515` HTTP requests in total:
`1690` warm-up requests plus `7877 + 9759 + 9189 = 26825` measured requests.
This is a count of Locust HTTP attempts, not a count of database transfers.

The final database contains `27164` posted P2P transfer rows. The difference between
the Locust and database counts is therefore `28515 - 27164 = 1351` requests. It is
not a Locust failure count: the aggregate Locust CSV reports `0` failures for the
warm-up and each measured stage, and `0` failures is also recorded for the complete
Locust run. The existing artifacts do not contain enough row-by-row information to
allocate this `1351`-request difference between replay attempts and other HTTP
attempt classifications. In particular, Locust's `posted` counter is a
`201`/`status: posted` response counter and is not a count of newly inserted P2P
rows.

Locust counted `1485` replay-labelled HTTP responses in the three measured stages:
`578 + 594 + 313`. It also counted `49` replay-labelled responses in the warm-up,
for `1534` replay-labelled responses across all captured runs. These counters only
prove that each Locust client task entered its replay-labelled branch after that
client had already seen the key. They do not prove a response matched a first
response or that a replayed key identified the same transfer.

### Arithmetic-gap investigation

The expression `28515 - 1485 = 27030` is not an observed database
reconciliation. It is arithmetic over two different notions:

- `28515` is the aggregate Locust HTTP request count across warm-up and the
  three measured stages.
- `1485` is only the measured-stage `_seen` replay counter. It excludes the
  warm-up's `49` `_seen` replay responses.

The Locust script labels a request by replay branch before the HTTP call:
`name="POST /transfers [idempotency replay]" if replay else "POST /transfers"`.
For replay-labelled requests, the stats CSV request counts are `163` warm-up,
`773` at 10 users, `962` at 20 users, and `881` at 50 users, totaling `2779`.
The separate `idempotency_replay` counter is incremented only on a `201`
response if `_seen` shows that the key was already used by that Locust process.
Therefore, replay-labelled branch requests include first uses of a replay key,
while `1485` counts only subsequent `_seen` 201 responses in the measured stages.
The script can increment `posted` and `idempotency_replay` on the same replay
response.

The Locust artifacts do not show whether an HTTP call remained in flight when a
stage stopped. The CSVs contain completed response statistics and request counts,
but the script has no separate in-flight-start or abandoned-request counter.
The stats history final request counts match the aggregate CSV request counts,
but that is not evidence of a request-start/response-completion gap. Thus, the
existing files do not prove that in-flight requests caused the `134`-request
difference (`27164 - 27030`) or ruled out that cause.

The database count is also not explicitly tagged by run or stage. The SQL check
reports `27164` P2P rows for the database state taken after the four captured
runs. The load seed script creates users and wallets and funds wallets with
top-ups; it does not create P2P rows. The rerun subsequently added exactly `20`
P2P rows, with transfer IDs `27379` through `27398`, to verify the exact baseline
of `27164`. The artifacts do not contain a run identifier or timestamp boundary
that independently proves all `27164` original rows came exclusively from these
four Locust runs.

Cause not proven: the `134` residual is not sufficient evidence to conclude
that it came from in-flight requests, unlabelled replay behavior, database rows
outside the four runs, or a combination. To prove the reconciliation for a future
run, record request start and completion events plus run start/end boundaries,
and snapshot P2P and idempotency counts immediately before and after each run.

### Replay proof limitation

The existing data is not sufficient to confirm that every replay returned the
original transfer:

- The replay counter is a Locust in-process `_seen` classification. It does not
  record or compare the first and replay response bodies or transfer IDs.
- The SQL integrity check proves that no idempotency key was applied twice and that
  no key mapped to multiple transfers, but it does not join each replay-labelled
  Locust request to its first response or compare `transfer_id` values.
- The saved response implementation is replay-oriented, but implementation behavior
  is not runtime evidence for all `1485` measured replay responses.

Therefore, report the replay count as `1485` measured replay-labelled responses,
but do **not** claim that all `1485` were verified to return their original
transfer.

## Focused replay rerun

A focused rerun was performed against `paisa_load` using 20 fixed UUID
idempotency keys. For each key, the identical `100` paise P2P request was sent
twice sequentially, with the replay sent only after the first `201` completed.
The rerun used the existing load wallets and produced the following aggregate
output:

```text
{
  "database": "paisa_load",
  "pair_count": 20,
  "all_passed": true,
  "p2p_transfers_before": 27164,
  "p2p_transfers_after": 27184,
  "p2p_transfers_added": 20
}
```

All 20 pairs passed:

- First and replay status: `201` / `201` for every key.
- First and replay response bodies matched for every key.
- First and replay transfer IDs matched for every key.
- Each key mapped to exactly one P2P transfer.
- Each transfer had exactly two ledger entries (one debit and one credit).
- Every source balance decreased by exactly `100` paise and every destination
  balance increased by exactly `100` paise. The replay did not change balances
  a second time.
- The idempotency record for every key was `completed`.

The 20 transfer IDs were `27379` through `27398`, inclusive. A representative
first result and replay result were:

```text
key: 00000000-0000-4000-8000-000000000000
first_status: 201
replay_status: 201
same_status: true
same_body: true
first_transfer_id: 27379
replay_transfer_id: 27379
same_transfer_id: true
database_transfer_count: 1
database_ledger_entries: 2
source_delta_paise: -100
destination_delta_paise: 100
balances_change_once: true
idempotency_status: completed
passed: true
```

This rerun proves replay identity for these 20 keys. It does not retrospectively
prove the response identities of all `1485` measured replay-labelled responses.

The post-rerun SQL integrity output was:

```text
{
  "database": "paisa_load",
  "negative_user_wallet_stored": 0,
  "negative_user_wallet_ledger": 0,
  "debits_paise": 202718400,
  "credits_paise": 202718400,
  "p2p_posted": 27184,
  "p2p_held": 0,
  "idempotency_keys_completed": 27784,
  "idempotency_keys_applied_twice": 0,
  "one_idempotency_key_multiple_transfers": 0,
  "outbox_events": 27384
}
```

## SQL integrity checks

The original pre-rerun raw output is [sql-check.json](./load-results/sql-check.json).

- Negative stored balances for user wallets: `0`
- Negative ledger-derived balances for user wallets: `0`
- Debits: `202716400` paise
- Credits: `202716400` paise
- Debits equal credits: yes
- No idempotency key was applied twice: yes
- Database: `paisa_load`
- Wallet/user count: `200` / `200`

Outbox rows present: `27364`. The worker was not started and outbox publishing was
not measured. Test events therefore did not enter the shared worker queue.

## Raw results

- Warm-up: [stats](./load-results/warmup_stats.csv), [history](./load-results/warmup_stats_history.csv), [failures](./load-results/warmup_failures.csv), [exceptions](./load-results/warmup_exceptions.csv)
- 10 users: [stats](./load-results/users10_stats.csv), [history](./load-results/users10_stats_history.csv), [failures](./load-results/users10_failures.csv), [exceptions](./load-results/users10_exceptions.csv), [counters](./load-results/users10-counters.json)
- 20 users: [stats](./load-results/users20_stats.csv), [history](./load-results/users20_stats_history.csv), [failures](./load-results/users20_failures.csv), [exceptions](./load-results/users20_exceptions.csv), [counters](./load-results/users20-counters.json)
- 50 users: [stats](./load-results/users50_stats.csv), [history](./load-results/users50_stats_history.csv), [failures](./load-results/users50_failures.csv), [exceptions](./load-results/users50_exceptions.csv), [counters](./load-results/users50-counters.json)

The SQL check script is [scripts/load_check.py](../scripts/load_check.py), and the
payment load script is [scripts/locustfile.py](../scripts/locustfile.py). The seed
script is [scripts/load_seed.py](../scripts/load_seed.py).
