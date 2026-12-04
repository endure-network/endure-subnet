# Running Endure on Testnet

> **Experimental testnet alpha.** `v0.1.4` uses protocol key `2045`; superseded
> `v0.1.3` images use key `2044`, and miners and validators upgrade together.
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
Do not manually deploy the worktree or promote this testnet candidate to
mainnet.

For an isolated local rehearsal, use a runtime with `ChannelCommitmentOf`,
`ChannelReservePayerOf`, and `Commitments.set_commitment_to`. Add
`--endure.devnet_owner_vote --endure.devnet_treasury_routing` to the candidate
validator on the local endpoint only. The older pinned CI image does not
exercise treasury dispatch. Use real chain commit/reveal where available;
mark direct weights separately and repeat with commit/reveal on testnet.

Before publishing, register a dedicated treasury hotkey owned by a test
2-of-3 multisig, not by the subnet owner and not used for forecasts, validation,
or delegation. Verify the registration and stake tuple on the target subnet,
and check that collateral locks and auto-staking won't obscure the credit.
Use the [unsigned owner tool](specs/2026-11-30-treasury-emission-routing.md#operator-preview)
to read back the owner and channel and prepare each update or revoke. The
authorized test owner signs separately after checking the chain, call, and fee.

1. **Legacy baseline:** start the candidate and a legacy validator on separate
   hotkeys with positive eligible scores. Keep the channel absent or revoked
   and the legacy burn at 9,800 bps. Confirm both vote `200/9800/0` in
   earned/burn/treasury order, and record the multisig's starting Alpha stake.
2. **Activate:** finalize `200` earned and `9800` treasury. Record the
   candidate's `200/0/9800` targets, then its finalized row and the treasury
   credit. Keep observing the legacy row. Compare clipping and eventual
   incentives rather than assuming proportional payouts. If running a
   sub-threshold cohort, capture that diagnostic window separately from the
   credit window; zero treasury credit can be expected below the threshold.
3. **Update without restart:** finalize `200` earned and `8000` treasury. On
   the same candidate process, confirm targets `200/1800/8000`, the finalized
   row, and another treasury stake credit.
4. **Revoke and drain:** finalize a revoke. Track pending candidate commits
   through reveal or expiry; wait until treasury rows are replaced or no longer
   eligible. Confirm the legacy split and a subsequent finalized epoch without
   a treasury incentive credit. A revoke doesn't reverse a settled payout.
5. **Verify custody:** in a separate window from the emission measurements,
   approve a small test transfer of unlocked Alpha stake. After signer one,
   record the pending call hash and timepoint and verify that no transfer
   executed. Have a different member approve that call, then verify the
   successful inner dispatch and the stake debit and destination credit. Use
   same-subnet `transfer_stake`, not a liquid TAO transfer: the `StakeTransferred`
   event amount is TAO, so read the Alpha amounts from the two positions.

For each checkpoint record the chain genesis, runtime spec, finalized block
hash and height, revision, owner record, validator process identity, and
confirmed weight intents. For each measured epoch retain candidate and legacy
weight rows with their UID identities, update heights, and effective active
stake. Use the runtime's stake threshold, permit and activity masks at the
epoch, not node count or free TAO. Retain the finalized incentives,
withholding, and the balance delta for the exact `(netuid, treasury hotkey,
multisig coldkey)` position. Exclude unrelated stake changes from credit
windows. Use `treasury_preview read --at-block <finalized-height>
--position-hotkey <hotkey> --position-coldkey <multisig>` with the same network
and netuid for before/after stake in integer Alpha rao. Run the separate
[staging soak gate](running_on_staging.md#testnet-soak-gate)
on the exact candidate revision. Mock outputs or prepared weights alone don't
qualify the release.

Run `python -m scripts.verify_treasury_rehearsal --schema` for the evidence
format and `python -m scripts.verify_treasury_rehearsal rehearsal.json` to
check it. Keep the underlying finalized RPC records and events for review:
the checker validates their recorded values, not chain provenance independently.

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
