import json
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
from pydantic import JsonValue, ValidationError
from scalecodec.utils.ss58 import ss58_encode

from endure.protocol.consensus_policy import MAINNET_GENESIS_HASH, TESTNET_GENESIS_HASH
from endure.protocol.version_contract import CURRENT_VERSION_DIGEST
from endure.protocol.weight_intent import (
    WeightIntentPayload,
    canonical_weight_intent_hash,
)
from scripts.verify_treasury_rehearsal import EvidenceError, Expected, Manifest, verify

SOURCE: Final = "ab" * 20
IMAGE: Final = "sha256:" + "cd" * 32
type Record = dict[str, JsonValue]


def _id(byte: int) -> str:
    return "0x" + f"{byte:02x}" * 32


@pytest.fixture
def expected() -> Expected:
    return Expected(
        source_sha=SOURCE,
        image_digest=IMAGE,
        content_revision="cd" * 32,
        treasury_hotkey=_id(4),
        custody_owner=_id(5),
    )


ALPHA: Final = 1_000_000_000
# phase, policy block, channel, split, candidate weights for UIDs 0/2/3/4,
# custody stake on the owner validator before the window, auto-staked pay,
# other growth (dividends), recipient permit and own stake, and the block of
# the candidate's originating submission.
PHASES: Final = (
    (
        "baseline",
        1,
        "absent",
        (200, 9800, 0),
        (65535, 0, 446, 891),
        0,
        0,
        0,
        False,
        0,
        2,
    ),
    (
        "route_9800",
        8,
        "active",
        (200, 0, 9800),
        (0, 65535, 446, 891),
        0,
        20,
        0,
        False,
        0,
        9,
    ),
    (
        "route_8000",
        15,
        "active",
        (200, 1800, 8000),
        (14745, 65535, 546, 1092),
        20,
        13,
        2,
        False,
        0,
        16,
    ),
    (
        "route_permitted",
        22,
        "active",
        (200, 1800, 8000),
        (14745, 65535, 546, 1092),
        35,
        13,
        2,
        True,
        7,
        23,
    ),
    (
        "post_drain",
        36,
        "revoke",
        (200, 9800, 0),
        (65535, 0, 446, 891),
        50,
        0,
        1,
        True,
        7,
        33,
    ),
)


def _evidence(genesis: str, netuid: int, candidate_uid: int = 1) -> Record:
    chain: Record = {
        "genesis_hash": genesis,
        "spec_name": "subtensor",
        "spec_version": 499,
        "netuid": netuid,
    }
    position: Record = {"netuid": netuid, "hotkey": _id(4), "coldkey": _id(5)}
    hotkeys = [_id(i) for i in (7, 8, 4, 9, 10, 11)]
    stake_position: Record = {"netuid": netuid, "hotkey": hotkeys[0], "coldkey": _id(5)}
    owner: Record = {"uid": 0, "hotkey": hotkeys[0]}
    policy: Record = {
        "owner": owner,
        "owner_coldkey": _id(6),
        "legacy_burn_bps": 9800,
        "routed_split_bps": None,
        "recipient": None,
        "reserve_payer": _id(6),
    }
    windows: list[JsonValue] = []
    for (
        phase,
        base,
        channel,
        split,
        weights,
        balance,
        credit,
        other,
        permit,
        stake,
        submitted,
    ) in PHASES:
        active = channel == "active"
        encoded = tuple(
            (uid, w) for uid, w in zip((0, 2, 3, 4), weights, strict=True) if w
        )
        intent = canonical_weight_intent_hash(
            WeightIntentPayload(
                protocol_version_key=2046,
                chain_identity=genesis,
                netuid=netuid,
                validator_uid=candidate_uid,
                validator_hotkey=ss58_encode(hotkeys[candidate_uid][2:], 42),
                targets=tuple(
                    (uid, ss58_encode(hotkeys[uid][2:], 42), w) for uid, w in encoded
                ),
            )
        )
        window: Record = {
            "phase": phase,
            "policy": {
                **policy,
                "block": base,
                "channel": channel,
                "reserve_payer": None if channel == "absent" else _id(6),
                "routed_split_bps": [*split] if active else None,
                "recipient": position.copy() if active else None,
            },
            "start_block": base + 3,
            "epoch_block": base + 4,
            "end_block": base + 5,
            "registered_uid_count": 6,
            "registrations": [
                {"uid": uid, "hotkey": hotkey} for uid, hotkey in enumerate(hotkeys)
            ],
            "treasury_uid": 2,
            "applied_split_bps": [*split],
            "candidate_row": {
                "hotkey": hotkeys[candidate_uid],
                "uid": candidate_uid,
                "process_instance": "run-1",
                "intent_hash": intent,
                "submission": {
                    "mode": "cr4",
                    "block": submitted,
                    "extrinsic_index": 1,
                    "extrinsic_hash": _id(submitted + 100),
                    "hotkey": hotkeys[candidate_uid],
                    "netuid": netuid,
                    "version_key": 2046,
                    "success": True,
                    "reveal": {
                        "block": submitted + 1,
                        "event_index": 2,
                        "hotkey": hotkeys[candidate_uid],
                        "netuid": netuid,
                    },
                },
                "observed_block": base + 4,
                "applied_block": submitted + 1,
                "raw_stake": 30,
                "effective_stake": 60,
                "targets": [{"uid": uid, "weight": w} for uid, w in encoded],
                "treasury_pre_clip": split[2],
                "treasury_post_clip": split[2] - 100 if active else 0,
            },
            "recipient_state": {
                "block": base,
                "uid": 2,
                "validator_permit": permit,
                "stake_alpha_rao": stake * ALPHA,
                "block_at_registration": 0,
                "last_update_blocks": [0],
                "weight_row_entries": [0],
                "queued_commits": 0,
            },
            "before": {
                "block": base + 3,
                "position": stake_position.copy(),
                "registered_coldkey": _id(6),
                "balance_alpha_rao": balance * ALPHA,
            },
            "after": {
                "block": base + 5,
                "position": stake_position.copy(),
                "registered_coldkey": _id(6),
                "balance_alpha_rao": (balance + credit + other) * ALPHA,
            },
            "payout": {
                "block": base + 4,
                "events": [
                    {
                        "block": base + 4,
                        "event_index": 3,
                        "netuid": netuid,
                        "destination": hotkeys[0],
                        "hotkey": _id(4),
                        "owner": _id(5),
                        "incentive_alpha_rao": credit * ALPHA,
                    }
                ]
                if active
                else [],
            },
        }
        windows.append(window)
    return {
        "schema_version": 4,
        "chain": chain,
        "blocks": [
            {
                "height": n,
                "hash": _id(n),
                "hash_at_height": _id(n),
                "chain": chain.copy(),
                "finalized": True,
            }
            for n in range(1, 42)
        ],
        "candidate": {
            "process_instance": "run-1",
            "hotkey": hotkeys[candidate_uid],
            "source_revision": SOURCE,
            "image_digest": IMAGE,
            "content_revision": "cd" * 32,
            "version_key": 2046,
            "protocol_digest": f"0x{CURRENT_VERSION_DIGEST}",
        },
        "position": position,
        "stake_position": stake_position,
        "windows": windows,
        "outside_stake": {
            "block": 21,
            "event_index": 1,
            "coldkey": _id(13),
            "hotkey": _id(4),
            "netuid": netuid,
            "alpha_rao": 7 * ALPHA,
        },
        "revoke": {
            "policy": {**policy, "block": 29, "channel": "revoke"},
            "event_index": 1,
        },
        "drain": {
            "last_pre_revoke_reveal_block": 31,
            "rollover_block": 35,
            "pending_pre_revoke_reveals": 0,
        },
    }


@pytest.fixture
def evidence() -> Record:
    return _evidence(TESTNET_GENESIS_HASH, 504)


def _replace(parent: JsonValue, path: str, replacement: JsonValue) -> None:
    key, _, rest = path.partition(".")
    match parent:
        case list():
            if rest:
                _replace(parent[int(key)], rest, replacement)
            else:
                parent[int(key)] = replacement
        case dict():
            if rest:
                _replace(parent[key], rest, replacement)
            else:
                parent[key] = replacement
        case _:
            pytest.fail(f"invalid fixture path: {path}")


def _parse(evidence: Record) -> Manifest:
    return Manifest.model_validate_json(json.dumps(evidence))


@pytest.mark.parametrize("pinned", [True, False])
def test_cli_checks_candidate_only_and_requires_independent_release_pins(
    evidence: Record,
    expected: Expected,
    tmp_path: Path,
    pinned: bool,
) -> None:
    manifest_path = tmp_path / "evidence.json"
    manifest_path.write_text(json.dumps(evidence), encoding="utf-8")
    pins = [
        "--expected-source-sha",
        expected.source_sha,
        "--expected-image-digest",
        expected.image_digest,
        "--expected-content-revision",
        expected.content_revision,
        "--treasury-hotkey",
        expected.treasury_hotkey,
        "--custody-owner",
        expected.custody_owner,
    ]

    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "scripts.verify_treasury_rehearsal",
            str(manifest_path),
            *(pins if pinned else pins[4:]),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    if not pinned:
        assert result.returncode == 1
        assert "source_sha" in result.stderr and "image_digest" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    caveat, body = result.stdout.split("\n", 1)
    report = json.loads(body)
    assert "Operator-captured" in caveat
    assert report["records_testnet_cr4"] is True
    assert [w["encoded_buckets"] for w in report["windows"]] == [
        [1337, 65535, 0],
        [1337, 0, 65535],
        [1638, 14745, 65535],
        [1638, 14745, 65535],
        [1337, 65535, 0],
    ]
    assert [
        [e["incentive_alpha_rao"] for e in w["payout"]["events"]]
        for w in report["windows"]
    ] == [[], [20 * ALPHA], [13 * ALPHA], [13 * ALPHA], []]
    assert [w["stake_growth_alpha_rao"] for w in report["windows"]] == [
        0,
        20 * ALPHA,
        15 * ALPHA,
        15 * ALPHA,
        ALPHA,
    ]
    assert [w["recipient_permit"] for w in report["windows"]] == [
        False,
        False,
        False,
        True,
        True,
    ]


def test_revoked_baseline_accepts_stale_outside_row_with_wide_earned_aggregate(
    evidence: Record,
    expected: Expected,
) -> None:
    _replace(evidence, "windows.0.policy.channel", "revoke")
    _replace(evidence, "windows.0.policy.reserve_payer", _id(6))
    _replace(
        evidence,
        "windows.0.outside_rows",
        [
            {
                "uid": 5,
                "hotkey": _id(11),
                "last_update_block": 0,
                "version_key": 14,
                "targets": [
                    {"uid": 3, "weight": 65535},
                    {"uid": 4, "weight": 65535},
                    {"uid": 2, "weight": 2},
                ],
            }
        ],
    )

    report = verify(_parse(evidence), expected)

    assert report.windows[0].outside_observed_buckets == ((131070, 0, 2),)
    assert report.records_testnet_cr4


@pytest.mark.parametrize("local", [False, True])
def test_direct_evidence_is_consistent_but_not_qualified_for_shared_testnet(
    expected: Expected,
    *,
    local: bool,
) -> None:
    if local:
        expected = expected.model_copy(update={"local_genesis": _id(250)})
    evidence = _evidence(_id(250), 2) if local else _evidence(TESTNET_GENESIS_HASH, 504)
    _replace(evidence, "windows.0.candidate_row.submission.mode", "direct")
    _replace(evidence, "windows.0.candidate_row.submission.reveal", None)
    _replace(evidence, "windows.0.candidate_row.applied_block", 2)

    if not local:
        with pytest.raises(
            EvidenceError, match="public testnet qualification requires finalized CR4"
        ):
            verify(_parse(evidence), expected)
        return
    report = verify(_parse(evidence), expected)

    assert not report.records_testnet_cr4
    assert report.windows[0].candidate_row.submission.mode == "direct"


@pytest.mark.parametrize(
    ("genesis", "netuid", "local_genesis", "error"),
    [
        (MAINNET_GENESIS_HASH, 504, MAINNET_GENESIS_HASH, "mainnet"),
        (TESTNET_GENESIS_HASH, 2, None, "netuid 504"),
        (TESTNET_GENESIS_HASH, 504, TESTNET_GENESIS_HASH, "isolated local"),
        (_id(250), 504, None, "recognized public testnet"),
        (_id(250), 2, _id(251), "isolated local"),
    ],
)
def test_rejects_wrong_chain_even_with_consistent_pins(
    expected: Expected,
    genesis: str,
    netuid: int,
    local_genesis: str | None,
    error: str,
) -> None:
    with pytest.raises(EvidenceError, match=error):
        verify(
            _parse(_evidence(genesis, netuid)),
            expected.model_copy(update={"local_genesis": local_genesis}),
        )


@pytest.mark.parametrize(
    ("path", "value", "error"),
    [
        ("candidate.source_revision", "ac" * 20, "source revision mismatch"),
        ("candidate.image_digest", "sha256:" + "ef" * 32, "image digest mismatch"),
        ("candidate.content_revision", "ef" * 32, "content revision mismatch"),
        ("candidate.version_key", 2045, "protocol contract"),
        ("candidate.protocol_digest", _id(12), "protocol contract"),
        ("position.hotkey", _id(12), "designated treasury hotkey"),
        ("position.coldkey", _id(12), "designated treasury hotkey"),
        ("stake_position.hotkey", _id(12), "owner validator"),
        ("stake_position.coldkey", _id(12), "owner validator"),
        ("windows.2.before.registered_coldkey", _id(5), "owner-validator stake"),
        ("windows.2.before.position.hotkey", _id(4), "owner-validator stake"),
        ("windows.2.after.block", 19, "endpoint block"),
        ("windows.1.after.balance_alpha_rao", 19 * ALPHA, "grew less than"),
        ("windows.4.after.balance_alpha_rao", 49 * ALPHA, "grew less than"),
        ("windows.0.payout.block", 4, "payout not observed"),
        ("windows.2.payout.block", 18, "payout not observed"),
        ("windows.4.payout.block", 41, "payout not observed"),
        ("windows.2.payout.events.0.block", 18, "pay to the owner validator"),
        (
            "windows.2.payout.events.0.destination",
            _id(9),
            "pay to the owner validator",
        ),
        ("windows.2.payout.events.0.hotkey", _id(9), "pay to the owner validator"),
        ("windows.2.payout.events.0.owner", _id(6), "pay to the owner validator"),
        ("windows.2.payout.events.0.netuid", 3, "pay to the owner validator"),
        ("windows.2.recipient_state.block", 16, "not read at the policy block"),
        ("windows.2.recipient_state.uid", 3, "not read at the policy block"),
        ("windows.2.recipient_state.last_update_blocks", [16], "set or committed"),
        ("windows.3.recipient_state.last_update_blocks", [0, 9], "set or committed"),
        ("windows.3.recipient_state.weight_row_entries", [3], "set or committed"),
        ("windows.4.recipient_state.queued_commits", 1, "set or committed"),
        ("windows.0.recipient_state.weight_row_entries", [0, 0], "set or committed"),
        ("windows.1.recipient_state.stake_alpha_rao", 1, "keep the treasury hotkey"),
        ("windows.2.recipient_state.validator_permit", True, "keep the treasury"),
        ("windows.3.recipient_state.validator_permit", False, "give the treasury"),
        ("windows.3.recipient_state.stake_alpha_rao", 0, "give the treasury"),
        ("outside_stake.coldkey", _id(5), "another coldkey"),
        ("outside_stake.coldkey", _id(6), "another coldkey"),
        ("outside_stake.hotkey", _id(9), "another coldkey"),
        ("outside_stake.block", 20, "anchors out of order"),
        ("outside_stake.block", 22, "anchors out of order"),
        ("windows.1.policy.recipient.hotkey", _id(12), "recipient mismatch"),
        ("windows.2.treasury_uid", 3, "owner or treasury UID/hotkey mismatch"),
        (
            "windows.2.registrations.0.hotkey",
            _id(12),
            "owner or treasury UID/hotkey mismatch",
        ),
        ("windows.2.registrations.5.uid", 6, "registration UID out of range"),
        (
            "windows.2.registered_uid_count",
            65536,
            "incomplete finalized registration snapshot",
        ),
        (
            "windows.1.candidate_row.targets.1.uid",
            1,
            "active candidate row contains self-weight",
        ),
        ("windows.2.candidate_row.targets.2.uid", 2, "duplicate target UID"),
        ("windows.2.candidate_row.targets.2.uid", 6, "target UID missing"),
        ("windows.1.candidate_row.targets.0.weight", 65534, "not max-scaled"),
        ("windows.0.candidate_row.targets.1.weight", 455, "rounding tolerance"),
        ("windows.1.candidate_row.targets.1.weight", 500, "rounding tolerance"),
        ("windows.2.candidate_row.targets.2.weight", 600, "rounding tolerance"),
        ("windows.4.candidate_row.targets.1.weight", 455, "rounding tolerance"),
        ("windows.1.candidate_row.targets.1.weight", 447, "confirmed intent hash"),
        (
            "windows.1.candidate_row.treasury_post_clip",
            9801,
            "invalid candidate clipping",
        ),
        (
            "windows.1.candidate_row.treasury_post_clip",
            0,
            "no surviving candidate treasury weight",
        ),
        (
            "windows.1.phase",
            "route_8000",
            "route_8000, route_permitted, post_drain in order",
        ),
        ("windows.2.candidate_row.process_instance", "new-run", "process instance"),
        ("windows.2.candidate_row.submission.version_key", 2045, "submission identity"),
        ("windows.2.candidate_row.submission.hotkey", _id(12), "submission identity"),
        ("windows.2.candidate_row.submission.reveal", None, "finalized CR4 reveal"),
        ("windows.2.candidate_row.submission.reveal.block", 18, "finalized CR4 reveal"),
        (
            "windows.2.candidate_row.submission.reveal.hotkey",
            _id(12),
            "finalized CR4 reveal",
        ),
        ("windows.2.candidate_row.submission.mode", "direct", "direct submission"),
        ("windows.2.candidate_row.observed_block", 18, "out-of-window"),
        ("revoke.policy.channel", "absent", "wrong channel state"),
        ("windows.4.applied_split_bps", [200, 1800, 8000], "wrong prepared split"),
        ("windows.3.applied_split_bps", [200, 0, 9800], "wrong prepared split"),
        ("windows.4.candidate_row.submission.block", 30, "stale or out-of-window"),
        ("windows.4.candidate_row.applied_block", 36, "not active at rollover"),
        ("drain.last_pre_revoke_reveal_block", 36, "anchors out of order"),
        ("blocks.0.chain.spec_version", 496, "chain/spec/netuid mismatch"),
        ("blocks.0.hash_at_height", _id(100), "hash lookup mismatch"),
        ("blocks.1.height", 1, "strictly increasing"),
        ("blocks.40.height", 45, "missing finalized block pins"),
    ],
)
def test_rejects_inconsistent_evidence(
    evidence: Record,
    expected: Expected,
    path: str,
    value: JsonValue,
    error: str,
) -> None:
    _replace(evidence, path, value)

    with pytest.raises(EvidenceError, match=error):
        verify(_parse(evidence), expected)


def test_owner_validator_candidate_burns_through_its_own_uid(
    expected: Expected,
) -> None:
    report = verify(_parse(_evidence(TESTNET_GENESIS_HASH, 504, 0)), expected)

    assert {w.candidate_row.uid for w in report.windows} == {0}
    # route_8000 and route_permitted weight the candidate's own UID as burn.
    assert [w.encoded_buckets for w in report.windows] == [
        (1337, 65535, 0),
        (1337, 0, 65535),
        (1638, 14745, 65535),
        (1638, 14745, 65535),
        (1337, 65535, 0),
    ]


@pytest.mark.parametrize(
    ("candidate_uid", "path"),
    [
        # route_9800 burns nothing: the owner validator's own UID gets no weight.
        pytest.param(0, "windows.1.candidate_row.targets.1.uid", id="owner-route-9800"),
        # Any other candidate's weight on its own UID is self-weight.
        pytest.param(1, "windows.2.candidate_row.targets.2.uid", id="route-8000"),
        pytest.param(1, "windows.3.candidate_row.targets.2.uid", id="route-permitted"),
    ],
)
def test_rejects_active_self_weight_except_the_owner_validators_burn(
    expected: Expected, candidate_uid: int, path: str
) -> None:
    evidence = _evidence(TESTNET_GENESIS_HASH, 504, candidate_uid)
    _replace(evidence, path, candidate_uid)

    with pytest.raises(
        EvidenceError, match="active candidate row contains self-weight"
    ):
        verify(_parse(evidence), expected)


@pytest.mark.parametrize(
    ("index", "error"),
    [
        (1, "missing AutoStakeAdded"),
        (3, "missing AutoStakeAdded"),
        (0, "paid while not routed"),
        (4, "paid while not routed"),
    ],
)
def test_payout_must_match_phase_even_when_balances_grow(
    evidence: Record, expected: Expected, index: int, error: str
) -> None:
    events: JsonValue = []
    if index in (0, 4):
        windows = evidence["windows"]
        assert isinstance(windows, list) and isinstance(windows[2], dict)
        payout = windows[2]["payout"]
        assert isinstance(payout, dict)
        events = payout["events"]
    _replace(evidence, f"windows.{index}.payout.events", events)

    with pytest.raises(EvidenceError, match=error):
        verify(_parse(evidence), expected)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("blocks.1.finalized", False),
        ("blocks.1.finalized", 1),
        ("windows.1.candidate_row.submission.success", False),
        ("windows.1.candidate_row.targets.0.weight", 65536),
        ("windows.1.candidate_row.targets.0.weight", "65535"),
        ("windows.1.candidate_row.targets.0.uid", 65536),
        ("drain.pending_pre_revoke_reveals", 1),
        ("windows.1.payout.events.0.incentive_alpha_rao", "20"),
        ("windows.1.payout.events.0.incentive_alpha_rao", 0),
        ("windows.0.payout", None),
        ("windows.0.payout.events", None),
        ("windows.3.recipient_state.validator_permit", 1),
        ("windows.3.recipient_state.last_update_blocks", []),
        ("outside_stake.alpha_rao", 0),
        ("schema_version", 2),
        ("schema_version", 3),
    ],
)
def test_rejects_invalid_wire_values(
    evidence: Record, path: str, value: JsonValue
) -> None:
    _replace(evidence, path, value)

    with pytest.raises(ValidationError):
        _parse(evidence)


@pytest.mark.parametrize("index", [0, 4])
def test_unpaid_window_must_record_its_payout_scan(
    evidence: Record, index: int
) -> None:
    windows = evidence["windows"]
    assert isinstance(windows, list) and isinstance(windows[index], dict)
    del windows[index]["payout"]

    with pytest.raises(ValidationError, match=rf"windows\.{index}\.payout"):
        _parse(evidence)


def test_payout_scan_records_at_most_one_treasury_event(evidence: Record) -> None:
    windows = evidence["windows"]
    assert isinstance(windows, list) and isinstance(windows[1], dict)
    payout = windows[1]["payout"]
    assert isinstance(payout, dict) and isinstance(payout["events"], list)
    payout["events"] = [*payout["events"], *payout["events"]]

    with pytest.raises(ValidationError, match="at most 1"):
        _parse(evidence)


@pytest.mark.parametrize("index", [0, 4])
def test_unpaid_window_allows_dividends_but_no_stake_loss(
    evidence: Record, expected: Expected, index: int
) -> None:
    _replace(evidence, f"windows.{index}.before.balance_alpha_rao", 5 * ALPHA)
    _replace(evidence, f"windows.{index}.after.balance_alpha_rao", 8 * ALPHA)

    report = verify(_parse(evidence), expected)

    assert report.windows[index].payout.events == ()
    assert report.windows[index].stake_growth_alpha_rao == 3 * ALPHA

    # The auto-stake rounding allowance covers pay only, not a 1-rao loss.
    _replace(evidence, f"windows.{index}.after.balance_alpha_rao", 5 * ALPHA - 1)
    with pytest.raises(EvidenceError, match="grew less than"):
        verify(_parse(evidence), expected)


def test_rejects_a_recipient_registered_after_the_policy_block(
    evidence: Record, expected: Expected
) -> None:
    # Registration writes LastUpdate, so both read one block past the policy.
    _replace(evidence, "windows.2.recipient_state.block_at_registration", 16)
    _replace(evidence, "windows.2.recipient_state.last_update_blocks", [16])

    with pytest.raises(EvidenceError, match="registered after the policy block"):
        verify(_parse(evidence), expected)
