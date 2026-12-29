"""The soak-miner compose file for a host that also runs a validator."""

import base64
import io
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SHARED_HOST_COMPOSE = "deploy/soak-miners/docker-compose.shared-host.yaml"
SEPARATE_HOST_COMPOSE = "deploy/soak-miners/docker-compose.yaml"
MINER_PORTS = {"miner-2": 8095, "miner-3": 8096, "miner-4": 8097, "miner-5": 8098}
OVERRIDE_FLAG = "--endure.validator_axon_overrides"
WALLET = "endure-testnet"
SECRET = "throwaway-fake-key"
BUNDLE = {
    f"{WALLET}/coldkeypub.txt": f"{SECRET}-coldkeypub",
    **{f"{WALLET}/hotkeys/miner-{n}": f"{SECRET}-{n}" for n in range(1, 6)},
}
EXPECTED_FILES = {
    name: content for name, content in BUNDLE.items() if not name.endswith("/miner-1")
}


def _services(relative_path: str = SHARED_HOST_COMPOSE) -> dict[str, dict]:
    return yaml.safe_load((ROOT / relative_path).read_text())["services"]


def _flags(service: dict) -> dict[str, str]:
    command = service["command"]
    assert command[-1] == "--logging.info"
    return dict(zip(command[:-1:2], command[1:-1:2], strict=True))


def test_runs_only_miners_two_to_five() -> None:
    assert set(_services()) == {"wallet-init", *MINER_PORTS}


def test_miner_image_is_required_and_nothing_is_built() -> None:
    services = _services()

    assert not any("build" in service for service in services.values())
    for name in MINER_PORTS:
        assert services[name]["image"].startswith("${MINER_IMAGE:?")


def test_each_miner_publishes_and_advertises_its_own_port() -> None:
    services = _services()

    for name, port in MINER_PORTS.items():
        assert services[name]["ports"] == [f"{port}:{port}"]
        assert services[name]["environment"]["MINER_AXON_PORT"] == str(port)
        assert _flags(services[name])["--axon.port"] == str(port)


def test_every_service_is_resource_limited() -> None:
    services = _services()
    limits = ("mem_limit", "memswap_limit", "cpus", "pids_limit")

    for name in MINER_PORTS:
        assert [services[name][key] for key in limits] == ["3g", "3g", 1.0, 256]
    assert [services["wallet-init"][key] for key in limits] == ["128m", "128m", 0.5, 32]


def test_miners_reach_the_local_validator_through_the_host_gateway() -> None:
    services = _services()

    for name in MINER_PORTS:
        assert services[name]["extra_hosts"] == ["host.docker.internal:host-gateway"]
        assert _flags(services[name])[OVERRIDE_FLAG].startswith(
            "${VALIDATOR_AXON_OVERRIDES:?"
        )


def test_miners_otherwise_match_the_separate_host_file() -> None:
    shared, separate = _services(), _services(SEPARATE_HOST_COMPOSE)

    assert shared["wallet-init"]["image"] == separate["wallet-init"]["image"]
    for name in MINER_PORTS:
        for key in (
            "healthcheck",
            "logging",
            "init",
            "restart",
            "stop_grace_period",
            "depends_on",
        ):
            assert shared[name][key] == separate[name][key]
        flags, expected = _flags(shared[name]), _flags(separate[name])
        del flags[OVERRIDE_FLAG], flags["--axon.port"], expected["--axon.port"]
        assert flags == expected


def test_wallets_and_state_live_in_existing_host_folders() -> None:
    compose = yaml.safe_load((ROOT / SHARED_HOST_COMPOSE).read_text())
    services = compose["services"]
    required = services["wallet-init"]["environment"]["SOAK_MINERS_ROOT"]

    assert "volumes" not in compose
    assert required.startswith("${SOAK_MINERS_ROOT:?")
    for service in services.values():
        for volume in service["volumes"]:
            assert volume["type"] == "bind"
            assert volume["bind"] == {"create_host_path": False}
            # Coolify rejects ${VAR:?message} in a volume source.
            assert re.fullmatch(r"\$\{SOAK_MINERS_ROOT\}/[\w-]+", volume["source"])
    for name in MINER_PORTS:
        wallets, state = services[name]["volumes"]
        assert wallets["source"] == "${SOAK_MINERS_ROOT}/wallets"
        assert wallets["target"] == "/root/.bittensor/wallets"
        assert wallets["read_only"] is True
        assert state["source"] == f"${{SOAK_MINERS_ROOT}}/{name}-state"
        assert state["target"] == "/root/.bittensor/miners"


def _bundle(files: dict[str, str]) -> str:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content.encode()))
    return base64.encodebytes(buffer.getvalue()).decode()


def _run_wallet_init(
    wallets: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run the wallet-init script from the compose file against a scratch folder."""
    service = _services()["wallet-init"]
    interpreter, flag, script = service["command"]
    assert (interpreter, flag) == ("python", "-c")
    # Nothing for Compose to interpolate, so this is the text the container runs.
    assert "$" not in script
    assert script.count('Path("/wallets")') == 1
    wallets.mkdir(exist_ok=True)
    names = {
        key: re.sub(r"^\$\{\w+:-(.*)\}$", r"\1", value)
        for key, value in service["environment"].items()
        if key.endswith(("_WALLET", "_HOTKEY"))
    }
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script.replace('Path("/wallets")', f"Path({str(wallets)!r})"),
        ],
        env={**names, **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert SECRET not in result.stdout + result.stderr
    return result


def _written(wallets: Path) -> dict[str, str]:
    return {
        str(path.relative_to(wallets)): path.read_text()
        for path in wallets.rglob("*")
        if path.is_file()
    }


def test_wallet_init_writes_only_the_four_miners_from_a_larger_bundle(
    tmp_path: Path,
) -> None:
    extra = {
        f"{WALLET}/hotkeys/validator": f"{SECRET}-validator",
        "../outside": f"{SECRET}-outside",
    }
    for prefix in ("", "./"):
        wallets = tmp_path / f"wallets{len(prefix)}"
        files = {prefix + name: content for name, content in (BUNDLE | extra).items()}
        result = _run_wallet_init(
            wallets,
            {"MINERS_START_APPROVED": "1", "WALLETS_TAR_B64": _bundle(files)},
        )

        assert result.returncode == 0, result.stderr
        assert _written(wallets) == EXPECTED_FILES
        assert all(
            path.stat().st_mode & 0o077 == 0
            for path in wallets.rglob("*")
            if path.is_file()
        )


@pytest.mark.parametrize("approved", [None, "", "0", "true", "yes", "01", "1 ", "11"])
def test_wallet_init_gate_closes_before_the_wallet_variable_is_read(
    tmp_path: Path, approved: str | None
) -> None:
    # Without WALLETS_TAR_B64 in the environment, reading it would raise.
    env = {} if approved is None else {"MINERS_START_APPROVED": approved}
    result = _run_wallet_init(tmp_path / "wallets", env)

    assert result.returncode != 0
    assert result.stderr.strip() == "refusing: MINERS_START_APPROVED is not exactly 1"
    assert not _written(tmp_path / "wallets")


def test_start_gate_is_closed_by_default_and_blocks_every_miner() -> None:
    services = _services()
    gate = services["wallet-init"]["environment"]["MINERS_START_APPROVED"]

    assert gate == "${MINERS_START_APPROVED:-0}"
    assert services["wallet-init"]["restart"] == "no"
    for name in MINER_PORTS:
        assert services[name]["depends_on"] == {
            "wallet-init": {"condition": "service_completed_successfully"}
        }


@pytest.mark.parametrize("name", [f"{WALLET}/coldkey", "coldkey", "./other/coldkey"])
def test_wallet_init_refuses_a_bundle_with_a_coldkey(tmp_path: Path, name: str) -> None:
    result = _run_wallet_init(
        tmp_path / "wallets",
        {
            "MINERS_START_APPROVED": "1",
            "WALLETS_TAR_B64": _bundle(BUNDLE | {name: f"{SECRET}-coldkey"}),
        },
    )

    assert result.returncode != 0
    assert "contains a coldkey secret" in result.stderr
    assert not _written(tmp_path / "wallets")


def test_wallet_init_refuses_a_host_folder_with_a_coldkey(tmp_path: Path) -> None:
    coldkey = tmp_path / "wallets" / WALLET / "coldkey"
    coldkey.parent.mkdir(parents=True)
    coldkey.write_text(SECRET)
    result = _run_wallet_init(
        tmp_path / "wallets",
        {"MINERS_START_APPROVED": "1", "WALLETS_TAR_B64": _bundle(BUNDLE)},
    )

    assert result.returncode != 0
    assert "contains a coldkey secret" in result.stderr
    assert _written(tmp_path / "wallets") == {f"{WALLET}/coldkey": SECRET}


@pytest.mark.parametrize("missing", sorted(EXPECTED_FILES))
def test_wallet_init_fails_when_a_needed_file_is_missing(
    tmp_path: Path, missing: str
) -> None:
    files = {name: content for name, content in BUNDLE.items() if name != missing}
    for variant in (files, files | {missing: ""}):
        result = _run_wallet_init(
            tmp_path / "wallets",
            {"MINERS_START_APPROVED": "1", "WALLETS_TAR_B64": _bundle(variant)},
        )

        assert result.returncode != 0
        assert missing in result.stderr
        assert not _written(tmp_path / "wallets")


def test_wallet_init_refuses_two_miners_on_one_hotkey(tmp_path: Path) -> None:
    result = _run_wallet_init(
        tmp_path / "wallets",
        {
            "MINERS_START_APPROVED": "1",
            "MINER5_HOTKEY": "miner-2",
            "WALLETS_TAR_B64": _bundle(BUNDLE),
        },
    )

    assert result.returncode != 0
    assert "same hotkey" in result.stderr
    assert not _written(tmp_path / "wallets")


@pytest.mark.parametrize("variable", ["MINER5_WALLET", "MINER5_HOTKEY"])
@pytest.mark.parametrize("name", ["../../outside", "/outside", "..", ".", "", "a/b"])
def test_wallet_init_refuses_names_that_are_paths(
    tmp_path: Path, variable: str, name: str
) -> None:
    wallet, hotkey = (
        (name, "miner-5") if variable == "MINER5_WALLET" else (WALLET, name)
    )
    matching = {
        f"{wallet}/coldkeypub.txt": SECRET,
        f"{wallet}/hotkeys/{hotkey}": SECRET,
    }
    result = _run_wallet_init(
        tmp_path / "wallets",
        {
            "MINERS_START_APPROVED": "1",
            variable: name,
            "WALLETS_TAR_B64": _bundle(BUNDLE | matching),
        },
    )

    assert result.returncode != 0
    assert "must be plain names" in result.stderr
    assert not _written(tmp_path)


def test_wallet_init_refuses_an_unreadable_bundle(tmp_path: Path) -> None:
    truncated = base64.b64encode(base64.b64decode(_bundle(BUNDLE))[:700]).decode()
    for payload in (f"{SECRET}!", base64.b64encode(b"x" * 600).decode(), truncated):
        result = _run_wallet_init(
            tmp_path / "wallets",
            {"MINERS_START_APPROVED": "1", "WALLETS_TAR_B64": payload},
        )

        assert result.returncode != 0
        assert "Traceback" not in result.stderr
        assert not _written(tmp_path / "wallets")


def test_ci_renders_the_shared_host_file() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()

    assert f"docker compose -f {SHARED_HOST_COMPOSE} config" in workflow
