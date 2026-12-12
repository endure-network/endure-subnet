# Running Endure on Testnet

> **Experimental testnet alpha.** The [`v0.1.5` staging soak candidate](releases/v0.1.5.md) uses key `2046`.
> Upgrade miners and validators together on testnet `504`, starting with legacy voting.
> This is not a mainnet guide. The authoritative source compatibility value is
> [version_contract.py](../endure/protocol/version_contract.py).

Choose your role: [run a miner image](deploy/operator-node.md#run-a-miner) or
[run a validator image](deploy/operator-node.md#run-a-validator). Use a qualified
testnet candidate with `NETUID=504`, `CHAIN=test` and `SERVING_STAGE=testnet`.
The source-install commands below are alternatives; each role runs independently.

## Install safely

```bash
git clone https://github.com/endure-network/endure-subnet.git
cd endure-subnet
make bootstrap
make dev-install
make seeder-install  # installs the hash-locked btcli used below
make verify
```

`make dev-install` runs `uv sync --locked --extra dev` against the checked-in
lockfile. `make bootstrap` installs the pinned uv and Gitleaks tools into a
local user cache, which every Endure locked target verifies before its command.
Do not replace `make bootstrap` or `make dev-install` with `pip install`.

Use only funded **testnet** wallets. Create/register your chosen role's
hotkey with the pinned `.venv-seeder/bin/btcli`; registration, stake, permits,
fees, and the testnet endpoint are chain-controlled and must be checked at execution.
Keep coldkeys and mnemonics off servers. Provision only the required testnet
hotkey plus `coldkeypub.txt` through the documented operator path, and never
copy wallet material into an issue or log.

Endure's current Bittensor testnet netuid is `504`. Substitute wallet names and
hotkeys, then check the prompted fee and chain state before confirming:

```bash
.venv-seeder/bin/btcli subnets register --netuid 504 --wallet-name <wallet-name> \
  --hotkey <your-role-hotkey> --network test
.venv-seeder/bin/btcli stake add --netuid 504 --amount <tao> --wallet-name <wallet-name> \
  --hotkey <your-role-hotkey> --network test
```

The commands apply to your chosen role. A registered miner hotkey needs no
additional stake: on served testnet, as on mainnet, the miner stake floor is the
protocol value `0` and validators ignore any configured floor (see the
[release-pinned consensus policy](running_on_mainnet.md#release-pinned-consensus-policy-key-2042)).

## Run a validator

Start one validator with a registered hotkey, persistent database URL, a
reachable axon address, and `--endure.serving_stage testnet`. Set
`--endure.market_data_endpoint` to a Bittensor **mainnet** archive with 30 days
of history, or keep the default public mainnet archive: testnet validators score
mainnet Alpha data, and the validator refuses to start otherwise. The command
is:

```bash
.venv/bin/python neurons/validator.py --netuid 504 --subtensor.network test \
  --wallet.name <wallet-name> --wallet.hotkey <validator-hotkey> \
  --endure.serving_stage testnet --endure.database_url <persistent-db-url> \
  --endure.market_data_endpoint <mainnet-archive-endpoint> --endure.api_port 8714 \
  --axon.port <axon-port> --axon.external_ip <reachable-ip>
```

Expose the axon as Bittensor requires; expose the read API separately behind
appropriate TLS and rate limits. Confirm `/health` and `/schemas` before
accepting submissions; `/live` is process liveness only and must not replace the
operational `/health` check. Back up and restore-test the persistent database; restart
behavior depends on retained durable state. See [validating](validating.md).

With key `2042`, a served Alpha Risk validator on testnet submits the owner
vote — its whole vote to the UID of the on-chain subnet owner hotkey — whenever
no miner has a positive score, and earned weights as soon as one does. See the
[owner-vote fallback](running_on_mainnet.md#weights-and-abstention).

From key `2043`, those earned weights give the testnet owner UID the
[owner burn rate](running_on_mainnet.md#owner-burn-rate) published by the
testnet subnet owner hotkey, and a missing rate burns the whole vote. Testnet
has no owner-hotkey pin. Hotkeys registered under the owner's coldkey never
earn, because the chain withholds their incentive; register soak miners under
another coldkey to exercise earned weights. Before a soak that needs miners to
receive weight,
publish a rate from the netuid-504 owner hotkey, for example
`python scripts/set_burn_rate.py --network test --netuid 504 --wallet-name <owner-wallet> --wallet-hotkey <owner-hotkey> --publish 9800`.

The soak miners in `deploy/soak-miners` all run the reference forecast, so from
key `2044` they pool and `/miners` reports their shared `pool_size`. See
[identical forecasts](mining.md#identical-forecasts-share-one-payout).

The Endure-operated testnet read API is
`https://api.testnet.endure.network`, signed by validator hotkey
`5E2bM6DXxyraVJCDjWBcixudbzYXToDnNcsDBB4hoJdCuwTi`. This is currently the
only public validator HTTP endpoint. Miner transport still discovers validator
axons from the netuid-504 metagraph; the HTTPS endpoint is for consumers and
operator checks, not commit/reveal delivery.

## Treasury routing rehearsal

Use the [treasury candidate on key `2046`](specs/2026-11-30-treasury-emission-routing.md#activation-and-rollback-gate).
After release approval, promote the qualified revision through the normal
[`develop` to `staging` flow](running_on_staging.md). Use only test accounts.
Do not manually deploy the worktree. The same artifact can later serve mainnet
SN30 only after its own [release decision](running_on_mainnet.md#treasury-routing-candidate).

For an isolated local rehearsal, use a runtime with `ChannelCommitmentOf`,
`ChannelReservePayerOf`, and `Commitments.set_commitment_to`. Add
`--endure.devnet_owner_vote --endure.devnet_treasury_routing` to the candidate
validator on the local endpoint only. The older pinned CI image does not
exercise treasury dispatch. Use real chain commit/reveal where available;
mark direct weights separately and repeat with commit/reveal on testnet.

Before publishing, register a dedicated treasury hotkey under the designated
test custody coldkey, not the subnet owner coldkey, while `CollateralLockShare`
is 0. Never use it for forecasts, validation, delegation or weights: one set or
commit ends its eligibility for that registration. From the custody coldkey,
set its subnet auto-stake destination to the owner validator
(`set_coldkey_auto_stake_hotkey`; btcli `stake set-auto`) before the first
payment. If custody uses a multisig, check its spending quorum separately during
treasury setup. This rehearsal does not require or authorize a transfer.
Use the [unsigned owner tool](specs/2026-11-30-treasury-emission-routing.md#operator-preview)
to read back the owner and channel and prepare each update or revoke. Run its
`preflight` before deploying the candidate, and pass the candidate validator
to each `update` as `--upgraded-validator`. The authorized test owner signs
separately after checking the chain, call, and fee.

1. **Legacy baseline:** run one key `2046` validator with current key `2046`
   miners until it has positive eligible scores. Keep the channel absent or
   revoked and the legacy burn at 9,800 bps. Confirm finalized weights for
   `200/9800/0` in earned/burn/treasury order. Record custody's starting stake
   on the owner validator.
2. **Activate:** finalize `200` earned and `9800` treasury. Record the
   candidate's `200/0/9800` targets, then its finalized row and the
   `AutoStakeAdded` credit to the owner validator. Compare clipping and
   eventual incentives rather than assuming proportional payouts.
3. **Update without restart:** finalize `200` earned and `8000` treasury. On
   the same candidate process, confirm targets `200/1800/8000`, the finalized
   row, and another credit. After the epoch following the first credit, the
   treasury hotkey still holds no stake and no permit.
4. **Outside stake:** from a separate test coldkey, stake a small amount onto
   the treasury hotkey (any amount earns a permit on `504`). After the next
   epoch gives it a permit, confirm the candidate still votes `200/1800/8000`
   and the treasury's pay still lands on the owner validator.
5. **Revoke and drain:** finalize a revoke. Track pending candidate commits
   through reveal or expiry; wait until treasury rows are replaced or no longer
   eligible. Confirm the legacy split and a subsequent finalized epoch without
   a treasury incentive credit. A revoke doesn't reverse a settled payout.

Capture five finalized observation windows from the same validator process;
record the outside `StakeAdded` event before the permitted window, and the
revoke as a separate event before the post-drain window. Pin the
chain genesis, runtime spec, blocks, exact source revision and image digest,
content revision, owner policy, confirmed weight intents, and actual weight
rows with recipient UIDs. Mark direct weights separately from chain
commit/reveal. Record outside validators only if observed, with effective
active stake where available. Do not start a second miner fleet or infer
compatibility or payout behavior from unobserved validators.

Retain finalized incentives, withholding, and custody's stake on the owner
validator at each window's endpoints. For every window, record the treasury's
`AutoStakeAdded` events at its epoch block, an empty list for the baseline and
post-drain windows. Dividends on that stake add to it, so the checker requires
growth of at least the auto-staked pay, and no loss in an unpaid window. Use
`treasury_preview read --at-block <finalized-height> --position-hotkey
<owner-hotkey> --position-coldkey <custody-coldkey>` with the same network and
netuid for balances in integer Alpha rao. At each window's policy block, record
the treasury UID's permit, own stake, `BlockAtRegistration`, per-mechanism
`LastUpdate` and weight-row length, and its queued CR2/CR4 commits. Run the
[staging soak gate](running_on_staging.md#testnet-soak-gate) on the exact
candidate revision. Mock outputs or prepared weights alone don't qualify it.

Run `python -m scripts.verify_treasury_rehearsal --schema` for the evidence
format. From the approved checkout, pass the independently recorded source SHA,
image digest, content revision, and designated public account IDs (32-byte `0x` hex):

```bash
python -m scripts.verify_treasury_rehearsal rehearsal.json \
  --expected-source-sha "$SOURCE_SHA" --expected-image-digest "$IMAGE_DIGEST" \
  --expected-content-revision "$(python -m scripts.content_revision)" \
  --treasury-hotkey "$TREASURY_ACCOUNT_ID" --custody-owner "$CUSTODY_ACCOUNT_ID"
```

Include the complete finalized UID/hotkey snapshot for each measured epoch;
the checker uses its size for the rounding bound and rejects active candidate
self-weight, except an owner-validator candidate's burn on its own UID. Public
testnet validation requires finalized chain commit/reveal (CR4) in every
window. For a local rehearsal, also pass `--local-genesis` with its
independently recorded hash; a pass there does not qualify public testnet.
Keep the finalized RPC records and events for review: the checker validates
recorded values, not chain provenance independently.

## Run a miner

```bash
.venv/bin/python neurons/miner.py --netuid 504 --subtensor.network test \
  --wallet.name <wallet-name> --wallet.hotkey <miner-hotkey> \
  --endure.serving_stage testnet --endure.market_data_endpoint <archive-endpoint> \
  --axon.port <axon-port> --axon.external_ip <reachable-ip>
```

The optional `--endure.min_validator_stake_weight <weight>` gate defaults to
`0` (disabled). It compares Bittensor's metagraph total stake weight (`S`) —
alpha stake plus discounted root TAO stake, not a TAO balance. Set it only when
your routing policy intentionally excludes lower-weight validators; the
Endure-operated soak currently passes `1000` explicitly. A live miner warns at
startup whenever the gate is active.

Wait for metagraph/permit discovery, then verify a commit and a reveal in the
validator API/logs. Preserve miner state across restarts so its nonce survives.
See [mining](mining.md) for the commit/reveal contract and troubleshooting.

## Deployment topology

Use the direct command for your role above or its
[standalone container example](deploy/operator-node.md). Neither path requires
Coolify or running the other role. The root `docker-compose.yml` remains a local reference
topology; it cannot enforce separation between host wallet paths and is not a
supported public deployment boundary. The Endure team operates its own
multi-host soak through Coolify; that provider-specific procedure is documented
separately in [the maintainer runbook](deploy/coolify.md).

The [`staging` contract](running_on_staging.md) describes the release-candidate
branch and environment independently of any deployment provider.

Mainnet serving requires the explicit `--endure.serving_stage mainnet`
acknowledgement on a recognized mainnet endpoint; see
[running_on_mainnet.md](running_on_mainnet.md).
