import re
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from bungalo.config.config import HomeAssistantConfig
from bungalo.plugins.home_assistant import (
    HOME_ASSISTANT_IMAGE,
    MATTER_SERVER_IMAGE,
    _home_assistant_command,
    _start_matter_server,
)


def test_home_assistant_images_are_pinned() -> None:
    """Regression guard against upgrading Home Assistant or Matter on reboot."""
    for image in (HOME_ASSISTANT_IMAGE, MATTER_SERVER_IMAGE):
        assert re.fullmatch(r".+:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", image)


@pytest.mark.asyncio
async def test_matter_only_listens_on_loopback(tmp_path: Path) -> None:
    """Regression guard against exposing unauthenticated Matter controls on the LAN."""
    with (
        patch("bungalo.plugins.home_assistant._remove_existing_container"),
        patch("asyncio.create_subprocess_exec") as start,
    ):
        await _start_matter_server(tmp_path)
    args = start.call_args.args
    assert "--cap-drop=NET_RAW" in args
    assert "--privileged" not in args
    assert f"{tmp_path}:/data" in args
    assert args[args.index(MATTER_SERVER_IMAGE) + 1 :] == (
        "--storage-path",
        "/data",
        "--paa-root-cert-dir",
        "/data/credentials",
        "--listen-address",
        "127.0.0.1",
        "--listen-address",
        "::1",
    )


def test_sunrise_respects_manual_light_state() -> None:
    path = Path(__file__).parents[2] / "plugins/home_assistant_seed/automations.yaml"
    automation = yaml.safe_load(path.read_text())[0]

    light_off = {
        "condition": "state",
        "entity_id": "light.bedroom",
        "state": "off",
    }
    assert automation["condition"] == [light_off]
    assert automation["action"][1]["repeat"]["sequence"][1] == {
        **light_off,
        "state": "on",
    }


def test_automations_are_opt_in_and_read_only(tmp_path: Path) -> None:
    command = _home_assistant_command(tmp_path, HomeAssistantConfig(), "#home")
    assert not any("bungalo_automations" in arg or "SLACK" in arg for arg in command)
    enabled = HomeAssistantConfig(python_automations=True)
    command = _home_assistant_command(tmp_path, enabled, "#home")
    assert "--cap-drop=NET_RAW" in command
    assert "--privileged" not in command
    assert "/run/dbus:/run/dbus:ro" not in command
    assert command[-1] == HOME_ASSISTANT_IMAGE
    assert "BUNGALO_SLACK_CHANNEL=#home" in command
    mount = next(arg for arg in command if ":/config/custom_components/" in arg)
    source, destination, mode = mount.split(":")
    assert destination == "/config/custom_components/bungalo_automations"
    assert mode == "ro"
    assert (Path(source) / "manifest.json").is_file()
