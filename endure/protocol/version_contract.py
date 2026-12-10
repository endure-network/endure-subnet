"""Protocol version contract for cross-validator semantics (spec §6).

Anything consensus-critical — scoring constants, validation rules, wire
formats — must live inside WATCHED_PATHS so changing it trips the digest
and forces a deliberate version bump. tests/quality_gates enforces that
watched code never imports unwatched modules (storage mechanics excepted),
so constants cannot drift outside the contract again.
"""

from pathlib import Path

ACTIVATED_VERSION_REGISTRY_DIGEST = (
    "414c9b8f1c0d71bf95eb0c8a24faf496a9485e29733698da3b41a45807d9c24c"
)
ACTIVATED_VERSION_HISTORY_DIGEST = (
    "548e8bcd146de07d0001ac2d4349a3ddceda5ede288f96a537a976cc1e62e5de"
)

# The release guard checks this candidate's lease against staging history.
TREASURY_LEASE_KEY = 2046

WATCHED_PATHS = (
    Path("endure/assessment"),
    Path("endure/protocol"),
    Path("endure/aggregation"),
    Path("endure/scoring"),
    Path("endure/publication"),
    # Admission, snapshot membership and historical eligibility are semantic,
    # even though their transactions live in the persistence boundary.
    Path("endure/storage/repository.py"),
    Path("endure/runtime/treasury_config.py"),
    Path("endure/runtime/treasury_emission.py"),
    Path("endure/runtime/treasury_release.py"),
)

# Previous accepted protocol snapshot. When watched paths change, promote the
# current values into the previous fields, then write the new digest and bump
# the current version key.
PREVIOUS_VERSION_KEY = 2045
PREVIOUS_VERSION_DIGEST = (
    "933cf2b04ab774e8d8d1a0632790e15bacfd8fe332692fc24d3373eb75473e88"
)

# Production serving status and CURRENT_VERSION_KEY stay unchanged until R6.
# Alpha Risk R6 is the semantic activation: risk.v1.subnet_alpha is served by
# default, live mainnet Alpha market data is wired for live runtimes, and scoring
# constants/tier thresholds are frozen. This is the single authorized R6 key bump.
# 21: absence-aware scoring (docs/specs/2026-07-20-scoring-fairness-deltas.md
# §1). The Alpha Risk scoring set becomes active-EMA hotkeys ∪ current
# submitters: an expected miner with no accepted reveal now receives a zero
# observation per resolved coordinate, so skipping a round decays the EMA
# instead of preserving it, and a dormant miner can no longer earn from a
# stale EMA indefinitely. Confirmed-deregistered hotkeys (two consecutive
# metagraph resync generations absent) and fully-decayed absent hotkeys
# (every scored-coordinate EMA below 0.01) are archived out of the active
# state; re-registration cold-starts from the zero prior. Emitted weights are
# additionally filtered to currently-registered hotkeys; consensus weighting
# still uses the unfiltered blended scores, so a bundle accepted while
# registered keeps its earned consensus weight. This changes active
# risk.v1.subnet_alpha scored semantics, so it is an authorized key bump,
# not a fold. The §2 weight-emission audit trail (storage + base hook) is
# validator-internal observability and folds into this key.
# 22: confirmed-deregistration archival is marker-based and deferred. A horizon
# is archived only after every unfinished round has persisted its resolution
# marker for that horizon; incomplete passes cannot make it eligible. Each
# archival attempt is contained per horizon and retries next tick after a
# storage failure, while successful archival emits fresh weights. This changes
# watched scoring behavior and requires a lockstep key cutover.
# The digest is a build-time plus lockstep-deploy invariant: all validators and
# miners must run the same watched tree for a key. The wire check carries only
# the integer version key.
# 23: reveal admission is bounded per round and miner, while an exact retry of
# an already accepted reveal is idempotent. This prevents repeated validation
# work and unbounded in-memory/disk pressure without changing accepted payload
# semantics. Validators serving this key must deploy the handler together.
# 24: accepted-reveal idempotency validates the request protocol key before
# acknowledging the persisted verdict, and reveal-attempt admission is stored
# atomically with the submission so the budget survives validator restarts.
# Validators serving this key must deploy the handler and migration together.
# 25: weight-emission intents bind the recorded protocol key into their
# canonical identity, and the activated-version registry prevents any consumed
# key or digest from being reassigned. Validators must cut over in lockstep.
# The public-release cleanup folds into this key: it removes an unused schema
# lookup helper and refreshes package documentation without changing wire,
# validation, aggregation, scoring, or publication behavior.
# 26: structural remediation of the validator runtime replaces mutable
# scoring-orchestrator state with an immutable per-call resolution context,
# makes SQLite the sole emission score authority, and extracts vertical
# dispatch to delete schema-ID branches below composition roots. Wire formats,
# schemas, migrations, and scoring and aggregation math are unchanged. This is
# an internal refactor, so validator and miner lockstep is required only by the
# existing digest-pinning mechanism.
# 27: deleting the legacy bank-risk reference vertical changed the watched tree.
# Wire formats, canonical serialization, commit binding, validation verdicts,
# aggregation, and scoring math are unchanged; only the digest moves.
# 28: the RC1 correctness cutover bounds live sampling to the deterministic
# resolution window, settles missing archive timestamps after grace, prevents
# later joiners from receiving retroactive absence observations, and persists
# the next-commit-close publication embargo. Validators and miners must deploy
# this scoring and publication contract in lockstep.
# 29: the RC1 public-cleanup cutover removes stale source citations and an
# obsolete reference-miner roadmap promise, and consensus publication now skips
# an accepted bundle that no longer parses (the policy scoring already applied)
# instead of leaving the round open forever. Wire formats, scoring math, and
# aggregation of parseable bundles are unchanged; validators and miners still
# cut over in lockstep under the new key.
# 30: target resolution is budgeted per tick. A tick resolves targets only
# while its wall-clock resolution budget lasts; remaining horizons and rounds
# defer to the next tick through the persisted realized-target /
# partially_scored resumption path, so an archive-heavy 30d horizon no longer
# holds one tick open past the watchdog window. Wire formats, resolved values,
# scoring math, and aggregation are unchanged — only intra-validator pacing
# moves — so validator and miner lockstep is required only by the existing
# digest-pinning mechanism.
#
# 20: Alpha Risk calendar-independent daily rounds
# (docs/specs/2026-07-18-alpha-risk-24x7-rounds.md). The served Alpha schema
# now uses a fixed 20:00 UTC anchor, including weekends and NYSE holidays, so
# validators and miners must deploy this schedule change in lockstep.
# The 2026-07-21 determinism remediation folds into key 20: scoring reads the
# exact bundle set snapshotted at consensus publication (restart-safe), both
# resolution window boundaries are deterministic finalized-chain timestamp
# lookups (start: first block at/after reveal_close; end: last block at/before
# reveal_close + horizon) instead of head-relative or 12s/block estimates, and
# transient archive unavailability — including the boundary lookups themselves —
# defers horizon resolution (24h grace before voiding) instead of permanently
# voiding it. Wire formats, scoring math, and tier thresholds are unchanged;
# resolved values become identical across independent validators.
# 2041: signed submissions bind all request fields; reveal persistence follows
# bounded admission and accepted retries remain idempotent. Miners and validators
# must deploy together. This shared release key clears the SN30 chain floor.
# Includes the 15-netuid mainnet universe refresh; mainnet serving opens
# behind the explicit --endure.serving_stage mainnet acknowledgement.
# 2042: release-pinned admission on served testnet and mainnet (operator values
# ignored with a warning; axon-off emission refused on mainnet), atomic
# reveal/snapshot closure and immutable empty snapshots. Watched
# decisions: storage admission/selection; miner axon admission; the scoring set
# (expected miners, archival) and deregistration confirmation; which schema is
# served, genesis-based chain classification, where the consensus settings are
# pinned, mainnet-policy applicability and
# the owner-vote network; emission planning from one chain snapshot (identity,
# permit, strict rate limit, scored UIDs matching the snapshot, the on-chain
# SubnetOwnerHotkey recipient pinned to the SN30 owner on mainnet) and its
# pre-submission recheck; the score-to-u16 composition; and Alpha market-data
# sampling (canonical blocks, boundary searches, gap policy, the scoring retry
# budget, and the missing-value and gap-versus-outage classification of archive
# reads). Unwatched runtime code performs RPC/SQLite I/O, CLI plumbing, process
# lifecycle, the startup archive-probe schedule, and non-consensus health
# severity.
# 2043: the owner burn rate. On served mainnet SN30 and testnet, a scored vote
# gives the subnet owner UID the burn rate its hotkey publishes as its subnet
# commitment ``endure.burn_bps=<0..10000>``, read at the emission snapshot
# block; miners share the rest by earned weight, and the owner hotkey and every
# hotkey of the owner coldkey (whose incentive the chain withholds) earn
# nothing at any rate. A missing or malformed commitment burns the whole vote
# and a zero rate pays the earned vector without those hotkeys, so scored votes
# on owner-vote networks now require a valid owner (the pinned SN30 owner on
# mainnet). Watched decisions: when the commitment is read (after owner,
# permit and rate limit) and its binding to the snapshot owner and block, the
# record decoding and grammar, the full-burn default, the chain-withheld set,
# the blended raw vector, the pre-submission recheck at every rate (chain
# limits, withheld UIDs, the owner's u16 share by the encoding's rounding), and
# the submission-block owner-state recheck. The queries are unwatched RPC I/O;
# no schema migration.
# 2044: identical-forecast pooling. Emission weights pool exact-duplicate
# forecasts: each registered hotkey with a positive blend is assigned to the
# oldest group that revealed its values in one of the newest five revealed
# rounds, and the hotkeys assigned to one group are levelled to its best
# member: each gives up the same amount of sharpened score, or all of its own
# if that is less. Pools never overlap, k equal copies split one hotkey's
# weight, and joining copies never cost the rest of a pool more than they give
# up themselves. The vote rounds each pool's total to u16 once, as one
# hotkey's, breaking equal remainders in an order drawn from the first
# finalized mainnet block stamped at least a minute after the newest round's
# reveal close, the same at every validator with that window; a round joins
# the window once that block is final.
# Scores, EMAs, consensus weighting and the owner commitment are unchanged.
# Watched decisions: the pool key (values only), the window, the assignment
# to the oldest group, membership, the pooled normalization, the pool
# rounding and its tie order, the tie seed's block, its hash, what a failed
# read means and which window votes keep meanwhile (chain_tie_seed,
# _seeded_window), and which runtimes read live mainnet data and draw seeds
# from it (reads_live_mainnet). Reading the revealed-round IDs is a
# watched storage query; only the archive reads are unwatched I/O. No schema
# migration.
# 2045: archive resilience. A pool tie seed, once read, is stored per round
# (migration 0016), so a restarted validator orders ties without the archive;
# the seed's block and hash are unchanged. While the archive shows neither
# newest round's seed, votes take the newest stored seed and the newest
# revealed rounds up to its round, the same whether the validator restarted
# or not. The timestamp-to-block boundary searches start from a 12-second
# estimate corrected by one read, then gallop and bisect; they return the
# block the bisection from block 0 returned, in a few reads instead of about
# 25. Watched decisions: the seed store and its read before the chain
# (_tie_seed, repository tie_seed/record_tie_seed), the window votes take in
# an outage (_seeded_window, repository newest_tie_seed/revealed_round_ids)
# and the boundary searches (market_sampling). The blended score counts each
# 30d EMA by its maturity and holds back part of each (netuid, output) pair's
# 5d score until its 30d record matures (blended_score, LONG_HORIZON_HOLD_BACK).
# EMAs and pooling are unchanged.
# 2046: treasury routing (docs/specs/2026-11-30-treasury-emission-routing.md).
# Watched policy binds the finalized record to the owner, checks recipient
# eligibility (it never set or committed weights; a permit alone doesn't
# disqualify) and public custody, and validates the three-way encoded vote.
# It reads the channel only on testnet subnet 504 and on mainnet SN30 under the
# pinned owner hotkey and the mainnet serving stage (treasury_release). No
# valid active record means legacy allocation, so a deployment alone does not
# route.
CURRENT_VERSION_KEY = 2046
CURRENT_VERSION_DIGEST = (
    "9022eddec598fd9b166f8e69670854c6f785a482fd40803521562fadb7c0a29b"
)
