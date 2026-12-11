# Treasury routing for scored votes

> **Status: dormant.** The `2046` candidate reads the channel on testnet `504`
> and mainnet SN30. Neither its lease nor a deployment activates routing; only a
> finalized owner record does.

## Vote allocation

The owner configures earned miner and treasury shares independently in integer
basis points, each from 0 to 10,000, with a combined maximum of 10,000. The
[owner burn](../running_on_mainnet.md#owner-burn-rate) is the remainder. For
example, `200/8000` assigns 2% earned, 18% burn, and 80% treasury. Other valid
targets include `200/9800` and `200/0`. These are validator vote shares, not
percentages of subnet revenue. The earned share uses existing score ratios and
pool rounding, excluding withheld UIDs and the voter (Yuma masks self-weight).
Treasury and burn have no score provenance and are not part of a rounding pool.

The treasury hotkey must resolve to one registered UID in the recorded chain
snapshot and the same UID in the voting metagraph. Its coldkey must match the
authorized coldkey and differ from both the treasury hotkey and the subnet
owner's coldkey. The recipient must not be the owner or a hotkey with a
positive pre-pooling blended score, and it must never have set or committed
weights since it registered, so no voting validator qualifies, including the
voter. A prediction miner cannot qualify by rounding to zero. A UID alone never
authorizes payment.

A validator permit does not disqualify the recipient. Each epoch gives permits
to the top `MaxValidators` UIDs by effective stake, and anyone can stake onto
any hotkey, so the recipient doesn't control its permit. It does control
voting. At the finalized block, each mechanism's `LastUpdate` for the UID must
still equal its `BlockAtRegistration` and its `Weights` row must be empty. The
hotkey must also have no `WeightCommits` or `TimelockedWeightCommits` entry.
Registration sets `LastUpdate` to the registration block. Every later set or
commit (direct, delegated, CR2 or CR4) writes the row or moves `LastUpdate`. A
commit stays queued until it is revealed or expires. If any fact shows a vote,
or the chain can't show all four, the vote uses the legacy split with status
`recipient_ineligible`. Unsupported, undecodable, malformed or oversized
history (more than 100 queued commit epochs, or a commit map that can't be
read to its end) and heights after the finalized block count as a vote; a
failed or throttled history read blocks the vote with
`treasury_config_unavailable` instead. Only finalized state counts, so a
recipient's vote takes effect at the first planned vote after it finalizes.

## Configuration and precedence

Use mechanism 0, candidate channel 228, and one `BigRaw` field of ASCII text:

```text
endure.treasury.v1:<owner-hotkey>:<owner-coldkey>:<earned-bps>:<treasury-bps>:<treasury-hotkey>:<custody-coldkey>
endure.treasury.v1:<owner-hotkey>:<owner-coldkey>:revoke
```

Use `-:-` for the two recipient fields when treasury is zero. Bind both owner
keys so a migrated record cannot authorize a different owner. Verify the SDK's
height lookup matches the finalized hash, then read `ChannelCommitmentOf` and
`ChannelReservePayerOf` under `(mechanism storage index, hotkey, channel)`.
Mechanism 0 makes the index equal to the netuid. Require a payer matching the
current owner coldkey and both payload keys matching the owner at that block.
The planning head must agree; if finality advances past the sampled head,
refresh the plan in the same attempt.

After the existing due, ownership, and score gates, read the legacy plan and
the latest finalized configuration. A valid active record overrides the
legacy split. Missing, revoked, malformed, unsupported, or provably ineligible
records use the legacy plan and report why. An unreadable channel blocks with
`treasury_config_unavailable`. A record written after its finalized snapshot,
or missing chain custody for a positive earned UID at planning or a paid UID
at submission, blocks with `treasury_snapshot_inconsistent`. With no eligible
positive score (including voter-only scores), skip the treasury read
and preserve the legacy vote. If a valid split loses a positive bucket in u16
encoding, use the whole legacy split with status `unencodable`; don't move the
lost weight between buckets. An invalid prepared vector still blocks before
broadcast. Recheck named UIDs, owner identity, and treasury custody at
submission.

An absent or revoked treasury record needs no treasury recipient address.
On a candidate fallback vote, check public custody at planning and submission
for earned recipients that receive nonzero encoded weight. If it is unknown,
skip that attempt with `treasury_snapshot_inconsistent`; the owner policy and
the legacy split do not change.
Finalized edits take effect on the next eligible attempt; an already prepared
vote uses its observed record. Pending commits and reveals are not rewritten.

Candidate `/health` reports `runtime.emission_allocation` for the last prepared
vote. It separates applied targets and encoded u16 totals, names the policy
source and finalized read height, and includes the requested targets on an unencodable
fallback. It clears the old allocation on a refused attempt, failed submission,
or mode change. On an active route, `emission_burn_bps` means burn only:
use `emission_allocation.earned_bps` for the earned share, not its complement.
Neither targets nor encoded units are incentive receipts.

## Operator preview

Run the tool without a wallet. `update` and `revoke` produce unsigned SCALE
call data and never sign or submit it. Pass the public address of the expected
signer, the subnet owner coldkey that owns the registered owner hotkey.
`preflight` and `update` act only on mainnet SN30 under the pinned owner
hotkey, testnet subnet `504`, or an isolated loopback chain; mainnet `revoke`
is scoped to SN30 and its pinned owner. `read` describes finalized policy, not
whether any validator applies it. Check the fee, deposit, and channel burn
before signing; `--max-burn-rao` is a limit, not a quote.

All checks use one finalized head:

- **Deployment:** `preflight` passes only when the channel is absent or
  revoked, so a new deployment votes the legacy split. Any other record,
  including an invalid one, is unexpected: revoke it first.
- **Recipient:** `update` requires an eligible recipient whose custody coldkey
  owns no other registered hotkey on the subnet and is not itself one, so it is
  not also the owner, a validator, or a miner. Its pay must reach the owner
  validator: custody's `AutoStakeDestination` on the subnet is the owner hotkey,
  `CollateralLockShare` is 0, and the treasury hotkey has no `MinerCollateral`
  row. It reports the recipient UID, its permit and own stake, the auto-stake
  destination, registered UIDs, permit slots, and permitted UIDs.
- **Upgrade:** `update` requires `--upgraded-validator` hotkeys holding more
  than Kappa of the active permitted validator stake. Yuma clips each weight to
  the level that more than Kappa of that stake supports, so an under-upgraded
  split pays the treasury nothing and costs the upgraded validators trust. The
  tool reads stake, permits, activity, and Kappa from the chain. Each declared
  validator's upgrade is the operator's claim. Version key `2046` alone does not
  establish it: the earlier testnet-only build submits the same key. Count a
  validator only when its latest weights extrinsic carries key `2046` and it
  runs the approved routing release, shown by its `/health` `content_revision`
  matching `python -m scripts.content_revision` on the approved checkout or by
  its operator confirming the approved image digest.

```bash
python -m scripts.treasury_preview preview --earned-bps 200 --treasury-bps 8000
python -m scripts.treasury_preview read --network test --netuid 504
python -m scripts.treasury_preview preflight --network test --netuid 504
python -m scripts.treasury_preview update --network test --netuid 504 \
  --signer-coldkey "$OWNER_COLDKEY" \
  --earned-bps 200 --treasury-bps 8000 \
  --treasury-hotkey "$TREASURY_HOTKEY" --custody-coldkey "$CUSTODY_COLDKEY" \
  --upgraded-validator "$VALIDATOR_HOTKEY"
python -m scripts.treasury_preview revoke --network test --netuid 504 \
  --signer-coldkey "$OWNER_COLDKEY"
```

## Chain payout and custody

[Subtensor's epoch](https://github.com/RaoFoundation/subtensor/blob/24e1fc7b12ea7ce9d390925dac602ba961997824/pallets/subtensor/src/epoch/run_epoch.rs#L860-L884)
masks self and stale UID weights and clips weights by active validator stake.
[Coinbase distribution](https://github.com/RaoFoundation/subtensor/blob/24e1fc7b12ea7ce9d390925dac602ba961997824/pallets/subtensor/src/coinbase/run_coinbase.rs#L817-L892)
withholds miner incentive sent to the owner hotkey or another registered
hotkey under the subnet owner's coldkey. A qualifying non-owner hotkey earns
miner incentive as subnet Alpha stake under its own coldkey, not liquid TAO.
On spec `499`, collateral capture takes its share first and keeps it on the
hotkey. The rest is staked to the coldkey's `AutoStakeDestination` on that
subnet, or to the hotkey itself if none is set, and emits `AutoStakeAdded`.
Point custody's destination at the owner validator before the first payment.
The treasury's pay then becomes custody stake on the owner validator, adding to
its vote, and the treasury hotkey holds no stake of its own. Keep the
operating hotkey separate from the coldkey that authorizes unstaking and
spending. Registration costs TAO. If treasury funds are needed in liquid TAO,
the custody coldkey authorizes unstaking through the subnet pool; budget for
[transaction and swap fees](https://guides.learnbittensor.org/learn/fees) and
slippage. Confirm custody and spending approvals before funding.

On runtimes with [`MinerBurned` scaling](https://github.com/RaoFoundation/subtensor/commit/5c1b38081b5fba15adb43da283a54aef30ba2a00),
replacing withheld incentive with a credited incentive can reduce `MinerBurned`
and raise the subnet's share of network TAO emissions. This depends on Yuma,
other subnets, and the runtime; unchanged earned vote units do not guarantee
unchanged miner payout amounts. The pinned CI localnet image (`v3.4.4-417`)
predates that metric and does not qualify the TAO effect.

## Activation and rollback gate

`CommitmentOf` has [one slot per subnet and signer](https://github.com/RaoFoundation/subtensor/blob/2d52647c415aa987ab93dbd7de4ddc5eaf7aa083/pallets/commitments/src/lib.rs).
Replacing the exact legacy `endure.burn_bps=9800` string or adding a field would
make key-`2045` validators burn the whole vote. Use a separate channel for any
live design. Mainnet and testnet spec `497` expose `ChannelCommitmentOf` and
[`set_commitment_to`](https://github.com/RaoFoundation/subtensor/blob/24e1fc7b12ea7ce9d390925dac602ba961997824/pallets/commitments/src/lib.rs#L674-L741).
The call authenticates the coldkey that owns the named registered hotkey and
writes separate storage. The referenced runtime writes the payer on each
successful update and can move a channel record and its payer on hotkey swap.
Do not treat the reserve payer alone as new authorization. The call can charge
a transaction fee, reserve a deposit, and require a configured burn. Offline
codec checks don't establish dispatch, payment, or migration behavior; qualify
these on the exact activation runtime, not the older pinned CI image.

The [protocol registry](../protocol_versions.md) binds the `2046` candidate to
a digest covering record authentication and parsing, recipient eligibility,
allocation, prepared-vote rechecks, and deployment policy. The validator and
RPC adapters collect facts and invoke those rules. The lease is not an
activation receipt.

The `2046` candidate enables public channel reads only for served Alpha Risk
in two deployments: the verified testnet genesis with netuid `504` and
`--endure.serving_stage testnet`, and the verified mainnet genesis with netuid
`30`, the pinned owner hotkey, and `--endure.serving_stage mainnet`. One release
artifact serves both. Deploy only after a passing `preflight`. The owner
activates routing separately by finalizing a valid channel record; keep the
legacy commitment intact. A finalized revoke returns the next vote to the
legacy split without a restart. The rehearsal flag cannot enable routing on
either public network.

See the [testnet rehearsal](../running_on_testnet.md#treasury-routing-rehearsal)
and the [custody and rollout notes](../running_on_mainnet.md#treasury-routing-candidate).
