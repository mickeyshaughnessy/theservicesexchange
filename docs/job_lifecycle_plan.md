# Job lifecycle hardening — work plan

Status: approved by Michael (2026-11-28). Scope: the job-completion stage, from
`/grab_job` to a terminal state. This doc is the plan of record; `openapi.yaml`
is the contract and is updated before the code.

## Hard rule: the exchange never touches money

The RSE never handles, moves, escrows, or charges money. Payment is settled
directly between buyer and seller. The exchange only **records** reported
payment status, runs **timers**, and keeps **reputation**. `_optional_charge_for_bid`
stays a stub and is not wired into any of this. Dispute outcomes such as
"refund" are recorded, never executed.

## What exists today (review notes)

| Area | Where | Notes |
|---|---|---|
| Storage | `utils.py` — DigitalOcean Spaces (S3 API) via boto3; one JSON object per job/bid/account; 2–15 s in-process cache | No transactions. Probe (2026-11-28, prod bucket): `PUT If-None-Match: *` is honoured (412 on existing key; 12-way race → exactly 1 winner). Public reports say Spaces does **not** honour `If-Match`, so compare-and-swap on an ETag is not usable. |
| Grab | `handlers.grab_job` | Picks best bid, `save_job` then `delete_bid`. No claim → two sellers can win the same bid. Cooldown `GRAB_JOB_COOLDOWN_SECONDS` (900 s). |
| Reject | `handlers.reject_job` + `_restore_bid_from_job` | Fixed in `0b1ba6d` (restores bid, cumulative `rejected_by`, idempotent). Free-text reason only, no rate tracking. |
| Sign | `handlers.sign_job` | First signature applies the rating to the counterparty immediately. Completes only on both signatures; no timers; read-modify-write without a lock. |
| Job chat | `ensure_job_channel`, `_post_system_message`, `/jobs/{id}/messages` | Channel `active` only for `accepted`/`completed`; read-only otherwise. System messages are our notification path (plus `_emit` activity events). |
| Disputes / adjudication | `file_dispute`, `admin_list_disputes`, `admin_resolve_dispute`; routes `/jobs/{id}/dispute`, `/admin/disputes`, `/admin/disputes/{id}/resolve` (X-Admin-Key) | This is the existing abuse/flagged-job adjudication queue ("Disputes (flagged jobs, admin review queue)"). Filing does not touch the job; resolving only records `resolved`/`dismissed`. **We extend this queue; no parallel admin flow.** |
| Reputation | `calculate_reputation_score` = Bayesian-ish avg of `stars/total_ratings` | No penalties concept. |
| Background work | No in-process scheduler. Prod uses root crontab (`build_demand_catalog.py` hourly, installed by `deploy.sh`; auto-bids every 30 min). gunicorn has 4 sync workers. | Sweeper = cron script installed by `deploy.sh`, every 5 min. |

## State machine

```
                 grab (atomic claim)
   bid ───────────────────────────────▶ accepted ──deliver / first sign──▶ delivered ──both signed / window expires──▶ completed
    ▲                                    │  ▲  │                              │  │
    │ reject / no-show / repost          │  │  │ request_info                 │  │ payment_issue
    └────────────────────────────────────┘  │  ▼                              │  ▼
                                            │ needs_info ──provide_info──▶ (back to accepted)
                                            │                                  payment_issue ──resolve──▶ (back to previous)
           cancel (buyer, pre-delivery) ──▶ cancelled                          │ 48 h unresolved
           dispute (any active state) ───▶ disputed ◀──────────────────────────┘
                                             │ admin outcome (or 14 d auto close)
                                             ├─ complete ──▶ completed
                                             ├─ repost ────▶ rejected (bid back on board)
                                             └─ close_no_fault ─▶ cancelled
```

Active states: `accepted`, `needs_info`, `delivered`, `payment_issue`, `disputed`.
Terminal states: `completed`, `rejected`, `cancelled`.

### Transitions

| From | Event | Who | To | Effects |
|---|---|---|---|---|
| (bid) | `POST /grab_job` | seller | accepted | Atomic claim; sets `due_by = now + JOB_DUE_DEFAULT`, `due_by_cap = now + JOB_DUE_MAX`. Loser of a race gets **409**. |
| accepted | `POST /job_ping` | seller | accepted | `due_by = min(max(due_by, now + JOB_PING_EXTEND), due_by_cap)`. |
| accepted, needs_info | `POST /reject_job` (+`reason_code`) | seller | rejected | Bid restored. Counts toward reject rate unless exempt (needs_info unanswered past its deadline). |
| accepted | `POST /request_info` | seller | needs_info | Pauses `due_by`; `info_deadline = now + INFO_RESPONSE` (48 h); buyer notified in chat. Max `MAX_INFO_REQUESTS` (3) per job. |
| needs_info | `POST /provide_info` | buyer | accepted | Answer posted to chat; `due_by`/cap shifted by paused time. |
| accepted | `POST /deliver_job` (alias `/deliver`) | seller | delivered | `sign_deadline = now + SIGN_WINDOW` (72 h). |
| accepted | first `POST /sign_job` | either | delivered | Same as deliver (`delivered_via=signature`); `sign_deadline = now + 72 h`. Rating stored, **not applied**. |
| delivered | `POST /sign_job` | either | delivered → completed when both signed | Ratings applied only at close. |
| accepted, delivered | `POST /payment_issue` | either | payment_issue | Pauses `due_by`/`sign_deadline`; `response_deadline = now + 48 h`; counterparty notified in chat. |
| payment_issue | `POST /payment_issue/resolve` | reporter | previous state | Timers shifted by paused time. |
| accepted, needs_info, payment_issue (pre-delivery) | `POST /cancel_job` | buyer | cancelled | "Buyer cancelled" note on seller's record; no penalty to anyone. After delivery → **409** (use dispute). |
| any active except disputed | `POST /jobs/{id}/dispute` | either primary | disputed | Blocks signing/auto-complete; counterparty gets `response_deadline = now + 72 h`. Terminal jobs: dispute recorded only (legacy behaviour). |
| disputed | `POST /jobs/{id}/dispute/respond` | counterparty | disputed | Statement recorded on the dispute + chat. |
| disputed | `POST /admin/disputes/{id}/resolve` with `outcome` | admin | completed / rejected / cancelled | See adjudication below. |

### Timers (sweeper-enforced)

| State | Timer | On expiry |
|---|---|---|
| accepted | `due_by` (default 24 h, ping +4 h, cap 7 d) | Auto-reject back to board via the restore path, seller marked **no-show** (reputation hit, counts in reject rate), seller can't re-grab, buyer notified in chat. Legacy accepted jobs without `due_by` get one first (`now + default`) instead of being reclaimed instantly. |
| needs_info | `info_deadline` (48 h) | Seller may reject penalty-free. After a further `NEEDS_INFO_SELLER_GRACE` (24 h) the sweeper returns the job to the board penalty-free. |
| delivered | `sign_deadline` (72 h) | Auto-complete. If the buyer never signed (and no dispute), buyer gets an unresponsive reputation hit. |
| payment_issue | `response_deadline` (48 h) | Auto-escalate to a dispute filed by the reporter. |
| disputed | `response_deadline` (72 h) for the counterparty; `auto_close_at` (14 d) | After response deadline: dispute marked `ready_for_review`. After 14 d with no admin outcome: closed `close_no_fault` (job → cancelled) so nothing is stuck forever. |
| open bid | `end_time` | Bid archived to `bids_expired/`, removed from the board, buyer notified via activity feed (`bid.expired`). |

All timers are paused (and later shifted) while a job is in `needs_info` or
`payment_issue`. Disputes freeze timers permanently (resolution is terminal).

## Reputation and reject rate

- New account field `reputation_penalty` (float, capped at `REPUTATION_PENALTY_MAX` = 2.5),
  subtracted in `calculate_reputation_score` (floor 0). Each penalty also appends to
  `reputation_events` (last 50) for transparency.
- Penalties (configurable): reject-rate over threshold 0.1; no-show 0.5; buyer
  unresponsive on delivered window 0.25; at fault in a dispute 0.5.
- Reject rate: account keeps `job_outcomes` (last `REJECT_RATE_WINDOW` = 20 outcomes:
  `complete`, `reject`, `no_show`, `reject_exempt`, `buyer_cancelled`). Rate =
  (reject + no_show) / (all minus exempt/buyer_cancelled). Applied once the sample
  is ≥ `REJECT_RATE_MIN_SAMPLE` (5). Above `REJECT_RATE_THRESHOLD` (0.34): each further
  penalised reject costs `REJECT_RATE_PENALTY`, and `/grab_job` uses
  `HIGH_REJECT_GRAB_COOLDOWN_SECONDS` (3600) instead of the normal cooldown.
- Reject reason codes: `cant_do`, `unsafe`, `needs_info`, `other` (default `other`;
  free-text `reason` still accepted).
- Ratings are applied only when a job closes as `completed` (both signatures,
  auto-complete, or dispute outcome `complete`). Legacy jobs whose first signature was
  recorded by the old code already applied that rating; a per-side `ratings_applied`
  flag prevents double counting.
- Buyer cancellation: `job_notes` entry `{type: buyer_cancelled}` and counter
  `buyer_cancellations_received` on the seller's account; no penalty.

## Adjudication (existing dispute queue, extended)

`POST /admin/disputes/{id}/resolve` keeps the legacy body `{status: resolved|dismissed, note}`
(record-only) and gains `{outcome, at_fault, note}`:

| outcome | Job | Reputation |
|---|---|---|
| `complete` | → completed; stored ratings applied; completed_jobs++ | `at_fault` (default `none`) gets the dispute penalty |
| `repost` | → rejected; bid restored to board; seller added to `rejected_by` | `at_fault` defaults to `provider` |
| `close_no_fault` | → cancelled | none |

Both parties' accounts get `disputes_won`/`disputes_lost`/`disputes_no_fault`
counters and a `reputation_events` entry. Refunds stay between the parties; an
optional `refund_note` is recorded only. `GET /admin/disputes` gains `ready_for_review`
in its status filter. Admin auth is unchanged (X-Admin-Key).

## Concurrency

- `utils.s3_create_if_absent(key, data)` — PUT with `If-None-Match: *` (header injected
  by a botocore event hook on a dedicated client, since prod boto3 1.34.0 has no
  `IfNoneMatch` parameter). Returns False on 412/409.
- **Grab claim**: key `claims/bids/{bid_id}/{claim_gen}`; `claim_gen` increments each time a
  bid is re-posted. Only the claim winner creates the job; loser gets **409**. A claim
  older than 120 s whose job never got written is treated as stale and broken.
- **Job lock**: `locks/jobs/{job_id}` created with If-None-Match, TTL 30 s, released in
  `finally`; waits up to ~3 s then **409 "busy, retry"**. Every job state transition
  (sign, reject, deliver, cancel, ping, info, payment, dispute, sweeper, admin outcome)
  runs under it, so `sign_job` and the sweeper can't lose writes. Disputes list writes
  take a `locks/disputes` lock. Known limit: account read-modify-write (ratings,
  penalties) is not locked across unrelated endpoints; acceptable for now.

## Sweeper

`scripts/sweep_jobs.py` → `handlers.sweep_lifecycle()`; idempotent, uses job locks;
prints a JSON summary. `deploy.sh` installs a root cron entry every 5 minutes using the
server venv python, logging to `/var/log/rse-sweeper.log`.

## Endpoints (new / changed)

New: `POST /job_ping`, `POST /request_info`, `POST /provide_info`, `POST /deliver_job`
(alias `/deliver`), `POST /cancel_job`, `POST /payment_issue`, `POST /payment_issue/resolve`,
`POST /jobs/{id}/dispute/respond`.
Changed: `/grab_job` (409 on lost claim, `due_by`, dynamic cooldown), `/reject_job`
(`reason_code`, states), `/sign_job` (states, deferred ratings, windows), `/jobs/{id}/dispute`
(moves job to disputed), `/admin/disputes*` (outcomes), `/my_jobs` (new states and timer
fields), `Job` and `Dispute` schemas.

All new job endpoints get `jobs:write` agent scope entries.

## Legacy compatibility

- Jobs without the new fields keep working: missing `due_by`/`sign_deadline` are
  assigned by the sweeper with a fresh grace period; legacy one-signature jobs move to
  `delivered` with a fresh 72 h window.
- Decided during implementation: a legacy job reclaimed after its back-filled `due_by`
  gets **no** no-show penalty (the rule didn't exist when it was grabbed) and is only
  re-posted if the buyer's original deadline is known and still in the future (legacy
  jobs don't carry it, so they are closed as `rejected`/`no_show` and the buyer is
  notified). A legacy half-signed job that auto-completes does not penalise the buyer.
- First prod sweep (dry-run count on 2026-11-28): 56 expired bids to archive, 28 legacy
  accepted jobs to back-fill `due_by`, 13 legacy half-signed jobs to move to `delivered`.
- Legacy dispute bodies and statuses still work.

## Work order / commits

1. This plan.
2. `openapi.yaml` contract.
3. Storage primitives (conditional create, claim, lock) + tests.
4. Lifecycle handlers + routes + tests.
5. Disputes/adjudication + tests.
6. Sweeper script + cron install in `deploy.sh` + tests.
