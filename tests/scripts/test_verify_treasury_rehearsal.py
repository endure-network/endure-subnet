import json
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
from pydantic import JsonValue, ValidationError

from scripts.verify_treasury_rehearsal import EvidenceError, Manifest, verify

ACCOUNT: Final = "0x3ffd20eb97bafd6f5af8d026cd11101f1553fa9cb4b8a37d1721314fbbb48fc5"
CALL_HASH: Final = "0x5f930c75da61bb2e31b5b9426e3a4d8ff9582cade2dc31c6b202e17cecdd97af"
type Record = dict[str, JsonValue]


def _id(byte: int) -> str:
    return "0x" + f"{byte:02x}" * 32


@pytest.fixture
def evidence() -> Record:
    chain: Record = {
        "genesis_hash": _id(255),
        "spec_name": "subtensor",
        "spec_version": 497,
        "netuid": 2,
    }
    position: Record = {"netuid": 2, "hotkey": _id(4), "coldkey": ACCOUNT}
    candidate: Record = {"digest": _id(5), "version_key": 2046}
    legacy: Record = {"digest": _id(6), "version_key": 2045}
    first: Record = {"block": 38, "index": 2}
    second: Record = {"block": 39, "index": 3}
    policy: Record = {"owner_coldkey": _id(7), "legacy_burn_bps": 9800}
    windows: list[JsonValue] = []
    for phase, base, channel, split, credit in (
        ("baseline", 1, "absent", [200, 9800, 0], 0),
        ("route_9800", 8, "active", [200, 0, 9800], 20),
        ("route_8000", 15, "active", [200, 1800, 8000], 13),
        ("post_drain", 32, "revoke", [200, 9800, 0], 0),
    ):
        active = channel == "active"
        block = 28 if phase == "post_drain" else base + 1
        window: Record = {
            "phase": phase,
            "policy": {
                **policy,
                "block": base,
                "channel": channel,
                "reserve_payer": None if channel == "absent" else _id(7),
                "routed_split_bps": [*split] if active else None,
                "recipient": position if active else None,
            },
            "process_instance": "run-1",
            "start_block": base + 3,
            "epoch_block": base + 4,
            "end_block": base + 5,
            "registered_uid_count": 6,
            "applied_split_bps": [*split],
            "rows": [
                {
                    "hotkey": _id(8),
                    "uid": 1,
                    "build": candidate.copy(),
                    "submitted_block": block,
                    "applied_block": block + 1,
                    "raw_stake": 30,
                    "effective_stake": 60,
                    "encoded_buckets_u16": [weight * 6 for weight in split],
                    "treasury_pre_clip": split[2],
                    "treasury_post_clip": split[2] - 100 if active else 0,
                },
                {
                    "hotkey": _id(9),
                    "uid": 2,
                    "build": legacy.copy(),
                    "submitted_block": block,
                    "applied_block": block + 1,
                    "raw_stake": 70,
                    "effective_stake": 40,
                    "encoded_buckets_u16": [1200, 58800, 0],
                    "treasury_pre_clip": 0,
                    "treasury_post_clip": 0,
                },
            ],
            "before": {
                "position": position.copy(),
                "registered_coldkey": ACCOUNT,
                "balance_alpha_rao": {
                    "baseline": 500,
                    "route_9800": 500,
                    "route_8000": 520,
                    "post_drain": 533,
                }[phase],
            },
            "after": {
                "position": position.copy(),
                "registered_coldkey": ACCOUNT,
                "balance_alpha_rao": {
                    "baseline": 500,
                    "route_9800": 500,
                    "route_8000": 520,
                    "post_drain": 533,
                }[phase]
                + credit,
            },
            "gross_credit_alpha_rao": credit,
        }
        windows.append(window)
    return {
        "schema_version": 1,
        "chain": chain,
        "blocks": [
            {
                "height": n,
                "hash": _id(n),
                "hash_at_height": _id(n),
                "chain": chain.copy(),
                "finalized": True,
            }
            for n in range(1, 40)
        ],
        "candidate_build": candidate,
        "legacy_build": legacy,
        "candidate_hotkey": _id(8),
        "position": position,
        "windows": windows,
        "revoke": {
            **policy,
            "block": 24,
            "channel": "revoke",
            "reserve_payer": _id(7),
            "routed_split_bps": None,
            "recipient": None,
        },
        "drain": {
            "last_pre_revoke_reveal_block": 26,
            "rollover_block": 30,
            "pending_pre_revoke_reveals": 0,
        },
        "custody": {
            "signers": [_id(3), _id(1), _id(2)],
            "destination": _id(10),
            "amount_alpha_rao": 100,
            "max_amount_alpha_rao": 200,
            "call_scale_hex": "0x0500",
            "approval": {
                "at": first,
                "account": ACCOUNT,
                "signer": _id(1),
                "call_hash": CALL_HASH,
                "pending_when": first.copy(),
                "pending_call_hash": CALL_HASH,
                "pending_approvals": [_id(1)],
                "executed": False,
                "source_balance_alpha_rao": 533,
                "destination_balance_alpha_rao": 23,
            },
            "execution": {
                "at": second,
                "account": ACCOUNT,
                "signer": _id(2),
                "call_hash": CALL_HASH,
                "approval_timepoint": first.copy(),
                "result": "Ok",
                "pending_cleared": True,
            },
            "transfer": {
                "at": second.copy(),
                "source": ACCOUNT,
                "destination": _id(10),
                "hotkey": _id(4),
                "origin_netuid": 2,
                "destination_netuid": 2,
                "source_before_alpha_rao": 533,
                "source_after_alpha_rao": 433,
                "destination_before_alpha_rao": 23,
                "destination_after_alpha_rao": 122,
            },
        },
    }


def _replace(parent: JsonValue, path: str, replacement: JsonValue) -> None:
    key, _, rest = path.partition(".")
    if isinstance(parent, list):
        if rest:
            _replace(parent[int(key)], rest, replacement)
        else:
            parent[int(key)] = replacement
    elif isinstance(parent, dict):
        if rest:
            _replace(parent[key], rest, replacement)
        else:
            parent[key] = replacement
    else:
        pytest.fail(f"invalid fixture path: {path}")


def test_cli_accepts_mixed_stake_and_preserves_clipping(
    evidence: Record, tmp_path: Path
) -> None:
    manifest_path = tmp_path / "evidence.json"
    manifest_path.write_text(json.dumps(evidence), encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "scripts.verify_treasury_rehearsal",
            str(manifest_path),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )

    _, report = result.stdout.split("\n", 1)
    windows = json.loads(report)
    assert [w["gross_credit_alpha_rao"] for w in windows] == [0, 20, 13, 0]
    routed = windows[1]
    assert routed["candidate"] == {"raw": 30, "effective": 60}
    assert routed["legacy"] == {"raw": 70, "effective": 40}
    assert routed["candidate_raw_share"] == [30, 100]
    assert routed["candidate_effective_share"] == [60, 100]
    assert [
        (row["hotkey"], row["treasury_pre_clip"], row["treasury_post_clip"])
        for row in routed["clipped_rows"]
    ] == [(_id(8), 9800, 9700)]


@pytest.mark.parametrize(
    ("path", "value", "error"),
    [
        ("windows.1.after.balance_alpha_rao", 500, "does not reconcile"),
        ("windows.2.before.registered_coldkey", _id(10), "wrong owned Alpha position"),
        ("windows.2.after.position.netuid", 3, "wrong owned Alpha position"),
        ("windows.2.rows.0.build.version_key", 2044, "unknown row build/version"),
        ("windows.2.rows.1.uid", 1, "duplicate voter"),
        (
            "windows.1.rows.0.encoded_buckets_u16",
            [58800, 0, 1200],
            "rounding tolerance",
        ),
        ("windows.1.rows.0.treasury_post_clip", 9801, "invalid clipping"),
        ("windows.1.phase", "route_8000", "in order"),
        ("windows.2.process_instance", "new-run", "process restarted"),
        ("revoke.channel", "absent", "wrong channel state"),
        ("windows.3.applied_split_bps", [200, 1800, 8000], "wrong prepared split"),
        ("windows.3.rows.0.submitted_block", 25, "stale or out-of-window"),
        ("windows.3.rows.0.applied_block", 31, "not active at rollover"),
        ("drain.last_pre_revoke_reveal_block", 31, "anchors out of order"),
        ("blocks.0.chain.spec_version", 496, "chain/spec/netuid mismatch"),
        ("blocks.0.hash_at_height", _id(100), "hash lookup mismatch"),
        ("blocks.1.height", 1, "strictly increasing"),
        ("blocks.38.height", 40, "missing finalized block pins"),
        ("custody.signers", [_id(1), _id(1), _id(2)], "duplicate configured signer"),
        ("custody.signers", [_id(1), _id(2), _id(10)], "derived account mismatch"),
        ("custody.execution.signer", _id(10), "signer is not a member"),
        ("custody.execution.signer", _id(1), "reused first signer"),
        ("custody.approval.pending_approvals", [_id(2)], "wrong pending approver"),
        ("custody.approval.pending_call_hash", _id(10), "pending call hash mismatch"),
        (
            "custody.execution.approval_timepoint.index",
            0,
            "approval timepoint mismatch",
        ),
        ("custody.max_amount_alpha_rao", 99, "exceeds spend cap"),
        ("custody.transfer.at.index", 2, "transfer receipt does not match"),
        ("custody.transfer.destination", _id(11), "transfer receipt does not match"),
        ("custody.transfer.destination_netuid", 3, "transfer receipt does not match"),
        (
            "custody.approval.source_balance_alpha_rao",
            532,
            "stake changed before execution",
        ),
        ("custody.transfer.source_after_alpha_rao", 500, "Alpha stake debit or credit"),
        (
            "custody.transfer.destination_after_alpha_rao",
            23,
            "Alpha stake debit or credit",
        ),
        ("windows.1.rows.0.treasury_post_clip", 0, "no surviving treasury weight"),
    ],
)
def test_rejects_inconsistent_evidence(
    evidence: Record, path: str, value: JsonValue, error: str
) -> None:
    _replace(evidence, path, value)
    manifest = Manifest.model_validate_json(json.dumps(evidence))

    with pytest.raises(EvidenceError, match=error):
        verify(manifest)


@pytest.mark.parametrize(
    ("index", "credit", "error"),
    [
        (1, 0, "missing positive Alpha credit"),
        (2, 0, "missing positive Alpha credit"),
        (3, 5, "unexpected Alpha credit outside active routing"),
    ],
)
def test_credit_must_match_phase_even_when_balances_reconcile(
    evidence: Record, index: int, credit: int, error: str
) -> None:
    _replace(evidence, f"windows.{index}.gross_credit_alpha_rao", credit)
    start = {1: 500, 2: 520, 3: 533}[index]
    _replace(evidence, f"windows.{index}.after.balance_alpha_rao", start + credit)

    with pytest.raises(EvidenceError, match=error):
        verify(Manifest.model_validate_json(json.dumps(evidence)))


def test_requires_legacy_cohort_even_with_fresh_candidate(evidence: Record) -> None:
    manifest = Manifest.model_validate_json(json.dumps(evidence))
    baseline, *rest = manifest.windows
    baseline = baseline.model_copy(update={"rows": baseline.rows[:1]})

    with pytest.raises(EvidenceError, match="both voting stake cohorts"):
        verify(manifest.model_copy(update={"windows": (baseline, *rest)}))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("blocks.1.finalized", False),
        ("blocks.1.finalized", 1),
        ("custody.approval.executed", True),
        ("custody.execution.result", "Err"),
        ("drain.pending_pre_revoke_reveals", 1),
        ("windows.1.gross_credit_alpha_rao", "20"),
    ],
)
def test_requires_strict_success_observations(
    evidence: Record, path: str, value: JsonValue
) -> None:
    _replace(evidence, path, value)

    with pytest.raises(ValidationError):
        Manifest.model_validate_json(json.dumps(evidence))
