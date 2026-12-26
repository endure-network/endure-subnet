# Protocol activation history

The machine-readable registry at
[`endure/protocol/activated_versions.json`](../endure/protocol/activated_versions.json)
separates retired activation history from the single unactivated current lease.
An activation is the first appearance of a distinct current protocol key and
digest pair on the first-parent staging lineage. Historical keys may repeat or
skip because each distinct activated assignment is recorded chronologically.

Public activation evidence and lease authority are lowercase SHA-256 receipts.
Historical private preimages remain in the release evidence ledger; the clean
public root and every post-public lease publish reproducible authority preimages.
The protocol contract
pins both the canonical activation-history digest and the complete registry
byte digest.
The protocol-version guard also reconstructs first appearances from the
first-parent `origin/staging` history and verifies every public receipt against
its introducing commit.

The public repository intentionally starts from one clean snapshot at key `27`.
That immutable key/digest pair is the public-history trust root: its new root
commit cannot reproduce the private introducing-commit receipt, so only that
one receipt is exempt. Every later public activation remains source-bound and
must match the available first-parent staging suffix exactly.

The lineage comparison permits exactly two release states:

- before promotion, the staging lineage exactly equals the recorded activation
  history;
- immediately after promotion, the lineage may equal that history plus one tail
  assignment whose key and digest exactly match the exclusive current lease.

No other unrecorded lineage suffix is valid, apart from the explicit key-`27`
public-history root described above. The second state keeps staging CI
green after a merge-commit promotion, whose source commit ID cannot be known in
advance, without treating the new assignment as retired history prematurely.

Each historical receipt is SHA-256 over this UTF-8 private preimage:

```text
SOURCE_COMMIT_SHA1=<full lowercase introducing commit object ID>
CURRENT_VERSION_KEY=<decimal protocol key>
CURRENT_VERSION_DIGEST=<lowercase 64-hex digest>
```

Every line ends with one LF byte, including the final digest line. There is no
BOM, blank line, or other whitespace. Only the resulting receipt is public;
the substituted source value and its mapping stay in the private evidence
ledger.

Run `python -m scripts.quality_gates.checks activation-digests` to print the
canonical candidate values after an authorized registry update. The command is
read-only; copy its output into the protocol contract only after reviewing the
staging-lineage comparison.

After a leased assignment first reaches staging, use the promotion merge commit
ID to calculate its source-bound receipt. In the next candidate update, append
that assignment to `activation_history`, advance `previous_activation_id`, issue
a unique higher current lease, and update the contract's previous-assignment and
registry digest constants. The new lease can then follow the same promotion
cycle. Never append the leased tail before its staging merge commit exists.

Protocol key `27` is the clean public-history trust root and is recorded as
`activation-0040` with digest
`d0884ffa6bf8d98807d20ab9ee8a7a0c2821bb08d0cc6376fb87a6db605cf0fb`.
Its public root commit has a synthetic identity rather than the private staging
promotion identity, so the lineage guard exempts only that root receipt while
still requiring its key and digest exactly.

Key `28` is recorded as `activation-0041`. It carries the bounded live-sampling
fix, missing-timestamp settlement, round-aware miner eligibility, and the
next-commit-close publication embargo. Its watched-tree digest is
`05da1df37dc67de435d0954d9b102be45922c6956822643ff1dcc7a892176e26`.
It first appeared on the public first-parent staging lineage in commit
`d56bcc7fac2f4966568526446f1491156da4c753`; applying the source-bound receipt
format above produces
`be858c97c085aba909bcb0784b09e268474e32991444404435970c8f64241aed`.

The original key-`28` lease authority was also publicly reproducible: SHA-256
over the UTF-8 lines `LEASE_AUTHORITY`,
`PREVIOUS_RECEIPT=cf3226d57dc49d5f84fed5d8eb79676c2fd215c082de214202b9a368571be5e9`,
`CURRENT_VERSION_KEY=28`, and
`CURRENT_VERSION_DIGEST=05da1df37dc67de435d0954d9b102be45922c6956822643ff1dcc7a892176e26`,
each terminated by one LF byte, produces
`fa41045b844d60c22340a5ed0fd8118cc53c83031490eea755c2cdb05c9ccd71`.

Key `29` was leased exclusively to the final `v0.1.0-rc.1` candidate. It
removes stale source citations and an obsolete reference-miner roadmap
promise, and consensus publication now skips an accepted bundle that no longer
parses — the policy scoring already applied — instead of leaving the round
open. Wire formats, scoring math, and the aggregation of parseable bundles are
unchanged. Its watched-tree digest is
`d3b9126c2bad0045e497e6f5f7362309c004d340f927cc91638d4df84344379b`.
Its public lease authority receipt is SHA-256 over the UTF-8 lines
`LEASE_AUTHORITY`,
`PREVIOUS_RECEIPT=fa41045b844d60c22340a5ed0fd8118cc53c83031490eea755c2cdb05c9ccd71`,
`CURRENT_VERSION_KEY=29`, and
`CURRENT_VERSION_DIGEST=d3b9126c2bad0045e497e6f5f7362309c004d340f927cc91638d4df84344379b`,
each terminated by one LF byte. The resulting receipt is
`c4aa1b087b26039b30524093943467ae5074939aaf35c43c87fcb79ffc66ae13`.

Key `29` is recorded as `activation-0042`. It first appeared on the public
first-parent staging lineage in commit
`c072b9a6dd65327daca85fa152099cc392414cbe`; applying the source-bound receipt
format above produces
`d8bd3956158777b7f4355e9298abe2a7d411ef42914b3d5520fdd4bc0edc5f71`.

Key `30` was leased exclusively to the `v0.1.0-rc.2`/`v0.1.0-rc.3` candidate
line — `v0.1.0-rc.3` changes no watched protocol path, so the digest and
lease receipt carry over unchanged. It budgets
target resolution per validator tick: work exceeding the wall-clock resolution
budget defers to the next tick through the persisted
realized-target/`partially_scored` resumption path, so an archive-heavy 30d
horizon no longer holds a single tick open past the watchdog window. Wire
formats, resolved values, scoring math, and aggregation are unchanged. Its
watched-tree digest is
`3904a799a6560082a05b0ff62274cf4c71547cf1f5dfd0311418d2f4e574ef14`.
Its public lease authority receipt is SHA-256 over the UTF-8 lines
`LEASE_AUTHORITY`,
`PREVIOUS_RECEIPT=c4aa1b087b26039b30524093943467ae5074939aaf35c43c87fcb79ffc66ae13`,
`CURRENT_VERSION_KEY=30`, and
`CURRENT_VERSION_DIGEST=3904a799a6560082a05b0ff62274cf4c71547cf1f5dfd0311418d2f4e574ef14`,
each terminated by one LF byte. The resulting receipt is
`77afcb26d890245818340f23cb191c3192d682664006fd9bf2d9251a7537a304`.
No private ledger value is involved in any lease authority receipt.

Key `30` is recorded as `activation-0043`. It first appeared on the public
first-parent staging lineage in commit
`90c973f7a369746a4b19a8b4eb04fed2d37e4caa`; its source-bound receipt is
`86150d44b3134f1a10fe4a98d4bafda63eb6aa55c9d348ec0284bb83c2d384fc`.

Key `2041` was leased to the SN30 qualification candidate. Signed commit and
reveal requests bind all request fields, and rejected reveal persistence is
bounded by admission while accepted retries remain idempotent. Miners and
validators must upgrade together. The candidate line also carries the
mainnet-launch universe refresh: the Alpha Risk whitelist becomes the
15-netuid tuple in `endure/assessment/subnet_alpha_universe.py`, selected as
the top pools by TAO reserve plus operator picks, including this subnet's own
netuid 30 rated under the same rules. The key was unserved on every network
when the refresh folded in, so the lease re-folded at `2041` with a new
digest instead of burning a key. Its watched-tree digest is
`570989ed4a3e73bc1283e99742c3931712ec0e3c4aebc96a5aebcc1375ea87f7`. Every
re-fold of an unserved lease chains from the last activated record, key
`30`, never from an earlier fold of the same lease. The public lease
authority receipt uses
`PREVIOUS_RECEIPT=77afcb26d890245818340f23cb191c3192d682664006fd9bf2d9251a7537a304`,
`CURRENT_VERSION_KEY=2041`, and
`CURRENT_VERSION_DIGEST=570989ed4a3e73bc1283e99742c3931712ec0e3c4aebc96a5aebcc1375ea87f7`
under the `LEASE_AUTHORITY` format above, producing
`27e8f797e62ce76333067470e18a32bdccdd80a385235b4d700d21513880c2b1`.

The jump from `30` to `2041` deliberately clears the observed SN30 on-chain
minimum of `2040`; intermediate application keys need not be deployed. Stage
the complete release on testnet first, then promote the same source and protocol
key to mainnet after qualification. The candidate opens the mainnet serving
gate behind the explicit `--endure.serving_stage mainnet` acknowledgement.
This lease does not change either chain's configuration, start mainnet
serving on any deployment, or qualify a release by itself. Wallet hotkeys remain distinct
per environment; a protocol version key is not a wallet key.

Key `2041` also excludes retired Alpha Risk coordinates from active scoring and
consensus weights while preserving retired EMA memory and historical round
settlement. Reintroduction resumes preserved scores under the existing
registration rules; validators clear cached scores when no eligible scores remain. See the [universe-change policy](specs/2026-07-20-scoring-fairness-deltas.md#universe-changes)
and [upgrade and rollback guidance](deploy/operator-node.md#rollback).

Key `2041` is recorded as `activation-0044`. It first appeared on the public
first-parent staging lineage in commit
`824f1367f4d23cb4cee6605d53db709bd86bdd23`; its source-bound receipt is
`0df17c6368167b0f8b3f376b2d84e5f9810d89860c67532dfaef348a2559918d`.
The published `v0.1.0` images retain that assignment.

Key `2042` is leased to the SN30 correctness and owner-vote fallback cutover.
It pins admission on served testnet and mainnet to zero additional miner stake,
commit/reveal caps of 10, and a 100-block metagraph/weight-attempt epoch; other
operator values are ignored with a startup warning. Admission and snapshot closure
serialize in SQLite, empty frozen snapshots never backfill during reads, and
commit retries validate the key and window. Storage admission/selection, miner
axon admission (registered hotkey and stake floor, in
[admission.py](../endure/protocol/admission.py)), deregistration confirmation
over `DEREGISTRATION_CONFIRMATION_SYNCS = 2` metagraph resyncs (in
[consensus_policy.py](../endure/protocol/consensus_policy.py), tracked by
[eligibility.py](../endure/scoring/eligibility.py), which also selects each
tick's scoring set of expected miners and archived hotkeys), the complete Decimal
score-to-u16 composition (abstain on no positive score, chain limits, u16
encoding, in [weight_processing.py](../endure/scoring/weight_processing.py)),
emission planning from one chain snapshot and its pre-submission recheck (in
[emission_policy.py](../endure/scoring/emission_policy.py)), Alpha
market-data sampling decisions (canonical sample blocks, timestamp-to-block
boundary searches, the series gap policy, the scoring retry budget, and the
missing-value and gap-versus-outage classification of archive reads, in
[market_sampling.py](../endure/scoring/market_sampling.py), moved unchanged
from `endure/live/alpha_market_data.py`; old-vs-new differentials over 4,500
and 4,000 cases found 0 mismatches), the mainnet/testnet genesis identities,
which schema is served, and the owner-vote fallback policy are
digest-covered. On mainnet
SN30 and Bittensor testnet, one emission-enabled process submits its whole vote
to the UID of the on-chain subnet owner hotkey whenever no score is positive,
and earned weights as soon as any score is positive, without a flag change or
restart; there is no latch. Mainnet additionally pins the genesis, netuid `30`,
and owner hotkey.
Explicitly disabling emission remains a true off switch. Startup teardown and
existing health/log observability are hardened in the same release.
No schema migration is introduced; scoring coefficients and the target universe
are unchanged. This remains one unserved `2042` lease, not another key bump.

Its watched-tree digest is
`224eebd7dfcaa588c0a6aa94116d95a7851e44cb7c3a2e3260046de354f2b4a2`.
The public lease authority receipt uses
`PREVIOUS_RECEIPT=27e8f797e62ce76333067470e18a32bdccdd80a385235b4d700d21513880c2b1`,
`CURRENT_VERSION_KEY=2042`, and
`CURRENT_VERSION_DIGEST=224eebd7dfcaa588c0a6aa94116d95a7851e44cb7c3a2e3260046de354f2b4a2`
under the `LEASE_AUTHORITY` format above, producing
`bf6e2d6b4c21e0b2568db7253ebcfd43c5a8422f2f8dbcf6dfebf4294c4b6714`.

Key `2042` ships as [`v0.1.1`](releases/v0.1.1.md). Miners and validators must
upgrade together; the release does not raise the chain's weight-version floor.
SN30's chain `weights_version` is `2040` and Subtensor accepts a `version_key`
at or above it, so key-`2042` submissions are accepted without a
`weights_version` change. Raising it is a later, deliberate owner decision only
after every permit validator runs `2042`; raising it earlier would reject
validators still on `2040`.
Follow the [coordinated cutover](running_on_mainnet.md#coordinated-cutover) after
qualification and agreement with independently operated validators.

Key `2042` is recorded as `activation-0045`. It first appeared on the public
first-parent staging lineage in commit
`b49daada260514830e58115cfbe46879ca71271c`; its source-bound receipt is
`879daa5ac891ed1b038b99cf77e530fcf52e908dc2ea3ed360208fb8b1270bd2`.
The published `v0.1.1` images retain that assignment.

Key `2043` is leased to the owner burn rate. On served mainnet SN30 and
testnet, a scored weight attempt gives the subnet owner UID the share that its
hotkey publishes as its subnet commitment, `endure.burn_bps=<0..10000>`, read
at the emission snapshot block; miners share the rest by earned weight, and
the owner hotkey and every hotkey of the owner's coldkey, whose incentive the
chain withholds, earn nothing at any rate. A missing or malformed commitment
burns the whole vote and a zero rate pays the earned vector without those
hotkeys, so scored votes on owner-vote networks now require a valid owner (the
pinned SN30 owner on mainnet); an unreadable commitment abstains with
`owner_commitment_unavailable`. The commitment read decision and its binding to
the snapshot owner and block, the record decoding and grammar, the full-burn
default, the chain-withheld set, the blended raw vector, the pre-submission
recheck at every rate (chain limits, withheld UIDs, the owner's u16 share), and
the submission-block owner-state recheck are digest-covered in
[emission_policy.py](../endure/scoring/emission_policy.py); the query itself is
unwatched RPC I/O, and the emission snapshot now also reads the owner coldkey
and per-UID coldkeys. The rule behind `--endure.devnet_owner_vote`, that only an
opted-in development chain runs the testnet owner vote for devnet rehearsals,
is digest-covered in [consensus_policy.py](../endure/protocol/consensus_policy.py);
the startup refusals on live chains and the mock chain are unwatched
configuration and validator startup code. No schema migration is introduced; scoring coefficients,
the target universe and the no-score owner vote are unchanged. Miners and
validators must upgrade together. See the
[owner burn rate](running_on_mainnet.md#owner-burn-rate).

Its watched-tree digest is
`b99135ebe7bde1f22ab7edf33ff581f5cabc2735cde979d22a423b70a6e11cd0`.
The public lease authority receipt uses
`PREVIOUS_RECEIPT=bf6e2d6b4c21e0b2568db7253ebcfd43c5a8422f2f8dbcf6dfebf4294c4b6714`,
`CURRENT_VERSION_KEY=2043`, and
`CURRENT_VERSION_DIGEST=b99135ebe7bde1f22ab7edf33ff581f5cabc2735cde979d22a423b70a6e11cd0`
under the `LEASE_AUTHORITY` format above, producing
`2bf6bae0a796f277f3412af255602a7ffe62fb52595a68f7ec308e6b199cfa56`.
Key `2043` ships as [`v0.1.2`](releases/v0.1.2.md). Miners and validators must
upgrade together; the release does not raise the chain's weight-version floor.
SN30's chain `weights_version` of `2040` accepts key-`2043` submissions
unchanged.

Key `2043` is recorded as `activation-0046`. It first appeared on the public
first-parent staging lineage in commit
`02ab118662e910d14077c8f6cd491fb60d7c2d24`; its source-bound receipt is
`906c7da0c18c7768cfeebdaa566516f60e37ce9dc661d93b3df549bee3522ecf`.
The published `v0.1.2` images retain that assignment.

Key `2044` is leased to identical-forecast pooling: emission weights assign each
member to the oldest group that revealed identical values with it in one of the
newest `POOL_WINDOW_ROUNDS = 5` revealed rounds, a pool weighs what its best
member would alone, and the vote rounds each pool to u16 once, ordering equal
remainders by the hash of the first finalized mainnet block stamped at least
`TIE_SEED_DELAY` after the newest round's reveal close (see
[identical forecasts](mining.md#identical-forecasts-share-one-payout)). The pool
key, window, assignment, membership, tie order and pooled normalization are
digest-covered in [duplicates.py](../endure/scoring/duplicates.py),
[assessment_orchestrator.py](../endure/scoring/assessment_orchestrator.py) and
[weights.py](../endure/scoring/weights.py); the pool rounding in
[emission_policy.py](../endure/scoring/emission_policy.py) and
[weight_processing.py](../endure/scoring/weight_processing.py); the
revealed-round query in [repository.py](../endure/storage/repository.py); the
seed's block, hash and failed-read handling in `chain_tie_seed`, with the
timestamp conversion in [market_sampling.py](../endure/scoring/market_sampling.py);
and which runtimes read live mainnet data in `reads_live_mainnet`
([consensus_policy.py](../endure/protocol/consensus_policy.py)). Only the archive
reads, their retries and their deadline are unwatched I/O. Scores, EMAs,
consensus weighting and the owner burn rate are unchanged, and no schema
migration is introduced.

Its watched-tree digest is
`777d3671ffd72c112fd853dc018c7f38449821da16a9d8539f113b07cc35ed47`.
The public lease authority receipt uses
`PREVIOUS_RECEIPT=2bf6bae0a796f277f3412af255602a7ffe62fb52595a68f7ec308e6b199cfa56`,
`CURRENT_VERSION_KEY=2044`, and
`CURRENT_VERSION_DIGEST=777d3671ffd72c112fd853dc018c7f38449821da16a9d8539f113b07cc35ed47`
under the `LEASE_AUTHORITY` format above, producing
`234fa4a7d49b3ae5ed9e03a1853a299a03d8d89b7ecfce0393b12291f7e8f38a`.
Key `2044` ships as [`v0.1.3`](releases/v0.1.3.md). Miners and validators must
upgrade together; the release does not raise the chain's weight-version floor.
SN30's chain `weights_version` of `2040` accepts key-`2044` submissions
unchanged.

Key `2044` is recorded as `activation-0047`. It first appeared on the public
first-parent staging lineage in commit
`f65d9e0454324670d6d95e1d6fa149b7d784deb3`; its source-bound receipt is
`4c128a8ffdd56ea0512585749fc23e7efb54e2eb1992a499a12d5cec0d0d32da`.
The published `v0.1.3` images retain that assignment.

Key `2045` is leased to archive resilience and the horizon-maturity blend.
Each round's pool tie seed is
stored once read (migration `0016`), so a restarted validator orders ties
without reading the archive; the seed's block and hash are unchanged. While the
archive shows neither newest round's seed, votes take the newest stored seed
and the newest revealed rounds up to its round, the same whether the validator
restarted or not. The timestamp-to-block boundary searches start from a
12-second estimate corrected by one read, then gallop and bisect, returning the
block a bisection from block 0 returns in a few reads instead of about 25. The
seed store, its read before the chain and the window votes take in an outage in
[assessment_orchestrator.py](../endure/scoring/assessment_orchestrator.py) and
[repository.py](../endure/storage/repository.py), and the boundary searches in
[market_sampling.py](../endure/scoring/market_sampling.py), are digest-covered.
The blended score counts each 30d EMA by its maturity and holds back up to 20%
of each pair's 5d score until its 30d record matures, for pay, `/miners` and
consensus weighting alike; see the
[scope](specs/2026-07-06-alpha-risk-v1-scope.md). EMAs and pooling are
unchanged.

Its watched-tree digest is
`933cf2b04ab774e8d8d1a0632790e15bacfd8fe332692fc24d3373eb75473e88`.
The public lease authority receipt uses
`PREVIOUS_RECEIPT=234fa4a7d49b3ae5ed9e03a1853a299a03d8d89b7ecfce0393b12291f7e8f38a`,
`CURRENT_VERSION_KEY=2045`, and
`CURRENT_VERSION_DIGEST=933cf2b04ab774e8d8d1a0632790e15bacfd8fe332692fc24d3373eb75473e88`
under the `LEASE_AUTHORITY` format above, producing
`e8cdf9e89de9b68d1b8bda9686dd1d2fc989af0307136b98a7968f5c71b32be3`.
Key `2045` ships as [`v0.1.4`](releases/v0.1.4.md). Miners and validators must
upgrade together; the release does not raise the chain's weight-version floor.
SN30's chain `weights_version` of `2040` accepts key-`2045` submissions
unchanged.

Key `2045` is recorded as `activation-0048`. It first appeared on the public
first-parent staging lineage in commit
`79177113e9a00cea825eea35de4b79f5b4c43993`; its source-bound receipt is
`e984bb934dce32292e386d7608f7584f6c254699ac232f0e9b2c28f06d8e8b67`.
The published `v0.1.4` images retain that assignment.

Key `2046` is leased to [treasury routing](specs/2026-11-30-treasury-emission-routing.md)
for testnet subnet `504` and mainnet SN30. Its watched-tree digest is
`801aba2a071dd0b54ea65bfce88f0a2f12541e78dca513ca8fedecdb28289ea8`.
The public lease authority uses the following UTF-8 lines, each terminated by
one LF, including the last:

```text
LEASE_AUTHORITY
PREVIOUS_RECEIPT=e8cdf9e89de9b68d1b8bda9686dd1d2fc989af0307136b98a7968f5c71b32be3
CURRENT_VERSION_KEY=2046
CURRENT_VERSION_DIGEST=801aba2a071dd0b54ea65bfce88f0a2f12541e78dca513ca8fedecdb28289ea8
```

SHA-256 yields
`2d843e3816a9072fd2f1d0199aaaf9f5a1703599788dd1f62e6c666a0f5074ad`.
The lease does not activate routing or change the chain's weight-version floor.
Mainnet [`v0.1.5`](releases/v0.1.5.md) and the
[`v0.1.6` staging soak candidate](releases/v0.1.6.md) use this lease.
Follow the [testnet rehearsal](running_on_testnet.md#treasury-routing-rehearsal).
