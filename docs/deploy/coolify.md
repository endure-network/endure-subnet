# Endure team Coolify deployment — Alpha Risk testnet

> **Experimental testnet topology only.** Mainnet deployments use the
> digest-pinned operator path with `:prod` images. The [`v0.1.5` staging candidate](../releases/v0.1.5.md)
> starts on key `2046` with legacy voting.

This is the Endure team's current staging implementation, not the default
deployment guide for public miners or validators. Public operators should start
with the [testnet runbook](../running_on_testnet.md) or the
[digest-pinned single-host guide](operator-node.md).

The supported soak topology runs the validator and miners as separate Coolify
applications. The validator needs durable database storage and independent
backups; every miner needs durable commit/reveal state. Do not publish endpoint
credentials, wallet contents, backup locations, or host details.

Use the repository's three deployment files:

- `deploy/soak/docker-compose.yaml` — validator and read API.
- `deploy/soak-miners/docker-compose.yaml` — five reference miners on their own
  host, built from the checkout.
- `deploy/soak-miners/docker-compose.shared-host.yaml` — miners 2 to 5 beside a
  validator, from a published image. See
  [miners beside a validator](#miners-beside-a-validator).

The root `docker-compose.yml` is a local reference topology, not a supported
public deployment boundary. The files under `deploy/soak/` implement the
team-operated Coolify soak and its documented testnet-only wallet bootstrap.

## Network and ports

- Publish axon ports `8091`–`8096` (`8095`–`8098` for the shared-host miners)
  directly on stable public IP addresses and set `EXTERNAL_IP` to the relevant
  host address. Bittensor advertises an IP and port on-chain; do not place axons
  behind an HTTP reverse proxy.
- Route validator port `8714` through Coolify's private Compose network, TLS,
  and rate limiting. The soak compose file does not publish that port on the
  host, so the proxy is the only external path. The container healthcheck uses
  `/live` for process liveness; monitor `/health` separately for operational
  readiness.
- Prefer separate hosts for the validator and the miners: that avoids local
  public-IP hairpin failures and separates their archive-node request budgets.
  On one host, run the miners only from the shared-host file.

## Required configuration

Every application requires:

- `NETUID` — the registered testnet subnet identifier.
- `EXTERNAL_IP` — the public address advertised by that host's axons.
- `WALLETS_TAR_B64` — a base64-encoded, uncompressed tar containing only the
  testnet wallet's `coldkeypub.txt` and required hotkey files.

Optional settings are `CHAIN` (default `test`) and `MARKET_DATA_ENDPOINT`.
The miner stake floor, per-round commit/reveal caps and epoch length are
protocol values on served testnet and mainnet; `MIN_MINER_STAKE` and
`EPOCH_LENGTH` are no longer read and can be deleted. A credential-bearing RPC
URL must be stored as a Coolify secret and must use a host accepted by the
runtime serving-stage guard.

The compose files derive the `ENDURE_SOURCE_REVISION` and
`ENDURE_IMAGE_VERSION` build arguments from Coolify's predefined
`SOURCE_COMMIT` variable — the commit Coolify actually checked out — so an
auto-deploy of a new branch tip cannot build new code under a stale label.
`SOURCE_COMMIT` is required by the two files that build. Outside Coolify,
export `SOURCE_COMMIT=$(git rev-parse HEAD)` before building; without it those
files render the identity pair `unknown`/`sha-unknown`, which the image's
release-identity check refuses. The former `ENDURE_SOURCE_REVISION` /
`ENDURE_IMAGE_VERSION` manual fallback and the implicit `dev`-image default are
no longer read by these compose files — Coolify's compose parser only supports
single-level `${VAR:-default}` interpolation, so the identity must come from
exactly one variable.

### Testnet wallet exception

`WALLETS_TAR_B64` is a deliberate exception for this team-operated testnet
soak. The one-shot initializer rejects any archive containing a file named
`coldkey`, then extracts the hotkeys into a named volume (a host folder in the
shared-host file) mounted read-only by the neurons. Privileged host and
container administrators can inspect runtime environment values, so treat the
included hotkeys as testnet-only credentials.

Never use this mechanism for a coldkey, mnemonic, mainnet hotkey, third-party
operator deployment, or public support report. Rotate a hotkey if the Coolify
secret, host, logs, or deployment metadata may have been exposed.

Build the payload on the operator machine, selecting only the testnet wallet
paths required by the deployment:

```bash
cd ~/.bittensor/wallets
tar -cf - <wallet>/coldkeypub.txt <wallet>/hotkeys | base64
```

### Soak miners under their own coldkey

Register the five reference miners under a testnet coldkey that does not own
the subnet. Subtensor withholds the incentive of every hotkey of the owner's
coldkey, and from key `2043` validators give those hotkeys no weight at any
burn rate, so soak miners under the owner coldkey never exercise the earned
share. On the operator machine:

```bash
btcli wallet new-coldkey --wallet-name endure-soak
for n in 1 2 3 4 5; do
  btcli wallet new-hotkey --wallet-name endure-soak --hotkey "miner-$n"
done
btcli wallet transfer --wallet-name <owner-wallet> --network test \
  --destination <endure-soak coldkey address> --amount 0.05
for n in 1 2 3 4 5; do
  btcli subnets register --netuid 504 --network test \
    --wallet-name endure-soak --hotkey "miner-$n"
done
```

Netuid 504 accepts one registration per block, and its burn (currently
τ0.0005) can rise between registrations, which the transfer leaves room for.
Rebuild `WALLETS_TAR_B64` from `endure-soak/coldkeypub.txt` and
`endure-soak/hotkeys`, set `MINER1_WALLET` through `MINER5_WALLET` to
`endure-soak` on the miner application (the hotkey names stay `miner-1`
through `miner-5`), and redeploy it. The old hotkeys keep their UIDs and earn
nothing either way.

### Miners beside a validator

Use `docker-compose.shared-host.yaml` when the miners must share a host with a
validator. It pulls a published image instead of building, and caps each miner
at 3 GiB of memory without swap, one CPU and 256 processes or threads: leave
12 GiB and four CPUs free for the four miners. Besides the variables above it
requires:

- `MINER_IMAGE` — the published miner image for the validator's release, pinned
  by digest: `ghcr.io/endure-network/endure-subnet-miner@sha256:<digest>`.
- `VALIDATOR_AXON_OVERRIDES` — the local validator's route,
  `<validator hotkey>=host.docker.internal:8091`. The host firewall must let
  containers reach that port. Other validators are still reached at their
  on-chain address.
- `SOAK_MINERS_ROOT` — an absolute host folder for the wallets and miner state.
  Create it first; a missing folder fails the deployment:

  ```bash
  sudo install -d -m 0700 <root> <root>/wallets <root>/miner-{2,3,4,5}-state
  ```

- `MINERS_START_APPROVED` — the start gate for all four miners. Unless it is
  exactly `1`, the wallet initializer fails and no miner starts. Keep it at `1`
  while the miners should run: a Coolify redeploy removes the running containers
  first, so with the gate closed all four stay down.

The initializer writes only `coldkeypub.txt` and the hotkeys of miners 2 to 5,
and fails if one is missing from the bundle. If the wallet is not named
`endure-testnet`, set `MINER2_WALLET` through `MINER5_WALLET`.

### Moving miners between hosts

Never run two copies of one hotkey: they overwrite each other's axon and submit
conflicting commits. The shared-host file starts miners 2 to 5 together, so move
all four at once.

1. Wait until all four miners have revealed for the current round, and finish
   before the next commit window opens
   ([round windows](../mining.md#commit-reveal-and-scoring)).
2. Stop all four old copies and make sure nothing restarts them. Redeploying the
   five-miner application starts all five again.
3. Set `MINERS_START_APPROVED=1` on the new host and deploy. This starts miners
   2 to 5.
4. Check that each miner's axon advertises the new address and that its next
   commit is accepted.

## Durable state

| Mount | Purpose |
| --- | --- |
| Validator `/data` | SQLite database in the `validator-data` named volume. |
| Validator `/data/backups` | Host-backed SQLite snapshots, independent from the primary volume. |
| Miner `/root/.bittensor/miners` | Nonce and round state required for restart-safe reveals. |
| Neuron `/root/.bittensor/wallets` | Hotkey-only wallet files, mounted read-only. |

The shared-host file keeps both miner mounts in host folders under
`SOAK_MINERS_ROOT`; the other files use named volumes.

Disable automatic pruning of unused volumes on every stateful host. A named
volume can become temporarily unreferenced during deployment and is not a
backup boundary. Provision the validator backup directory before deployment:

```bash
sudo install -d -o root -g root -m 0700 /var/lib/endure-soak/backups
```

Schedule a daily SQLite online backup from
`/data/validator-live.db` to `/data/backups`, retain a documented recovery
window, and copy snapshots off-host when possible. Restore drills must stop the
validator, restore a copy without stale `-wal` or `-shm` files, run
`PRAGMA integrity_check`, restart, and verify `/health` plus recent round data.

Do not use `alembic downgrade` for rollback. Apply migrations forward and keep
a restorable pre-deploy database snapshot.

## Runtime behavior

The active schema defaults to `risk.v1.subnet_alpha`. Alpha Risk miners use
`RiskBaselineAssembler` and the configured archive endpoint; do not pass legacy
fixture, strategy, or validator-API options.

Every registered miner hotkey is admitted: the stake floor is the protocol
value `0`, the same on testnet and mainnet.

The validator read API must expose:

- `/live` for process liveness.
- `/health` for operational readiness.
- `/schemas` for the served schema contract.
- `/risk/v1/subnets` for the signed Alpha Risk feed.

## Deploy and verify

1. Pause automatic deployment for both Coolify applications so a branch update
   cannot restart validator and miners independently.
2. Record both deployment revisions and take a fresh validator snapshot.
3. Render the exact compose configuration without printing secret values.
4. Deploy the validator first; verify its axon advertisement, `/live`,
   `/health`, and `/schemas`.
5. Deploy the miners from the same source revision and preserve their state volumes.
6. Observe one accepted commit/reveal lifecycle and the next confirmed
   chain-side weight emission.
7. For a protocol-key change, redeploy validator and miners together using the
   same image revision.

Coolify compose deployments stop and recreate containers rather than providing
a rolling update. Record the prior deployment identifier before each change.
If rollback is required, restore that revision through the dashboard, restore
the database only when necessary, and repeat the health, round, and weight
checks above.

Any schema migration is such a necessary case: an image cannot start against
a database stamped past the newest migration it knows. A rollback across a
migration must stop both applications and restore the verified pre-upgrade
snapshot before the old validator starts. Never use `alembic downgrade`, which
for `0014_drop_kre_tables` recreates empty legacy table shapes but cannot
restore the deleted KRE rows.

The protocol key comes from
[`version_contract.py`](../../endure/protocol/version_contract.py), not this
runbook. See the [testnet guide](../running_on_testnet.md) for registration and
direct-process commands.
