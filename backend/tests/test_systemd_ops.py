from __future__ import annotations

from pathlib import Path
import subprocess

OPS_DIR = Path(__file__).resolve().parents[1] / "ops"
SYSTEMD_DIR = OPS_DIR / "systemd"

COMMON_HARDENING_DIRECTIVES = (
    "NoNewPrivileges=yes",
    "PrivateTmp=yes",
    "ProtectSystem=full",
    "ProtectKernelTunables=yes",
    "ProtectKernelModules=yes",
    "ProtectKernelLogs=yes",
    "ProtectControlGroups=yes",
    "RestrictSUIDSGID=yes",
    "LockPersonality=yes",
    "RestrictRealtime=yes",
    "UMask=0027",
)

ALL_SERVICE_UNITS = (
    "airqmon-web.service",
    "airqmon-alerter.service",
    "airqmon-collector.service",
    "airqmon-display.service",
    "airqmon-input.service",
)


def _read_unit(name: str) -> str:
    return (SYSTEMD_DIR / name).read_text(encoding="utf-8")


def test_all_systemd_services_include_baseline_sandboxing() -> None:
    for unit in ALL_SERVICE_UNITS:
        text = _read_unit(unit)
        for directive in COMMON_HARDENING_DIRECTIVES:
            assert directive in text, f"{unit} is missing {directive}"


def test_network_only_services_isolate_devices_and_hardware_services_block_ip() -> None:
    for unit in ("airqmon-web.service", "airqmon-alerter.service"):
        text = _read_unit(unit)
        assert "PrivateDevices=yes" in text
        assert "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX" in text

    for unit in ("airqmon-collector.service", "airqmon-display.service", "airqmon-input.service"):
        text = _read_unit(unit)
        assert "PrivateDevices=yes" not in text
        assert "RestrictAddressFamilies=AF_UNIX" in text


def test_ops_shell_scripts_pass_bash_syntax_check() -> None:
    for script in ("airqmon-launch.sh", "install_systemd.sh"):
        result = subprocess.run(
            ["bash", "-n", str(OPS_DIR / script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{script} syntax error: {result.stderr}"
