import json

import pytest

from endure.runtime.treasury_config import TreasuryConfigError, TreasuryShares
from scripts.treasury_preview import main


@pytest.mark.parametrize(
    ("earned", "treasury", "burn"),
    [(200, 8_000, 1_800), (200, 9_800, 0), (200, 0, 9_800), (0, 0, 10_000)],
)
def test_offline_preview_reports_three_distinct_targets(
    capsys: pytest.CaptureFixture[str], earned: int, treasury: int, burn: int
) -> None:
    assert (
        main(["preview", "--earned-bps", str(earned), "--treasury-bps", str(treasury)])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        "earned_bps": earned,
        "treasury_bps": treasury,
        "burn_bps": burn,
    }


@pytest.mark.parametrize(
    ("earned", "treasury"),
    [(-1, 0), (0, -1), (10_001, 0), (0, 10_001), (200, 9_801), (True, 0)],
)
def test_invalid_shares_are_rejected_before_use(earned: int, treasury: int) -> None:
    with pytest.raises(TreasuryConfigError):
        TreasuryShares(earned, treasury)
