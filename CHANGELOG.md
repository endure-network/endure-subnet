# Changelog

## Unreleased

- Miners discard the dendrite's request history after each push, so memory no
  longer grows with every request sent.
- The SDK gives up on an unanswered market-data request after one timeout instead
  of repeating it; archive clients close without error or leaked memory.
- An archive's `Failed to get runtime version` answer goes through Endure's own
  paced, bounded retries; the SDK repeated it with no limit.
- When an archive returns no hash for an older block, its pool read is retried as
  an outage; it used to record the current reserves as that block's price.
- A second soak-miner compose file runs miners 2 to 5 beside a validator from a
  published image, with resource limits and a start gate.

## v0.1.5 — treasury routing

Package/API version `0.1.5` uses protocol key `2046`. Miners and validators
upgrade together. See the [release notes and soak criteria](docs/releases/v0.1.5.md).

- Protocol key `2046` adds owner-authorized treasury routing on testnet `504`
  and mainnet SN30, with legacy voting until the owner activates channel `228`.
- A treasury recipient stays eligible with a permit from outside stake and loses
  eligibility once it sets or commits weights. The owner tool checks auto-stake custody.
- Unprovable storage maps or voting history prevent treasury routing.
- The schema v4 rehearsal verifier checks five finalized windows, including custody credits.

## v0.1.4 — archive resilience and horizon-maturity blend

Protocol key `2045`; miners and validators must upgrade together. No
chain-parameter change: SN30's `weights_version` (`2040`) accepts key `2045`.
Package/API version is `0.1.4`. See the
[release notes, operator upgrade and soak decision](docs/releases/v0.1.4.md).

- The blend counts each 30-day EMA by its maturity, so first 30-day rounds no
  longer halve it; up to 20% of a 5-day score waits on the 30-day record.
- Each round's pool tie seed is stored once read (migration `0016`), so a
  restarted validator votes without reading the archive, even through an outage.
- Timestamp-to-block searches start near the target: about 4 archive reads
  instead of 25, returning the same blocks.
- A validator whose archive only throttles at startup reports `unverified` in
  `runtime.archive_check` and re-checks hourly; a definitive failure stops it.
- Nothing is read from a market-data archive before it answers the mainnet
  genesis.
- Any archive rate-limit answer, including the public archive's in-band
  `Historical work rate limit exceeded`, pauses all archive reads for 60 seconds.
- A throttled block-timestamp read is retried instead of read as zero, and each
  timestamp takes two archive requests instead of four.
- Each Alpha pool snapshot takes one runtime call instead of two.
- A live validator's `health_tick_max_duration_seconds` must also leave room for
  a 180-second archive re-check: it must exceed the resolution budget plus 780.
- The operator-node miner template reads the public lite node by default.

## v0.1.3 — identical-forecast pooling

Protocol key `2044`; miners and validators must upgrade together. No
chain-parameter change: SN30's `weights_version` (`2040`) accepts key `2044`.
Package/API version is `0.1.3`. See the
[release notes, operator upgrade and soak decision](docs/releases/v0.1.3.md).

- Pool identical forecasts in emission weights: each hotkey joins the oldest
  group that revealed its values in one of the five newest revealed rounds,
  and a pool weighs what its best member would alone. Forecasts that differ in
  any value are paid as before.
- Round each pool to whole u16 units once; ties follow a finalized mainnet
  block hash read from the market-data archive.
- Validators that read live mainnet data, testnet included, check their
  archive and tick budgets at startup.
- `/miners` reports the pooled `weight_share` and each hotkey's `pool_size`.
- Release images are write-once per commit; a re-run reuses them
  (`RELEASE_IMAGES_REUSED`).

## v0.1.2 — owner burn rate

Protocol key `2043`; miners and validators must upgrade together. Chain
parameters, including SN30's `weights_version` (`2040`), are unchanged.
Package/API version is `0.1.2`. See the
[release notes, operator upgrade and soak decision](docs/releases/v0.1.2.md)
and [#77](https://github.com/endure-network/endure-subnet/pull/77).

- Add an owner-controlled burn rate. On served mainnet SN30 and testnet, a
  scored weight attempt reads the subnet owner hotkey's commitment at the
  emission snapshot block. `endure.burn_bps=<0..10000>` gives that share of the
  vote to the owner UID, whose miner emission the chain burns; miners share the
  rest by earned weight. The owner hotkey and every hotkey of the owner's
  coldkey earn nothing at any rate, since the chain withholds their incentive.
  A missing or malformed commitment burns the whole vote, so miners are paid
  only on the owner's explicit instruction; `endure.burn_bps=0` pays the earned
  vector without those hotkeys. A new rate applies at each validator's next
  weight attempt, with no flag change or restart. With no positive score the
  owner vote is unchanged.
- Scored votes on owner-vote networks now require a valid subnet owner (the
  pinned SN30 owner on mainnet) and abstain with the owner-vote block reasons
  otherwise, because the burn rate is only as trustworthy as the key that
  publishes it. The commitment is read from the snapshot's owner at the
  snapshot block, and a record newer than that block is refused. A read error
  is retried in place, up to three attempts (the RPC gate's own throttle and
  stall signals go straight to the gate); a read that still fails abstains with
  `owner_commitment_unavailable` and is retried next epoch.
- Recheck every scored vote on owner-vote networks before sending, at any rate
  including zero: chain `min_allowed_weights` and `max_weight_limit` of `1`, no
  earned weight on a withheld UID, a max-scaled u16 vector with unique UIDs,
  and an owner share within the encoding's rounding bound of the burn rate.
  The owner and the vector's UIDs are then re-read at the submission block, and
  an owner, coldkey or registration change refuses the attempt. A read error
  on that re-read is retried in place at the same block, up to three attempts
  (gate throttle and stall signals excepted), before the attempt is refused and
  retried next epoch.
- Read the owner commitment only once owner resolution, permit and the strict
  rate limit allow the attempt.
- Record no score provenance on the owner's audit row while miners sharing a
  burned vote keep theirs, and report the planned rate as `emission_burn_bps`
  in `/health` (`null` while abstaining or disabled).
- Add `--endure.devnet_owner_vote`, which runs the testnet owner vote and burn
  rate on a local chain and is refused on the mock chain, testnet and mainnet,
  and `make devnet-burn-cycle`: the compressed cycle publishes the rate with
  `scripts/set_burn_rate.py`, then requires a confirmed vote with the owner's
  share and `/health` reporting the rate. Devnet qualification runs it after
  the plain cycle. The cycle runner now refuses any endpoint that is not a
  loopback URL with a development-chain genesis before it reads a wallet or
  publishes anything.
- Add `scripts/set_burn_rate.py` to read the rate at one block, or publish one
  from the owner hotkey and read it back after finalization. On mainnet it
  refuses to publish unless the subnet is SN30 and its owner is the pinned
  hotkey.
- Digest-cover the commitment read decision and its snapshot binding, the
  record decoding and grammar, the full-burn default, the chain-withheld set,
  the blended raw vector and the burn-share recheck (`emission_policy.py`). The
  emission snapshot now also reads the owner coldkey and per-UID coldkeys. No
  schema migration or new dependency.

## v0.1.1 — SN30 correctness cutover

Protocol key `2042`; miners and validators must upgrade together. Chain
parameters, including SN30's `weights_version` (`2040`), are unchanged.
Package/API version is `0.1.1`. See the
[release notes, operator upgrade and soak decision](docs/releases/v0.1.1.md)
and [#72](https://github.com/endure-network/endure-subnet/pull/72).

- Serialize commit/reveal persistence with round closure; acknowledge only
  durable accepted reveals and preserve frozen empty snapshots.
- Validate protocol keys and windows on capped commit retries.
- Pin admission on served testnet and mainnet to zero additional miner stake,
  10 commit/reveal attempts, and a 100-block metagraph/weight-attempt epoch.
  Any other `--endure.min_miner_stake`, `--endure.max_commits_per_round`,
  `--endure.max_reveals_per_round` or `--neuron.epoch_length` value is ignored
  with a warning naming the option, the given value and the protocol value
  (v0.1.0 advised a positive stake floor on live networks; a refusal would
  crash-loop those operators). Mock/local chains keep them configurable. Unsafe
  axon-off emission on mainnet is still refused. The operator templates no
  longer carry `MIN_MINER_STAKE` or `EPOCH_LENGTH`.
- Validate mainnet archive identity and historical timestamp/reserve availability
  before transport startup; transient transport failures such as an HTTP 429
  cooldown are retried until the probe's 120-second deadline, while missing
  history (including a pruned node's discarded-state RPC error) fails promptly.
  The SQLite URL/path and mainnet hotkey file are checked offline first.
- Classify a live chain whose endpoint is not a named mainnet/testnet alias by
  its genesis hash before any gate runs, so an operator's own Finney node on
  loopback, a tunnel or `--subtensor.network local` gets the mainnet gates,
  live market data and the owner vote instead of dev-only fixtures. The
  chain identity is derived on every start, from a named endpoint or by reading
  the genesis of any non-aliased endpoint, is never taken from a config file,
  and genesis is compared as normalized hex. Refuse mainnet time compression before the archive probe.
- Read the startup chain genesis with a lightweight client, retrying an HTTP
  429, DNS failure or booting node with capped backoff for up to 30 seconds;
  each attempt is time-bounded, so a hung connect cannot stall startup. A
  built client is closed after its attempt; a client whose constructor fails
  after connecting is released when the attempt ends (no retained traceback),
  so its finalizer closes the socket without waiting for cyclic GC.
- Compare the archive probe's genesis as normalized hex, and retry an empty
  genesis answer instead of refusing the archive as not mainnet.
- Digest-cover storage selection, the score-to-chain composition (abstain on no
  positive score, chain limits, u16 encoding), miner axon admission (registered
  hotkey and stake floor), two-resync deregistration confirmation, emission
  planning and its pre-submission recheck (`emission_policy.py`), and Alpha
  market-data sampling decisions (canonical sample blocks, timestamp-to-block
  boundary searches, series gap policy, scoring retry budget, missing-value
  and gap-versus-outage classification of archive reads), moved unchanged into
  `market_sampling.py` (old-vs-new differentials: 0 mismatches); which schema
  is served (`consensus_policy.py`);
  remove the unused `moving_average_alpha`/`update_scores` path.
- Accept, ignore and warn on options that no longer do anything, on every
  network: `--endure.fetch_delay_seconds` (its plumbing and the never-called
  scheduler `resolution_due()` methods are deleted), `--neuron.dont_save_events`
  and `--neuron.events_retention_size` (the events logger nothing wrote to is
  deleted, so no empty `events.log` is created), and the already-removed
  `--neuron.moving_average_alpha`. Without `--strict`, `bt.Config` silently
  drops an unregistered option, so a leftover `--neuron.moving_average_alpha`
  was never refused, only ignored without a trace; it now logs a warning. None
  of these values applies on any network. They are deleted at the next
  protocol key change.
- Add a standing owner-vote fallback for served Alpha Risk on mainnet SN30 and
  Bittensor testnet: whenever the score vector has no positive entry (cold
  start, or after every scored miner is archived), submit the whole vote to the
  UID of the on-chain `SubnetOwnerHotkey`, resolved in the same metagraph
  snapshot; any positive score switches back to earned weights with no flag
  change or restart. Mainnet additionally pins genesis, netuid `30`, and the
  owner hotkey, and refuses a testnet owner vote on the mainnet genesis. Unsafe
  chain or owner state abstains with a distinct `emission_reason` and
  `emission_blocked_reason` and retries each epoch; owner mismatch/unregistered
  and chain-pin failures degrade `/health` immediately; snapshot, validator
  identity and unreadable-score-state blocks after a continuous blocked streak
  (across reasons) has been re-observed for 2 epochs,
  because last weights age toward
  SN30's 5000-block `activity_cutoff`. This is a fallback allocation, not earned
  reputation or evidence of model accuracy; no synthetic scores/EMAs or
  earned-score audit provenance are created. Mock and local chains keep
  all-zero abstention.
- Plan both emission modes from one chain snapshot: validator identity, permit,
  and Subtensor's strict weights rate limit (SN30: 180 blocks vs a 100-block
  epoch). A not-yet-due attempt defers with `chain_rate_limit` (or
  `no_validator_permit`) instead of recording a failed submission.
  Eligibility gates are judged on the newest live head an emission decision
  used, not the cached metagraph block, so a due attempt is never reported as
  `chain_rate_limit` and its overdue clock is not restarted.
- Read the immutable genesis hash once per transport generation instead of
  twice per emission attempt and once per resync, and fetch the emission
  plan's `MetagraphInfo` with only the six fields it uses (about 80% smaller
  runtime-call payload on SN30; identical plans).
- Mock mode (`make dev` / `--mock`) with weight setting on now reaches the mock
  chain's `set_weights` in scored mode and confirms it: the mock chain advances
  one block per 12 s, the mock validator holds a permit, and the mock serves the
  plan's selective `MetagraphInfo`, direct (non-CR4) submission, and the
  confirmation reads. Before, the mock block never advanced, so a mock
  validator never came due. Mock stays abstaining for the owner vote.
- An immediate-severity block (`owner_hotkey_mismatch`, `owner_unregistered`,
  `owner_vote_chain_mismatch`) keeps `/health` at 503 when a durable
  score-read failure interrupts it, instead of waiting out the 2-epoch
  transient clock.
- No database read happens while the process-wide emission lock is held:
  `/health` reads its confirmation summary (cached for 5 s) and the startup
  fence before taking the lock, the startup fence is read once (it is immutable
  once written), and open-confirmation state is tracked in memory at
  prepare/submit/fail and re-read from the database at startup, before each
  write and after every reconciliation. A run-loop pass now makes no database
  query (before: 2), so a stalled `/health` read can no longer delay weight
  setting.
  The startup fence is loaded once at construction, before the API thread
  starts; a `/health` read that finds no fence yet is never cached, so it
  cannot overwrite the fence the run loop just recorded and re-fence emission.
  A `/health` confirmation summary read that straddles an emission event is
  never served from the cache: each cached summary carries the event
  generation it was read under and is served only while that generation is
  current, so `/health` never shows pre-event counters for the rest of the
  5 s window, however the event interleaves with the store.
- `/live` is served on the API event loop instead of the 40-thread worker pool
  shared with `/health` and the public read endpoints. Before, 40 slow
  `/health` requests made `/live` time out, so a container healthcheck (5 s
  timeout) could restart a validator whose only fault was a slow database.
- The pre-submission recheck re-resolves the snapshot's owner against the exact
  metagraph, chain identity, and constraints the vector was prepared from; a
  failure aborts before sending, counts as one failed attempt, is recorded in
  the weight-emission history as a never-sent `failed` batch (so it survives a
  restart in `failed_weight_submissions_total`), and retries at the next epoch,
  not in a hot loop.
- Mode is a pure function of current scores and network, with no latch or
  retained history decision. Scores are rebuilt from durable EMAs at startup,
  after every metagraph resync, and at the start of every weight attempt, so a
  re-registered miner keeps its earned weight and a running validator agrees
  with a restarted one; unreadable score state abstains as a
  `score_state_unavailable` block and never reports `owner_vote`. Scored mode
  refuses to send a UID's earned weight when its hotkey changed on chain but
  not yet locally (`chain_snapshot_inconsistent`). A failed scoring tick keeps the previous vector,
  so neither reads as zero scores; a consistent SQLite backup reproduces its
  own scoring state. Never copy testnet state into mainnet.
- Mark open weight batches from a previous validator identity `unconfirmed`
  once their deadlines pass, so they no longer hold emission on
  `confirmation_pending`.
- Subtensor accepts a `version_key` at or above SN30's chain `weights_version`
  (`2040`), so key-`2042` submissions need no `weights_version` change.
- Replace the external-setter/restart cutover with one final emission-enabled
  Endure process, axon on and `disable_set_weights` omitted/default-false.
  An explicitly true flag remains an indefinite off switch for both modes.
  Recipient/owner checks, permits, chain constraints, rate limits, startup
  fencing, one-in-flight submission, and durable finalized confirmation remain
  required. Scoring coefficients and the mainnet target universe are unchanged.
- Expose emission mode, stable wait/failure reasons, and expected submission and
  confirmation deadlines on existing health/log surfaces. Missing first
  submissions can degrade readiness; intentional eligibility waits do not.
  Document scheduler/fence startup delay and activity-cutoff headroom.
- End validator and miner processes (including the forced restart after chain
  RPC abandonment) with an explicit exit after log drains,
  bypassing interpreter finalization: archive workers blocked after the probe
  times out, or an unclosed SDK websocket after a construction-time `sys.exit`
  such as an unregistered hotkey, previously hung the process indefinitely.
  Watchdog teardown keeps the 60-second hard-exit fallback.
- SIGTERM/SIGINT during a wedged neuron construction now exits after a
  10-second grace instead of hanging.
- The startup log shows the endpoint the SDK actually dials, with credentials
  redacted.

No schema migration is added. See the [mainnet cutover procedure](docs/running_on_mainnet.md#coordinated-cutover)
and [conditional determinism limits](docs/economic-limitations.md#conditional-determinism).

## v0.1.0 — Initial Alpha Risk release

Protocol key `2041`: signed submissions, miner score ownership, the 15-subnet
universe, and active-coordinate scoring with retired reputation preserved.
Independent operator installation and digest-preserving `:testnet`, `:prod`,
and version-tag publication are documented. Package/API version is `0.1.0`.
See the [release decision and known limitations](docs/releases/v0.1.0.md).

## v0.1.0-rc.3 — Operational hardening on the soaking key-30 line

Miner hard-exit symmetry with the validator watchdog, a configurable overdue
grace for `/health` round-resolution readiness, and test hardening. Protocol
key `30` and its watched-path digest carry over from rc.2 unchanged. See the
[candidate notes](docs/releases/v0.1.0-rc.3.md).

## v0.1.0-rc.2 — Watchdog exit hardening and resolution budgets (key 30)

Bounded chain-RPC operations with abandonment budgets and transport
replacement, per-tick resolution budgets with deadline-aware archive fetching,
restart observability in `/health`, remote log shipping, and the protocol
key `29` → `30` re-lease. See the
[candidate notes](docs/releases/v0.1.0-rc.2.md).

## v0.1.0-rc.1 — Candidate pending live acceptance

First experimental testnet-alpha prerelease. Alpha Risk V1 is the active served
vertical; mainnet operation remains prohibited pending the soak/code gate. See
the [candidate notes](docs/releases/v0.1.0-rc.1.md) and
[economic limitations](docs/economic-limitations.md).
