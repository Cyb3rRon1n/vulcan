import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from installer.cli import (
    _check_service_conflicts,
    _choose_raid_level,
    _launch_menu,
    _offer_storage_setup,
    app,
)
from installer.detect import SystemInfo
from installer.generate import export_plan


runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_real_container_lookup():
    """Several CLI paths (`detect`, `update`, `uninstall`) call
    stack_containers_exist(STACK_DIR.name), which shells out to a real
    `docker ps` filtered by compose-project label. On a machine actually
    running a Vulcan stack (project name "stack", the default) that
    returns True and flips STACK_EXISTS / re-run detection under the
    tests' feet. Default it to False; the few tests that exercise the
    orphaned-container path patch it themselves."""
    with patch("installer.cli.stack_containers_exist", return_value=False):
        yield


def make_system_info(**overrides) -> SystemInfo:

    base = dict(
        cpu_cores_physical=6,
        cpu_cores_logical=12,
        cpu_model="Test CPU",
        ram_total_gb=32.0,
        ram_available_gb=16.0,
        disk_free_gb=900.0,
        disk_path_checked="/",
        gpu_vendor=None,
        docker_installed=True,
        docker_running=True,
        docker_compose_v2=True,
        architecture="x86_64",
        os_id="fedora",
        os_pretty_name="Fedora Linux 44",
        os_is_atomic=False
    )

    base.update(overrides)

    return SystemInfo(**base)


READY_WRITE_RESULT = {
    "success": True,
    "compose_path": "/scratch/stack/docker-compose.yml",
    "env_path": "/scratch/stack/.env",
    "warnings": []
}

PREVIOUS_STATE = {
    "tier": "medium",
    "media_path": "/mnt/previous-media",
    "puid": 2000,
    "pgid": 2000,
    "timezone": "Europe/London",
    "enabled_optional": ["gluetun"],
    "gpu_vendor": None,
    "generated_at": "2026-07-01T12:00:00+00:00"
}


_DEFAULT_PROMPT_ANSWERS = {
    "overwrite the existing": "y",
    "Generate the stack": "y",
    "Start the stack now": "n",
}


def respond_to_prompts(monkeypatch, mapping=None):
    """Answer typer.prompt / typer.confirm calls by matching a substring of
    the prompt text (case-insensitive) against `mapping` keys - first match
    wins, unmatched prompts accept their own default.

    Feeds answers by prompt text rather than by newline position, so adding
    a service question or reordering the flow no longer breaks a test. The
    prompt text is still echoed, so `... in result.output` wording
    assertions keep working.
    """
    import typer

    answers = {**_DEFAULT_PROMPT_ANSWERS, **(mapping or {})}

    def _lookup(text):
        low = str(text).lower()
        for needle, value in answers.items():
            if needle.lower() in low:
                return value
        return None

    def fake_confirm(text, default=False, abort=False, **kwargs):
        typer.echo(text)
        value = _lookup(text)
        if value is None:
            result = bool(default)
        else:
            result = str(value).strip().lower() in ("y", "yes", "true", "1")
        if abort and not result:
            raise typer.Abort()
        return result

    def fake_prompt(text, default=None, type=None, **kwargs):
        typer.echo(text)
        value = _lookup(text)
        if value is None or value == "":
            if default is not None:
                return default
            value = value or ""
        return int(value) if type is int else value

    monkeypatch.setattr(typer, "confirm", fake_confirm)
    monkeypatch.setattr(typer, "prompt", fake_prompt)


# Docker/compose engine calls _start() and `vulcan start` make against the
# host - stubbed so an interactive/start test can run the flow to completion
# on a machine that may not have Docker or the generated compose file.
_DOCKER_READY = {
    "docker_installed": True, "docker_running": True,
    "docker_accessible": True, "docker_compose_v2": True,
}
_NET_OK = {"ok": True, "errors": []}


def test_detect_shell_output_is_eval_able_key_value(tmp_path):
    """
    installer/menu.sh's whiptail front end runs `eval "$(vulcan detect)"`
    and then references $RECOMMENDED_TIER etc. directly - every line
    must parse as KEY='value', including values containing spaces,
    parens, and commas (a real explanation string does).
    """

    info = make_system_info(
        cpu_model="Intel(R) Core(TM) i7, 8-core",
        gpu_vendor="nvidia",
    )

    with patch("installer.cli.detect_system", return_value=info), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch("installer.cli.load_previous_state", return_value=PREVIOUS_STATE):

        result = runner.invoke(app, ["detect"])

    assert result.exit_code == 0

    fields = {}

    for line in result.output.splitlines():

        key, _, value = line.partition("=")
        assert value.startswith("'") and value.endswith("'"), line
        fields[key] = value[1:-1]

    assert fields["CPU_MODEL"] == "Intel(R) Core(TM) i7, 8-core"
    assert fields["GPU_VENDOR"] == "nvidia"
    assert fields["RECOMMENDED_TIER"] in ("light", "medium", "heavy")
    assert fields["PREVIOUS_TIER"] == "medium"
    assert fields["PREVIOUS_MEDIA_PATH"] == "/mnt/previous-media"
    assert fields["PREVIOUS_PUID"] == "2000"
    assert fields["PREVIOUS_ENABLED_OPTIONAL"] == "gluetun"
    assert fields["PREVIOUS_DOMAIN"] == ""
    assert fields["PREVIOUS_HOMEPAGE_PRIVATE"] == "true"
    assert fields["STACK_EXISTS"] == "false"


def test_urls_shell_prints_real_service_urls_from_saved_state(tmp_path):

    with patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.load_previous_state", return_value=PREVIOUS_STATE
    ), patch(
        "installer.cli.detect_host_ip", return_value="192.168.1.50"
    ):

        result = runner.invoke(app, ["urls"])

    assert result.exit_code == 0, result.output
    assert "http://192.168.1.50" in result.output


def test_urls_shell_prints_nothing_with_no_previous_state(tmp_path):

    with patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.load_previous_state", return_value=None
    ):

        result = runner.invoke(app, ["urls"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == ""


def test_install_summary_prints_hardware_tier_warnings_and_setup_order(tmp_path):

    state_with_warnings = {**PREVIOUS_STATE, "warnings": ["! example warning text"]}

    with patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.load_previous_state", return_value=state_with_warnings
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info(gpu_vendor="nvidia")
    ), patch(
        "installer.cli.detect_host_ip", return_value="192.168.1.50"
    ):

        result = runner.invoke(app, ["install-summary"])

    assert result.exit_code == 0, result.output
    assert "GPU: nvidia" in result.output
    assert "Tier: Medium" in result.output
    assert "! example warning text" in result.output
    assert "Suggested setup order" in result.output


def test_install_summary_prints_nothing_with_no_previous_state(tmp_path):

    with patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.load_previous_state", return_value=None
    ):

        result = runner.invoke(app, ["install-summary"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == ""


def test_install_summary_omits_warnings_section_when_state_predates_the_field(tmp_path):

    with patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.load_previous_state", return_value=PREVIOUS_STATE
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_host_ip", return_value="192.168.1.50"
    ):

        result = runner.invoke(app, ["install-summary"])

    assert result.exit_code == 0, result.output
    assert "!" not in result.output


def test_detect_shell_output_no_previous_state_leaves_previous_fields_blank(tmp_path):

    info = make_system_info()

    with patch("installer.cli.detect_system", return_value=info), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch("installer.cli.load_previous_state", return_value=None):

        result = runner.invoke(app, ["detect"])

    assert result.exit_code == 0

    fields = {}

    for line in result.output.splitlines():
        key, _, value = line.partition("=")
        fields[key] = value[1:-1]

    assert fields["PREVIOUS_TIER"] == ""
    assert fields["PREVIOUS_MEDIA_PATH"] == ""
    assert fields["DEFAULT_PUID"] != ""
    assert fields["DEFAULT_TIMEZONE"] != ""


def test_detect_shell_measures_disk_against_previous_media_path(tmp_path):

    info = make_system_info()

    with patch("installer.cli.detect_system", return_value=info) as mock_detect, patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch("installer.cli.load_previous_state", return_value=PREVIOUS_STATE), patch(
        "installer.cli.detect_media_disk_path", return_value="/mnt/previous-media"
    ):

        runner.invoke(app, ["detect"])

    mock_detect.assert_called_once_with(disk_path="/mnt/previous-media")


def test_detect_shell_emits_storage_mount_when_provisioned(tmp_path):

    info = make_system_info()

    with patch("installer.cli.detect_system", return_value=info), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch("installer.cli.load_previous_state", return_value=None), patch(
        "installer.cli.detect_storage_mount", return_value="/mnt/media"
    ):

        result = runner.invoke(app, ["detect"])

    assert result.exit_code == 0

    fields = {}

    for line in result.output.splitlines():
        key, _, value = line.partition("=")
        fields[key] = value[1:-1]

    assert fields["STORAGE_MOUNT"] == "/mnt/media"


def test_detect_shell_emits_empty_storage_mount_when_not_provisioned(tmp_path):

    info = make_system_info()

    with patch("installer.cli.detect_system", return_value=info), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch("installer.cli.load_previous_state", return_value=None), patch(
        "installer.cli.detect_storage_mount", return_value=None
    ):

        result = runner.invoke(app, ["detect"])

    assert result.exit_code == 0

    fields = {}

    for line in result.output.splitlines():
        key, _, value = line.partition("=")
        fields[key] = value[1:-1]

    assert fields["STORAGE_MOUNT"] == ""


def test_launch_menu_runs_menu_sh_as_a_real_subprocess():
    """
    Real subprocess, not mocked - swaps installer.cli.MENU_SH_PATH for
    a throwaway stub script and confirms _launch_menu() actually
    executes it and propagates its real exit code, the same "verify
    the real mechanism, not just that a function was called" standard
    the rest of this project's subprocess-based code (docker_setup.py)
    is held to.
    """

    import installer.cli as cli_module

    with tempfile.TemporaryDirectory() as tmp_dir:

        stub_path = Path(tmp_dir) / "stub_menu.sh"
        stub_path.write_text("#!/usr/bin/env bash\nexit 7\n")
        stub_path.chmod(0o755)

        with patch.object(cli_module, "MENU_SH_PATH", stub_path):
            assert _launch_menu() == 7


def test_launch_menu_passes_absolute_vulcan_bin_to_menu_sh():
    """
    Regression for a real bug found live on a fresh machine: menu.sh's
    VULCAN_BIN defaults to a bare `vulcan` PATH lookup, but ./install
    execs the venv python directly without activating the venv, so
    .venv/bin (the console script's home) is never on PATH and every
    `vulcan detect`/`vulcan ...` call from menu.sh died with "command
    not found". _launch_menu() must hand the script the real console
    script path, derived from sys.executable, not a PATH lookup.
    """

    import installer.cli as cli_module

    expected_bin = Path(sys.executable).parent / "vulcan"
    assert expected_bin.is_file(), (
        "test assumes the vulcan console script sits next to "
        f"sys.executable; missing at {expected_bin}"
    )

    with tempfile.TemporaryDirectory() as tmp_dir:

        out_file = Path(tmp_dir) / "vulcan_bin.txt"

        stub_path = Path(tmp_dir) / "stub_menu.sh"
        stub_path.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "${{VULCAN_BIN:-}}" > "{out_file}"\n'
        )
        stub_path.chmod(0o755)

        with patch.object(cli_module, "MENU_SH_PATH", stub_path):
            _launch_menu()

        recorded = out_file.read_text().strip()

    assert recorded == str(expected_bin)
    assert os.path.isabs(recorded)


def test_non_interactive_requires_yes():

    result = runner.invoke(
        app, ["--non-interactive", "--tier", "light", "--media-path", "/tmp/x"]
    )

    assert result.exit_code == 1
    assert "--yes is required" in result.output


def test_non_interactive_requires_tier_and_media_path_without_previous_state():

    with patch("installer.cli.load_previous_state", return_value=None):

        result = runner.invoke(app, ["--non-interactive", "--yes"])

    assert result.exit_code == 1
    assert "--tier and --media-path are required" in result.output


def test_default_interactive_mode_launches_menu():

    with patch("installer.cli._launch_menu", return_value=0) as mock_launch_menu, patch(
        "installer.cli.run_install"
    ) as mock_run_install:

        result = runner.invoke(app, [])

    assert result.exit_code == 0, result.output
    mock_launch_menu.assert_called_once()
    mock_run_install.assert_not_called()


def test_default_interactive_mode_propagates_menu_exit_code():

    with patch("installer.cli._launch_menu", return_value=1):

        result = runner.invoke(app, [])

    assert result.exit_code == 1


def test_plain_flag_launches_run_install_instead_of_menu():

    with patch("installer.cli._launch_menu") as mock_launch_menu, patch(
        "installer.cli.run_install"
    ) as mock_run_install:

        result = runner.invoke(app, ["--plain"])

    assert result.exit_code == 0, result.output
    mock_launch_menu.assert_not_called()
    mock_run_install.assert_called_once()


def test_non_interactive_mode_never_launches_menu_with_or_without_plain(tmp_path):

    media_path = str(tmp_path / "media")

    with patch("installer.cli._launch_menu") as mock_launch_menu, patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output
    mock_launch_menu.assert_not_called()


def test_non_interactive_rerun_uses_previous_state_when_flags_omitted(tmp_path):

    previous_state = {**PREVIOUS_STATE, "media_path": str(tmp_path / "previous-media")}

    with patch(
        "installer.cli.load_previous_state", return_value=previous_state
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": previous_state["media_path"]}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(app, ["--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.tier.name == "medium"
    assert config.media_path == previous_state["media_path"]
    assert config.puid == 2000
    assert config.pgid == 2000
    assert config.timezone == "Europe/London"
    assert config.enabled_optional == {"gluetun"}


def test_interactive_rerun_prompts_default_to_previous_values(tmp_path, monkeypatch):

    previous_state = {**PREVIOUS_STATE, "media_path": str(tmp_path / "previous-media")}

    with patch(
        "installer.cli.load_previous_state", return_value=previous_state
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": previous_state["media_path"]}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        # Every prompt accepts its previous-state-derived default; the
        # generate confirm is answered "y" and the start confirm "n" by
        # respond_to_prompts' built-in defaults.
        respond_to_prompts(monkeypatch)
        result = runner.invoke(app, ["--plain"])

    assert result.exit_code == 0, result.output
    assert "Found an existing" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.tier.name == "medium"
    assert config.media_path == previous_state["media_path"]
    assert config.puid == 2000
    assert config.pgid == 2000
    assert config.timezone == "Europe/London"
    assert config.enabled_optional == {"gluetun"}


def test_overwrite_confirmation_wording_when_stack_exists(tmp_path, monkeypatch):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}\n")
    respond_to_prompts(monkeypatch, {"overwrite the existing": "n"})

    with patch(
        "installer.cli.STACK_DIR", stack_dir
    ), patch(
        "installer.cli.load_previous_state", return_value=None
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": "/tmp/x"}
    ), patch(
        "installer.cli.write_stack"
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", str(tmp_path / "media"),
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC"
            ],
        )

    assert result.exit_code == 0
    assert "This will overwrite the existing stack/docker-compose.yml" in result.output
    mock_write_stack.assert_not_called()


def test_generate_confirmation_wording_when_no_stack_exists(tmp_path, monkeypatch):

    stack_dir = tmp_path / "stack"
    respond_to_prompts(monkeypatch, {"Generate the stack": "n"})

    with patch(
        "installer.cli.STACK_DIR", stack_dir
    ), patch(
        "installer.cli.load_previous_state", return_value=None
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": "/tmp/x"}
    ), patch(
        "installer.cli.write_stack"
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", str(tmp_path / "media"),
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC"
            ],
        )

    assert result.exit_code == 0
    assert "Generate the stack with these settings?" in result.output
    assert "overwrite" not in result.output
    mock_write_stack.assert_not_called()


def test_tier_heavy_accepted_non_interactive(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            ["--tier", "heavy", "--non-interactive", "--yes", "--media-path", media_path]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.tier.name == "heavy"


def test_tier_invalid_value_rejected():

    result = runner.invoke(app, ["--plain", "--tier", "extreme"])

    assert result.exit_code == 1
    assert "must be 'light', 'medium', 'heavy' or 'travel'" in result.output


def test_non_interactive_heavy_with_gpu_detected_auto_enables(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info(gpu_vendor="amd")
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 2000.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            ["--tier", "heavy", "--media-path", media_path, "--non-interactive", "--yes"]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.gpu_vendor == "amd"


def test_non_interactive_heavy_with_no_gpu_flag_disables_it(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info(gpu_vendor="amd")
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 2000.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--non-interactive", "--yes", "--no-gpu"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.gpu_vendor is None


def test_interactive_heavy_gpu_confirm_prompt_accepted(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")
    respond_to_prompts(monkeypatch, {"hardware transcoding": "y"})

    with patch(
        "installer.cli.detect_system", return_value=make_system_info(gpu_vendor="nvidia")
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 2000.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "heavy", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Enable hardware transcoding" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.gpu_vendor == "nvidia"


def test_explicit_gpu_flag_skips_confirm_prompt(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")
    respond_to_prompts(monkeypatch)

    with patch(
        "installer.cli.detect_system", return_value=make_system_info(gpu_vendor="amd")
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 2000.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "heavy", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC",
                "--no-start", "--gpu"
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Enable hardware transcoding" not in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.gpu_vendor == "amd"


def test_full_non_interactive_run_generates_stack_without_starting(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack, patch(
        "installer.cli.run_docker_command"
    ) as mock_run_docker:

        result = runner.invoke(
            app,
            [
                "--tier", "light",
                "--media-path", media_path,
                "--non-interactive",
                "--yes"
            ]
        )

    assert result.exit_code == 0, result.output
    mock_write_stack.assert_called_once()

    config = mock_write_stack.call_args[0][0]
    assert config.tier.name == "light"
    assert config.media_path == media_path

    mock_run_docker.assert_not_called()


def test_build_succeeds_with_docker_down(tmp_path):
    media_path = str(tmp_path / "media")
    down = make_system_info(docker_running=False, docker_compose_v2=False)

    with patch("installer.cli.detect_system", return_value=down), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch("installer.cli.write_stack", return_value=READY_WRITE_RESULT) as mock_write, patch(
        "installer.cli.run_docker_command"
    ) as mock_docker:

        result = runner.invoke(app, [
            "--tier", "light", "--media-path", media_path,
            "--non-interactive", "--yes", "--no-vpn", "--no-start"
        ])

    assert result.exit_code == 0, result.output
    mock_write.assert_called_once()
    mock_docker.assert_not_called()


def test_build_command_generates_without_starting(tmp_path):
    media_path = str(tmp_path / "media")

    with patch("installer.cli.detect_system", return_value=make_system_info()), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch("installer.cli.write_stack", return_value=READY_WRITE_RESULT) as mock_write, patch(
        "installer.cli.run_docker_command"
    ) as mock_docker:

        result = runner.invoke(app, [
            "build", "--tier", "medium", "--media-path", media_path,
            "--non-interactive", "--yes", "--no-vpn"
        ])

    assert result.exit_code == 0, result.output
    mock_write.assert_called_once()
    mock_docker.assert_not_called()


def test_plan_export_no_stack_found_exits_1():

    with patch("installer.cli.load_previous_state", return_value=None):
        result = runner.invoke(app, ["plan", "export", "out.json"])

    assert result.exit_code == 1
    assert "No generated stack found" in result.output


def test_plan_export_writes_shareable_file_without_warnings_or_timestamp(tmp_path):

    state = {
        "tier": "heavy", "media_path": "/mnt/media", "puid": 1000, "pgid": 1000,
        "timezone": "UTC", "enabled_optional": ["homepage"], "custom_services": None,
        "warnings": ["some warning"], "generated_at": "2026-01-01T00:00:00+00:00",
    }
    out = tmp_path / "plan.json"

    with patch("installer.cli.load_previous_state", return_value=state):
        result = runner.invoke(app, ["plan", "export", str(out)])

    assert result.exit_code == 0, result.output
    assert out.is_file()

    import json
    plan = json.loads(out.read_text())
    assert plan["tier"] == "heavy"
    assert "warnings" not in plan
    assert "generated_at" not in plan


def test_build_from_plan_missing_file_exits_1(tmp_path):

    result = runner.invoke(app, [
        "build", "--non-interactive", "--yes", "--from-plan", str(tmp_path / "nope.json")
    ])

    assert result.exit_code == 1
    assert "Could not read a valid plan" in result.output


def test_build_from_plan_seeds_tier_and_services_without_explicit_flags(tmp_path):

    plan_path = tmp_path / "plan.json"
    export_plan({
        "tier": "medium", "media_path": str(tmp_path / "media"), "puid": 1000, "pgid": 1000,
        "timezone": "UTC", "enabled_optional": [], "custom_services": ["jellyfin", "homepage"],
        "gpu_vendor": None, "domain": None, "cloudflare_dns": False, "cloudflare_email": None,
        "port_overrides": {}, "homepage_private": True, "dashy_private": True,
    }, plan_path)

    with patch("installer.cli.detect_system", return_value=make_system_info()), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": str(tmp_path / "media")}
    ), patch("installer.cli.write_stack", return_value=READY_WRITE_RESULT) as mock_write:

        result = runner.invoke(app, [
            "build", "--non-interactive", "--yes", "--from-plan", str(plan_path)
        ])

    assert result.exit_code == 0, result.output
    config = mock_write.call_args[0][0]
    assert config.tier.name == "medium"
    assert config.custom_services == {"jellyfin", "homepage"}
    assert config.media_path == str(tmp_path / "media")


def test_build_from_plan_explicit_tier_flag_overrides_the_plan(tmp_path):

    plan_path = tmp_path / "plan.json"
    export_plan({
        "tier": "light", "media_path": str(tmp_path / "media"), "puid": 1000, "pgid": 1000,
        "timezone": "UTC", "enabled_optional": [], "custom_services": None,
        "gpu_vendor": None, "domain": None, "cloudflare_dns": False, "cloudflare_email": None,
        "port_overrides": {}, "homepage_private": True, "dashy_private": True,
    }, plan_path)

    with patch("installer.cli.detect_system", return_value=make_system_info()), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": str(tmp_path / "media")}
    ), patch("installer.cli.write_stack", return_value=READY_WRITE_RESULT) as mock_write:

        result = runner.invoke(app, [
            "build", "--tier", "heavy", "--non-interactive", "--yes", "--from-plan", str(plan_path)
        ])

    assert result.exit_code == 0, result.output
    assert mock_write.call_args[0][0].tier.name == "heavy"


def test_non_interactive_with_start_calls_run_docker_command(tmp_path):

    media_path = str(tmp_path / "media")
    mock_proc = MagicMock(returncode=0)

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ), patch(
        "installer.cli.check_ports_available",
        return_value={"available": True, "conflicts": []}
    ), patch(
        "installer.cli.check_network_conflicts", return_value=_NET_OK
    ), patch(
        "installer.cli.detect_docker", return_value=_DOCKER_READY
    ), patch(
        "installer.cli.verify_stack_running",
        return_value={"all_running": True, "error": None, "not_running": []}
    ), patch(
        "installer.cli.run_docker_command", return_value=mock_proc
    ) as mock_run_docker:

        result = runner.invoke(
            app,
            [
                "--tier", "light",
                "--media-path", media_path,
                "--non-interactive",
                "--yes",
                "--start"
            ]
        )

    assert result.exit_code == 0, result.output
    mock_run_docker.assert_called_once()

    args, kwargs = mock_run_docker.call_args
    command = args[0]

    assert command[:2] == ["docker", "compose"]
    assert "up" in command and "-d" in command
    assert kwargs["use_group_workaround"] is False


def test_start_success_prints_service_url_summary(tmp_path):

    media_path = str(tmp_path / "media")
    mock_proc = MagicMock(returncode=0)

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ), patch(
        "installer.cli.check_ports_available",
        return_value={"available": True, "conflicts": []}
    ), patch(
        "installer.cli.check_network_conflicts", return_value=_NET_OK
    ), patch(
        "installer.cli.detect_docker", return_value=_DOCKER_READY
    ), patch(
        "installer.cli.detect_host_ip", return_value="192.168.1.50"
    ), patch(
        "installer.cli.verify_stack_running",
        return_value={"all_running": True, "error": None, "not_running": []}
    ), patch(
        "installer.cli.run_docker_command", return_value=mock_proc
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light",
                "--media-path", media_path,
                "--non-interactive",
                "--yes",
                "--start"
            ]
        )

    assert result.exit_code == 0, result.output
    assert "Stack is up" in result.output
    assert "Jellyfin: http://192.168.1.50:8096" in result.output
    assert "Radarr: http://192.168.1.50:7878" in result.output


def test_start_aborts_cleanly_on_unremappable_port_conflict(tmp_path):
    """
    A conflict with no known service_key (not in port_services at all,
    e.g. a native/non-Docker process) can't be auto-remapped - this is
    the one case that still ends in a real refusal.
    """

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_docker", return_value=_DOCKER_READY
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ), patch(
        "installer.cli.check_ports_available",
        return_value={
            "available": False, "conflicts": [8080], "owners": {8080: None},
            "port_services": {}, "own_orphan": {}
        }
    ), patch(
        "installer.cli.run_docker_command"
    ) as mock_run_docker:

        result = runner.invoke(
            app,
            [
                "--tier", "light",
                "--media-path", media_path,
                "--non-interactive",
                "--yes",
                "--start"
            ]
        )

    assert result.exit_code == 1
    assert "8080" in result.output
    assert "can't be remapped automatically" in result.output
    mock_run_docker.assert_not_called()


def test_start_aborts_with_identified_port_owner_in_output(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_docker", return_value=_DOCKER_READY
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ), patch(
        "installer.cli.check_ports_available",
        return_value={
            "available": False,
            "conflicts": [8080],
            "owners": {8080: 'container "homepage-old" (image ghcr.io/gethomepage/homepage:latest)'},
            "port_services": {}, "own_orphan": {}
        }
    ), patch(
        "installer.cli.run_docker_command"
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light",
                "--media-path", media_path,
                "--non-interactive",
                "--yes",
                "--start"
            ]
        )

    assert result.exit_code == 1
    assert "homepage-old" in result.output


def test_start_auto_remaps_port_and_retries(tmp_path):
    """
    The real port-conflict fix: a remappable conflict no longer just
    refuses or prompts for a port to type - it's bumped to the next
    real free port automatically (write_stack called a second time
    with the override set) and re-checked for real before starting.
    Auto-resolve has to work identically whether the caller is
    interactive or not, since neither of the two real callers
    (whiptail's always-non-interactive Guided Setup, and `vulcan
    start`) can prompt a human - this exercises it via
    --non-interactive.
    """

    media_path = str(tmp_path / "media")
    mock_proc = MagicMock(returncode=0)

    conflict_then_clear = [
        {
            "available": False,
            "conflicts": [8096],
            "owners": {8096: None},
            "port_services": {8096: "jellyfin"},
            "own_orphan": {8096: False},
        },
        {"available": True, "conflicts": [], "owners": {}, "port_services": {}, "own_orphan": {}},
    ]

    with patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack, patch(
        "installer.cli.check_ports_available", side_effect=conflict_then_clear
    ), patch(
        "installer.cli.check_network_conflicts", return_value=_NET_OK
    ), patch(
        "installer.cli.detect_docker", return_value=_DOCKER_READY
    ), patch(
        "installer.cli.verify_stack_running",
        return_value={"all_running": True, "error": None, "not_running": []}
    ), patch(
        "installer.cli.run_docker_command", return_value=mock_proc
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light",
                "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC",
                "--non-interactive", "--yes", "--start"
            ]
        )

    assert result.exit_code == 0, result.output
    assert "Stack is up" in result.output
    assert "reassigned" in result.output

    assert mock_write_stack.call_count == 2
    regenerated_config = mock_write_stack.call_args_list[1][0][0]
    # 8097 is the real next free port above every default in
    # _HOMEPAGE_PORTS (jellyfin's own default, 8096, is the conflict).
    assert regenerated_config.port_overrides == {"jellyfin": 8097}


def test_start_own_orphan_conflict_cleans_up_and_retries(tmp_path):
    """
    The other real case the diagnosis distinguishes: your own orphaned
    containers from a previous stack get cleaned up automatically -
    no confirm to answer any more - rather than remapped -
    remove_orphaned_containers(), not uninstall_stack(), since stack/
    here is the fresh compose file this run just wrote, not a stale one.
    """

    media_path = str(tmp_path / "media")
    mock_proc = MagicMock(returncode=0)

    conflict_then_clear = [
        {
            "available": False,
            "conflicts": [8080],
            "owners": {8080: 'your own orphaned containers from a previous stack (project "stack")'},
            "port_services": {8080: "qbittorrent"},
            "own_orphan": {8080: True},
        },
        {"available": True, "conflicts": [], "owners": {}, "port_services": {}, "own_orphan": {}},
    ]

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ), patch(
        "installer.cli.check_ports_available", side_effect=conflict_then_clear
    ), patch(
        "installer.cli.check_network_conflicts", return_value=_NET_OK
    ), patch(
        "installer.cli.detect_docker", return_value=_DOCKER_READY
    ), patch(
        "installer.cli.remove_orphaned_containers", return_value={"success": True, "error": None}
    ) as mock_cleanup, patch(
        "installer.cli.verify_stack_running",
        return_value={"all_running": True, "error": None, "not_running": []}
    ), patch(
        "installer.cli.run_docker_command", return_value=mock_proc
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light",
                "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC",
                "--non-interactive", "--yes", "--start"
            ]
        )

    assert result.exit_code == 0, result.output
    assert "Stack is up" in result.output
    mock_cleanup.assert_called_once_with("stack")


def test_start_own_orphan_multiple_ports_cleans_up_once(tmp_path):
    """
    Real bug found only by testing against real orphaned containers,
    not by any mocked test: remove_orphaned_containers() tears down the
    whole orphaned project in one call, but multiple conflicting ports
    from that same project each independently reported own_orphan=True
    - handling each independently meant every port after the first
    tried to clean up containers that were already gone. Confirmed for
    real: a 5-port conflict from one leftover stack needed exactly one
    cleanup call before the fix's own_orphan_cleaned dedup, not five.
    """

    media_path = str(tmp_path / "media")
    mock_proc = MagicMock(returncode=0)

    conflict_then_clear = [
        {
            "available": False,
            "conflicts": [7878, 8080, 8096],
            "owners": {port: 'your own orphaned containers from a previous stack (project "stack")' for port in (7878, 8080, 8096)},
            "port_services": {7878: "radarr", 8080: "qbittorrent", 8096: "jellyfin"},
            "own_orphan": {7878: True, 8080: True, 8096: True},
        },
        {"available": True, "conflicts": [], "owners": {}, "port_services": {}, "own_orphan": {}},
    ]

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ), patch(
        "installer.cli.check_ports_available", side_effect=conflict_then_clear
    ), patch(
        "installer.cli.check_network_conflicts", return_value=_NET_OK
    ), patch(
        "installer.cli.detect_docker", return_value=_DOCKER_READY
    ), patch(
        "installer.cli.remove_orphaned_containers", return_value={"success": True, "error": None}
    ) as mock_cleanup, patch(
        "installer.cli.verify_stack_running",
        return_value={"all_running": True, "error": None, "not_running": []}
    ), patch(
        "installer.cli.run_docker_command", return_value=mock_proc
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light",
                "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC",
                "--non-interactive", "--yes", "--start"
            ]
        )

    assert result.exit_code == 0, result.output
    assert "Stack is up" in result.output
    mock_cleanup.assert_called_once_with("stack")


def test_start_port_conflict_unremappable_service_exits_1(tmp_path):

    media_path = str(tmp_path / "media")

    always_conflicted = {
        "available": False,
        "conflicts": [80],
        "owners": {80: None},
        "port_services": {80: "traefik"},
        "own_orphan": {80: False},
    }

    with patch(
        "installer.cli.detect_docker", return_value=_DOCKER_READY
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ), patch(
        "installer.cli.check_ports_available", return_value=always_conflicted
    ), patch(
        "installer.cli.run_docker_command"
    ) as mock_run_docker:

        result = runner.invoke(
            app,
            [
                "--tier", "light",
                "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC",
                "--non-interactive", "--yes", "--start"
            ]
        )

    assert result.exit_code == 1
    assert "can't be remapped automatically" in result.output
    mock_run_docker.assert_not_called()


def test_start_no_stack_found_exits_1(tmp_path):

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"):

        result = runner.invoke(app, ["start"])

    assert result.exit_code == 1
    assert "No stack found" in result.output


def test_start_no_state_file_exits_1(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}")

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.load_previous_state", return_value=None
    ):

        result = runner.invoke(app, ["start"])

    assert result.exit_code == 1
    assert "No usable state file" in result.output


def test_start_reassigns_conflicting_port_with_no_prompt(tmp_path):
    """
    The real bug this fixes: restarting an existing stack whose default
    port now collides with something else running (e.g. a sibling
    project) used to just shell out to `docker compose up -d` with no
    conflict check at all. `start` now runs the same auto-resolve
    preflight as Guided Setup, and needs no input to do it.
    """

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}")

    previous_state = {**PREVIOUS_STATE, "media_path": str(tmp_path / "previous-media")}
    mock_proc = MagicMock(returncode=0)

    conflict_then_clear = [
        {
            "available": False,
            "conflicts": [8096],
            "owners": {8096: 'container "anvil-open-webui-1" (image ghcr.io/open-webui/open-webui:main)'},
            "port_services": {8096: "jellyfin"},
            "own_orphan": {8096: False},
        },
        {"available": True, "conflicts": [], "owners": {}, "port_services": {}, "own_orphan": {}},
    ]

    with patch(
        "installer.cli.STACK_DIR", stack_dir
    ), patch(
        "installer.cli.load_previous_state", return_value=previous_state
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": previous_state["media_path"]}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack, patch(
        "installer.cli.check_ports_available", side_effect=conflict_then_clear
    ), patch(
        "installer.cli.check_network_conflicts", return_value=_NET_OK
    ), patch(
        "installer.cli.verify_stack_running",
        return_value={"all_running": True, "error": None, "not_running": []}
    ), patch(
        "installer.cli.run_docker_command", return_value=mock_proc
    ) as mock_run_docker:

        result = runner.invoke(app, ["start"])

    assert result.exit_code == 0, result.output
    assert "reassigned" in result.output
    assert "Stack is up" in result.output

    # 8097 is the real next free port above every default in
    # _HOMEPAGE_PORTS (jellyfin's own default, 8096, is the conflict).
    assert mock_write_stack.call_count == 2
    regenerated_config = mock_write_stack.call_args_list[1][0][0]
    assert regenerated_config.port_overrides == {"jellyfin": 8097}
    mock_run_docker.assert_called_once_with(
        [
            "docker", "compose",
            "-f", READY_WRITE_RESULT["compose_path"],
            "--env-file", READY_WRITE_RESULT["env_path"],
            "up", "-d"
        ]
    )


def test_run_install_asserts_docker_and_exits_when_not_ready(tmp_path):
    """After the Phase-0 move, run_install does not install Docker - it
    asserts and points at ./install."""

    media_path = str(tmp_path / "media")
    down = make_system_info(docker_running=False, docker_compose_v2=False)

    with patch("installer.cli.detect_system", return_value=down), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.detect_docker",
        return_value={"docker_installed": True, "docker_running": False,
                      "docker_accessible": False, "docker_compose_v2": False}
    ), patch("installer.cli.install_docker") as mock_install, patch(
        "installer.cli.start_docker_service"
    ) as mock_start, patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ):

        result = runner.invoke(app, [
            "--tier", "light", "--media-path", media_path,
            "--non-interactive", "--yes", "--no-vpn", "--start"
        ])

    assert result.exit_code == 1
    assert "./install" in result.output
    mock_install.assert_not_called()
    mock_start.assert_not_called()


def test_interactive_full_run_with_prompts(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")

    info = make_system_info(
        disk_free_gb=600.0, ram_total_gb=16.0,
        cpu_cores_logical=6, cpu_cores_physical=6
    )

    # Accept the recommended tier (medium for this hardware), decline every
    # optional service, generate "y", decline the start prompt.
    respond_to_prompts(monkeypatch, {"Homepage": "n"})

    with patch(
        "installer.cli.detect_system", return_value=info
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 600.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack, patch(
        "installer.cli.run_docker_command"
    ) as mock_run_docker:

        result = runner.invoke(
            app,
            [
                "--plain", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC"
            ],
        )

    assert result.exit_code == 0, result.output
    mock_write_stack.assert_called_once()

    config = mock_write_stack.call_args[0][0]
    assert config.tier.name == "medium"
    assert config.enabled_optional == set()

    mock_run_docker.assert_not_called()


def test_interactive_puid_pgid_prompt_shows_context_line(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")

    info = make_system_info(
        disk_free_gb=100.0, ram_total_gb=4.0,
        cpu_cores_logical=2, cpu_cores_physical=2
    )

    respond_to_prompts(monkeypatch)

    with patch(
        "installer.cli.detect_system", return_value=info
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 100.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            ["--plain", "--media-path", media_path, "--no-start"],
        )

    assert result.exit_code == 0, result.output
    assert "PUID/PGID set which user/group ID" in result.output
    mock_write_stack.assert_called_once()


def test_heavy_recommendation_is_offered_as_the_default_choice(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")

    heavy_capable = make_system_info(
        cpu_cores_logical=8, cpu_cores_physical=8, ram_total_gb=32.0, disk_free_gb=2000.0
    )

    # Accept the tier prompt's default - which must be the recommendation
    # (heavy) for this hardware.
    respond_to_prompts(monkeypatch)

    with patch(
        "installer.cli.detect_system", return_value=heavy_capable
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 2000.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC"
            ],
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.tier.name == "heavy"


def test_invalid_tier_input_reprompts_until_valid(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")

    # First tier answer is invalid ("nonsense"); the re-prompt ("Please
    # enter 'light', 'medium', or 'heavy'") is answered "light".
    respond_to_prompts(monkeypatch, {
        "Which tier": "nonsense",
        "Please enter 'light'": "light",
    })

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC"
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Please enter 'light', 'medium', 'heavy' or 'travel'" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.tier.name == "light"


def test_non_interactive_medium_with_explicit_vpn_flag(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack",
        return_value={**READY_WRITE_RESULT, "warnings": ["fill in your VPN credentials"]}
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "medium", "--media-path", media_path,
                "--non-interactive", "--yes", "--vpn", "--no-homepage"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"gluetun"}
    assert "fill in your VPN credentials" in result.output


def test_non_interactive_vpn_off_generates_stack_without_crashing(tmp_path):
    """Regression: the six VPN credential locals were only bound inside
    `if enable_vpn:`, so a non-interactive run with VPN off (the default)
    raised UnboundLocalError while building GenerationConfig."""

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "medium", "--media-path", media_path,
                "--non-interactive", "--yes", "--no-vpn"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert "gluetun" not in config.enabled_optional
    assert config.vpn_service_provider is None
    assert config.vpn_type is None


def test_run_install_calls_configure_between_build_and_start(tmp_path):
    media_path = str(tmp_path / "media")
    calls = []

    with patch("installer.cli.detect_system", return_value=make_system_info()), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch("installer.cli._build", side_effect=lambda *a, **k: calls.append("build") or READY_WRITE_RESULT), \
        patch("installer.cli.configure_pending", side_effect=lambda *a, **k: calls.append("configure") or {"written": [], "still_blank": []}), \
        patch("installer.cli._start", side_effect=lambda *a, **k: calls.append("start")):

        result = runner.invoke(app, [
            "--tier", "medium", "--media-path", media_path,
            "--non-interactive", "--yes", "--no-vpn", "--start"
        ])

    assert result.exit_code == 0, result.output
    assert calls == ["build", "configure", "start"]


def test_gather_config_does_not_prompt_for_wireguard_key(tmp_path):
    """VPN credential prompts moved to Phase 6 - service selection must not
    ask for a key anymore."""
    media_path = str(tmp_path / "media")

    with patch("installer.cli.detect_system", return_value=make_system_info()), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch("installer.cli._build", return_value=READY_WRITE_RESULT), patch(
        "installer.cli.configure_pending", return_value={"written": [], "still_blank": []}
    ), patch("installer.cli._start"):

        result = runner.invoke(app, [
            "--plain", "--media-path", media_path,
            "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
        ], input="\ny\n" + "\n" * 20)

    assert "WireGuard Private Key" not in result.output


def test_prints_all_three_tier_compositions_when_interactively_choosing(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ):

        result = runner.invoke(
            app,
            ["--plain", "--media-path", media_path, "--puid", "1000", "--pgid", "1000", "--timezone", "UTC"],
            input="\n\nn\n\n\nn\n\n\n\n\n\ny\nn\n"
        )

    assert result.exit_code == 0, result.output
    assert "Light:" in result.output
    assert "Medium:" in result.output
    assert "Heavy:" in result.output
    assert "Jellyfin" in result.output
    assert "Uptime Kuma" in result.output


def test_omits_tier_compositions_in_non_interactive_mode():

    media_path = "/tmp/does-not-need-to-exist"

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "medium", "--media-path", media_path,
                "--non-interactive", "--yes", "--no-homepage"
            ]
        )

    assert result.exit_code == 0, result.output
    assert "Recommended tier:" in result.output
    # "Jellyfin" only ever appears inside tier_description()'s per-tier
    # service list, not the one-line recommendation - a real, unambiguous
    # signal the 3-tier comparison block itself was suppressed (bare
    # "Heavy:" false-positives against "Short of Heavy: ...GB free" in
    # the recommendation's own explanation text).
    assert "  Light:" not in result.output
    assert "  Medium:" not in result.output
    assert "  Heavy:" not in result.output


def test_non_interactive_light_with_explicit_sabnzbd_flag(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack",
        return_value={**READY_WRITE_RESULT, "warnings": ["configure your Usenet provider"]}
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes", "--sabnzbd", "--no-homepage", "--no-vpn"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"sabnzbd"}
    assert "configure your Usenet provider" in result.output


def test_non_interactive_light_with_explicit_recyclarr_flag(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack",
        return_value={**READY_WRITE_RESULT, "warnings": ["scaffold its own config"]}
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes", "--recyclarr", "--no-homepage", "--no-vpn"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"recyclarr"}


def test_non_interactive_light_with_explicit_metube_and_downtify_flags(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes", "--metube", "--downtify",
                "--no-homepage", "--no-vpn"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"metube", "downtify"}


def test_non_interactive_netdata_defaults_off():
    """
    Unlike Gluetun (opt-out, defaults on), Netdata is deliberately
    opt-in - a real, meaningfully deeper host-access tradeoff (SYS_
    PTRACE/SYS_ADMIN, docker.sock) that shouldn't be silently enabled
    on a fresh install just because no flag was passed.
    """

    media_path = "/tmp/does-not-matter"

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes", "--no-homepage", "--no-vpn"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert "netdata" not in config.enabled_optional


def test_non_interactive_light_with_explicit_netdata_flag(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack",
        return_value={**READY_WRITE_RESULT, "warnings": ["SYS_PTRACE"]}
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes", "--netdata", "--no-homepage", "--no-vpn"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"netdata"}
    assert "SYS_PTRACE" in result.output


def test_non_interactive_light_with_explicit_homepage_flag(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes", "--homepage", "--no-vpn"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"homepage"}


def test_non_interactive_fresh_install_defaults_homepage_enabled(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.load_previous_state", return_value=None
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    # Homepage defaults on for a fresh install; Gluetun deliberately does
    # not (commit ff25250 - "prevents gluetun failing without VPN config").
    assert config.enabled_optional == {"homepage"}


def test_non_interactive_regenerate_existing_heavy_stack_preserves_homepage(tmp_path):
    """
    Backward-compatibility case: an existing Heavy-tier deployment from
    before Homepage became optional never had "homepage" tracked in
    enabled_optional (it was hardcoded non-optional). Its very next
    regenerate must not silently drop Homepage just because the tracked
    set doesn't mention it - the tier=="heavy" signal has to count too.
    """

    media_path = str(tmp_path / "media")
    previous_state = {
        "tier": "heavy",
        "media_path": media_path,
        "puid": 1000,
        "pgid": 1000,
        "timezone": "UTC",
        "enabled_optional": [],
        "gpu_vendor": None,
        "generated_at": "2026-01-01T00:00:00+00:00"
    }

    with patch(
        "installer.cli.load_previous_state", return_value=previous_state
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 2000.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(app, ["--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert "homepage" in config.enabled_optional


def test_homepage_question_shown_and_declined_at_light_tier(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")
    respond_to_prompts(monkeypatch, {"Enable Homepage dashboard": "n"})

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Enable Homepage dashboard" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == set()


def test_write_stack_oserror_reported_cleanly(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", side_effect=OSError("permission denied")
    ):

        result = runner.invoke(
            app,
            ["--tier", "light", "--media-path", media_path, "--non-interactive", "--yes"]
        )

    assert result.exit_code == 1
    assert "Failed to write the stack" in result.output


def test_run_docker_command_failure_reported_cleanly(tmp_path):

    media_path = str(tmp_path / "media")
    mock_proc = MagicMock(returncode=1)

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ), patch(
        "installer.cli.check_ports_available",
        return_value={"available": True, "conflicts": []}
    ), patch(
        "installer.cli.check_network_conflicts", return_value=_NET_OK
    ), patch(
        "installer.cli.detect_docker", return_value=_DOCKER_READY
    ), patch(
        "installer.cli.run_docker_command", return_value=mock_proc
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes", "--start"
            ]
        )

    assert result.exit_code == 1
    assert "Failed to start the stack" in result.output


def test_media_path_prompted_when_not_passed(tmp_path, monkeypatch):

    prompted_path = str(tmp_path / "prompted-media")
    respond_to_prompts(monkeypatch, {"Media library path": prompted_path})

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": prompted_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack, patch(
        "installer.cli.list_blank_unprotected_devices", return_value=[]
    ), patch(
        "installer.cli.list_unprotected_devices", return_value=[]
    ):

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light",
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC"
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Media library path" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.media_path == prompted_path


def test_media_path_shows_storage_description_and_warning(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.detect_media_redundancy",
        return_value={
            "device": "/dev/sda1", "filesystem": "ext4", "redundant": False,
            "redundancy_type": None, "device_count": 1
        }
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output
    assert "Media storage: /dev/sda1 (ext4, single device - no redundancy)" in result.output
    assert "No drive-level redundancy" in result.output


def test_media_path_redundant_storage_shows_no_warning(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.detect_media_redundancy",
        return_value={
            "device": "/dev/md0", "filesystem": "ext4", "redundant": True,
            "redundancy_type": "raid1", "device_count": 2
        }
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output
    assert "Media storage: /dev/md0 (ext4, raid1, 2 devices)" in result.output
    assert "No drive-level redundancy" not in result.output


def test_media_path_creation_failure_reported_cleanly():

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.Path.mkdir", side_effect=OSError("permission denied")
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", "/root/no-access",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 1
    assert "Can't create media path" in result.output


def test_declining_generate_confirm_aborts(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")
    respond_to_prompts(monkeypatch, {"Generate the stack": "n"})

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack"
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC"
            ],
        )

    assert result.exit_code == 0
    assert "Aborted" in result.output
    mock_write_stack.assert_not_called()


def test_update_no_stack_found_exits_1(tmp_path):

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"):

        result = runner.invoke(app, ["update"])

    assert result.exit_code == 1
    assert "No stack found" in result.output


def test_update_non_interactive_without_yes_exits_1(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}\n")

    with patch("installer.cli.STACK_DIR", stack_dir):

        result = runner.invoke(app, ["update", "--non-interactive"])

    assert result.exit_code == 1
    assert "--yes is required" in result.output


def test_update_confirm_declined_aborts(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}\n")

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.update_stack"
    ) as mock_update:

        result = runner.invoke(app, ["update"], input="n\n")

    assert result.exit_code == 0
    assert "Aborted" in result.output
    mock_update.assert_not_called()


def test_update_confirm_accepted_calls_update_stack(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}\n")

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.update_stack", return_value={"success": True, "error": None}
    ) as mock_update:

        result = runner.invoke(app, ["update"], input="y\n")

    assert result.exit_code == 0, result.output
    assert "Stack updated" in result.output

    args = mock_update.call_args[0]
    assert args[0] == str(stack_dir / "docker-compose.yml")
    assert args[1] == str(stack_dir / ".env")


def test_update_non_interactive_yes_skips_confirm_and_reports_failure(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}\n")

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.update_stack",
        return_value={"success": False, "error": "Failed to pull images - check `docker compose logs`."}
    ):

        result = runner.invoke(app, ["update", "--non-interactive", "--yes"])

    assert result.exit_code == 1
    assert "Failed to pull images" in result.output


def test_update_self_non_interactive_without_yes_exits_1():

    result = runner.invoke(app, ["update-self", "--non-interactive"])

    assert result.exit_code == 1
    assert "--yes is required" in result.output


def test_update_self_confirm_declined_aborts():

    with patch("installer.cli.update_vulcan_self") as mock_update_self:

        result = runner.invoke(app, ["update-self"], input="n\n")

    assert result.exit_code == 0
    assert "Aborted" in result.output
    mock_update_self.assert_not_called()


def test_update_self_already_up_to_date():

    with patch(
        "installer.cli.update_vulcan_self",
        return_value={"success": True, "error": None, "updated": False, "commit": "abc1234"}
    ):

        result = runner.invoke(app, ["update-self"], input="y\n")

    assert result.exit_code == 0, result.output
    assert "Already up to date" in result.output
    assert "abc1234" in result.output


def test_update_self_confirm_accepted_reports_new_commit():

    with patch(
        "installer.cli.update_vulcan_self",
        return_value={
            "success": True, "error": None, "updated": True,
            "old_commit": "abc1234", "new_commit": "def5678"
        }
    ):

        result = runner.invoke(app, ["update-self"], input="y\n")

    assert result.exit_code == 0, result.output
    assert "abc1234" in result.output
    assert "def5678" in result.output
    assert "Restart Vulcan" in result.output


def test_update_self_non_interactive_yes_reports_failure():

    with patch(
        "installer.cli.update_vulcan_self",
        return_value={
            "success": False,
            "error": "Failed to update - your local checkout may have diverged from origin/main.",
            "updated": False
        }
    ):

        result = runner.invoke(app, ["update-self", "--non-interactive", "--yes"])

    assert result.exit_code == 1
    assert "diverged" in result.output


def test_storage_report_no_devices_exits_1():

    with patch("installer.cli.list_block_devices", return_value=[]):
        result = runner.invoke(app, ["storage", "report"])

    assert result.exit_code == 1
    assert "No block devices found" in result.output


def test_storage_report_lists_devices_and_tags_protected():

    devices = [
        {
            "path": "/dev/sda", "size": "500G", "model": "Samsung SSD",
            "children": [
                {"path": "/dev/sda1", "size": "500G", "fstype": "ext4", "mountpoint": "/"}
            ]
        },
        {"path": "/dev/sdb", "size": "4T", "model": None, "children": []},
    ]

    with patch("installer.cli.list_block_devices", return_value=devices), patch(
        "installer.cli.identify_protected_devices", return_value={"/dev/sda"}
    ):

        result = runner.invoke(app, ["storage", "report"])

    assert result.exit_code == 0
    assert "/dev/sda" in result.output
    assert "protected" in result.output
    assert "/dev/sdb" in result.output
    assert "/dev/sda1" in result.output


def test_storage_plan_requires_devices_option():

    result = runner.invoke(app, ["storage", "plan"])

    assert result.exit_code != 0


def test_storage_plan_success_prints_plan_and_exits_0():

    fake_plan = {
        "target_devices": ["/dev/sdb", "/dev/sdc"],
        "commands": [["mdadm", "--create", "/dev/md0"]],
        "warnings": [],
        "already_has_data": {},
        "error": None,
    }

    with patch(
        "installer.cli.plan_storage_layout", return_value=fake_plan
    ) as mock_plan, patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ):

        result = runner.invoke(app, ["storage", "plan", "--devices", "/dev/sdb,/dev/sdc"])

    assert result.exit_code == 0
    assert "a real rendered plan" in result.output
    mock_plan.assert_called_once_with(["/dev/sdb", "/dev/sdc"], "/mnt/media", "ext4", None)


def test_storage_plan_error_exits_1():

    fake_plan = {
        "target_devices": ["/dev/sda"],
        "commands": [],
        "warnings": [],
        "already_has_data": {},
        "error": "Refusing to plan against protected device(s) /dev/sda.",
    }

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan):
        result = runner.invoke(app, ["storage", "plan", "--devices", "/dev/sda"])

    assert result.exit_code == 1
    assert "protected" in result.output


def _fake_apply_plan(already_has_data: dict | None = None) -> dict:

    return {
        "target_devices": ["/dev/sdb", "/dev/sdc"],
        "commands": [["mdadm", "--create", "/dev/md0"]],
        "warnings": [],
        "already_has_data": already_has_data or {"/dev/sdb": False, "/dev/sdc": False},
        "mount_point": "/mnt/media",
        "target_device": "/dev/md0",
        "fstab_line": "/dev/md0 /mnt/media ext4 defaults 0 2",
        "error": None,
    }


def test_storage_apply_requires_devices_option():

    result = runner.invoke(app, ["storage", "apply"])

    assert result.exit_code != 0


def test_storage_apply_plan_error_exits_1():

    fake_plan = _fake_apply_plan()
    fake_plan["error"] = "Refusing to plan against protected device(s) /dev/sda."

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ) as mock_describe, patch("installer.cli.apply_storage_layout") as mock_apply:

        result = runner.invoke(
            app, ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc"],
            input="2\n"
        )

    assert result.exit_code == 1
    assert "a real rendered plan" in result.output
    mock_describe.assert_called_once()
    mock_apply.assert_not_called()


def test_storage_apply_interactive_typed_confirmation_mismatch_aborts():

    fake_plan = _fake_apply_plan()

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout") as mock_apply:

        result = runner.invoke(
            app,
            ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc"],
            input="2\n/dev/sdz\n"
        )

    assert result.exit_code == 1
    assert "didn't match" in result.output
    mock_apply.assert_not_called()


def test_storage_apply_interactive_typed_confirmation_runs():

    fake_plan = _fake_apply_plan()
    apply_result = {"success": True, "already_provisioned": False, "ran": ["mdadm --create /dev/md0"], "skipped": []}

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result) as mock_apply:

        result = runner.invoke(
            app,
            ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc"],
            input="2\n/dev/sdb,/dev/sdc\n"
        )

    assert result.exit_code == 0
    mock_apply.assert_called_once()
    assert mock_apply.call_args.kwargs["confirm_wipe"] is False


def test_storage_apply_interactive_blank_devices_requires_no_confirm_wipe_flag():

    fake_plan = _fake_apply_plan()
    apply_result = {"success": True, "already_provisioned": False, "ran": [], "skipped": []}

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result) as mock_apply:

        result = runner.invoke(
            app,
            ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc"],
            input="2\n/dev/sdb,/dev/sdc\n"
        )

    assert result.exit_code == 0
    assert mock_apply.call_args.kwargs["confirm_wipe"] is False


def test_storage_apply_non_interactive_requires_yes():

    with patch("installer.cli.plan_storage_layout", return_value=_fake_apply_plan()):

        result = runner.invoke(
            app, ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc", "--non-interactive"]
        )

    assert result.exit_code == 1
    assert "--yes" in result.output


def test_storage_apply_non_interactive_blank_devices_with_yes_runs():

    fake_plan = _fake_apply_plan()
    apply_result = {"success": True, "already_provisioned": False, "ran": [], "skipped": []}

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result) as mock_apply:

        result = runner.invoke(
            app,
            [
                "storage", "apply", "--devices", "/dev/sdb,/dev/sdc",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0
    assert mock_apply.call_args.kwargs["confirm_wipe"] is False


def test_storage_apply_non_interactive_non_blank_requires_confirm_wipe_flag():

    fake_plan = _fake_apply_plan(already_has_data={"/dev/sdb": True, "/dev/sdc": False})

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout") as mock_apply:

        result = runner.invoke(
            app,
            [
                "storage", "apply", "--devices", "/dev/sdb,/dev/sdc",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 1
    assert "--confirm-wipe" in result.output
    mock_apply.assert_not_called()


def test_storage_apply_non_interactive_non_blank_with_confirm_wipe_runs():

    fake_plan = _fake_apply_plan(already_has_data={"/dev/sdb": True, "/dev/sdc": False})
    apply_result = {"success": True, "already_provisioned": False, "ran": [], "skipped": []}

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result) as mock_apply:

        result = runner.invoke(
            app,
            [
                "storage", "apply", "--devices", "/dev/sdb,/dev/sdc",
                "--non-interactive", "--yes", "--confirm-wipe"
            ]
        )

    assert result.exit_code == 0
    assert mock_apply.call_args.kwargs["confirm_wipe"] is True


def test_storage_apply_success_prints_ran_and_skipped():

    fake_plan = _fake_apply_plan()
    apply_result = {
        "success": True,
        "already_provisioned": False,
        "ran": ["mdadm --create /dev/md0", "mkfs.ext4 /dev/md0"],
        "skipped": ["/etc/fstab already has this mount - skipping append"],
    }

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result):

        result = runner.invoke(
            app,
            ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc"],
            input="2\n/dev/sdb,/dev/sdc\n"
        )

    assert result.exit_code == 0
    assert "mdadm --create /dev/md0" in result.output
    assert "/etc/fstab already has this mount" in result.output


def test_storage_apply_failure_exits_1():

    fake_plan = _fake_apply_plan()
    apply_result = {
        "success": False,
        "already_provisioned": False,
        "ran": ["mdadm --create /dev/md0"],
        "skipped": [],
        "error": "Failed running mkfs.ext4 /dev/md0: exit code 1",
    }

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result):

        result = runner.invoke(
            app,
            ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc"],
            input="2\n/dev/sdb,/dev/sdc\n"
        )

    assert result.exit_code == 1
    assert "Failed running mkfs.ext4" in result.output
    assert "mdadm --create /dev/md0" in result.output


def test_choose_raid_level_two_devices_offers_raid0_and_raid1():

    with patch("installer.cli.typer.prompt", return_value="2") as mock_prompt:
        level = _choose_raid_level(2)

    assert level == "1"
    mock_prompt.assert_called_once()


def test_choose_raid_level_single_device_returns_none():

    assert _choose_raid_level(1) is None


def test_choose_raid_level_four_devices_returns_chosen_level():

    with patch("installer.cli.typer.prompt", return_value="6"):
        level = _choose_raid_level(4)

    assert level == "6"


def test_choose_raid_level_four_devices_accepts_raid_tag():

    with patch("installer.cli.typer.prompt", return_value="RAID10"):
        level = _choose_raid_level(4)

    assert level == "10"


def test_choose_raid_level_invalid_choice_reprompts_until_valid():

    with patch("installer.cli.typer.prompt", side_effect=["9", "6"]):
        level = _choose_raid_level(4)

    assert level == "6"


def test_storage_apply_interactive_offers_raid_choice_at_three_plus_devices():

    fake_plan = _fake_apply_plan()
    apply_result = {"success": True, "already_provisioned": False, "ran": [], "skipped": []}

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan) as mock_plan, patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result):

        result = runner.invoke(
            app,
            ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc,/dev/sdd,/dev/sde"],
            input="6\n/dev/sdb,/dev/sdc,/dev/sdd,/dev/sde\n"
        )

    assert result.exit_code == 0
    assert mock_plan.call_args.args[3] == "6"


def test_storage_apply_interactive_invalid_raid_choice_reprompts():

    fake_plan = _fake_apply_plan()
    apply_result = {"success": True, "already_provisioned": False, "ran": [], "skipped": []}

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan) as mock_plan, patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result):

        result = runner.invoke(
            app,
            ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc,/dev/sdd,/dev/sde"],
            input="9\n6\n/dev/sdb,/dev/sdc,/dev/sdd,/dev/sde\n"
        )

    assert result.exit_code == 0
    assert mock_plan.call_args.args[3] == "6"


def test_storage_apply_success_prints_device_tree():

    fake_plan = _fake_apply_plan()
    apply_result = {"success": True, "already_provisioned": False, "ran": ["mdadm --create /dev/md0"], "skipped": []}

    with patch("installer.cli.plan_storage_layout", return_value=fake_plan), patch(
        "installer.cli.describe_storage_plan", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result), patch(
        "installer.cli.device_tree_text", return_value="md0\n  sdb 4T\n  sdc 4T\n"
    ):

        result = runner.invoke(
            app,
            ["storage", "apply", "--devices", "/dev/sdb,/dev/sdc"],
            input="2\n/dev/sdb,/dev/sdc\n"
        )

    assert result.exit_code == 0
    assert "md0" in result.output
    assert "sdb 4T" in result.output


def _fake_teardown_plan(is_raid: bool = False) -> dict:

    return {
        "mount_point": "/mnt/media",
        "target_device": "/dev/md0" if is_raid else "/dev/sdb",
        "member_devices": ["/dev/sdb", "/dev/sdc"] if is_raid else [],
        "is_raid": is_raid,
        "commands": [["umount", "/mnt/media"]],
        "fstab_line": "/dev/sdb /mnt/media ext4 defaults 0 2",
        "error": None,
    }


def test_storage_teardown_plan_error_exits_1():

    fake_plan = _fake_teardown_plan()
    fake_plan["error"] = "Nothing is mounted at /mnt/media - nothing to tear down."

    with patch("installer.cli.plan_storage_teardown", return_value=fake_plan), patch(
        "installer.cli.describe_storage_teardown", return_value="a real rendered plan"
    ) as mock_describe, patch("installer.cli.apply_storage_teardown") as mock_apply:

        result = runner.invoke(app, ["storage", "teardown"])

    assert result.exit_code == 1
    assert "a real rendered plan" in result.output
    mock_describe.assert_called_once()
    mock_apply.assert_not_called()


def test_storage_teardown_interactive_typed_confirmation_mismatch_aborts():

    fake_plan = _fake_teardown_plan()

    with patch("installer.cli.plan_storage_teardown", return_value=fake_plan), patch(
        "installer.cli.describe_storage_teardown", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_teardown") as mock_apply:

        result = runner.invoke(app, ["storage", "teardown"], input="/mnt/wrong\n")

    assert result.exit_code == 1
    assert "didn't match" in result.output
    mock_apply.assert_not_called()


def test_storage_teardown_interactive_typed_confirmation_runs():

    fake_plan = _fake_teardown_plan()
    apply_result = {"success": True, "ran": ["umount /mnt/media"], "skipped": []}

    with patch("installer.cli.plan_storage_teardown", return_value=fake_plan), patch(
        "installer.cli.describe_storage_teardown", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_teardown", return_value=apply_result) as mock_apply:

        result = runner.invoke(app, ["storage", "teardown"], input="/mnt/media\n")

    assert result.exit_code == 0
    mock_apply.assert_called_once()
    assert mock_apply.call_args.kwargs["confirm_wipe"] is True


def test_storage_teardown_non_interactive_requires_yes():

    with patch("installer.cli.plan_storage_teardown", return_value=_fake_teardown_plan()):

        result = runner.invoke(app, ["storage", "teardown", "--non-interactive"])

    assert result.exit_code == 1
    assert "--yes" in result.output


def test_storage_teardown_non_interactive_requires_confirm_wipe_even_with_yes():

    with patch("installer.cli.plan_storage_teardown", return_value=_fake_teardown_plan()), patch(
        "installer.cli.apply_storage_teardown"
    ) as mock_apply:

        result = runner.invoke(
            app, ["storage", "teardown", "--non-interactive", "--yes"]
        )

    assert result.exit_code == 1
    assert "--confirm-wipe" in result.output
    mock_apply.assert_not_called()


def test_storage_teardown_non_interactive_with_confirm_wipe_runs():

    fake_plan = _fake_teardown_plan()
    apply_result = {"success": True, "ran": ["umount /mnt/media"], "skipped": []}

    with patch("installer.cli.plan_storage_teardown", return_value=fake_plan), patch(
        "installer.cli.describe_storage_teardown", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_teardown", return_value=apply_result) as mock_apply:

        result = runner.invoke(
            app,
            ["storage", "teardown", "--non-interactive", "--yes", "--confirm-wipe"]
        )

    assert result.exit_code == 0
    assert mock_apply.call_args.kwargs["confirm_wipe"] is True


def test_storage_teardown_success_prints_ran_and_skipped():

    fake_plan = _fake_teardown_plan(is_raid=True)
    apply_result = {
        "success": True,
        "ran": ["umount /mnt/media", "mdadm --stop /dev/md0"],
        "skipped": ["/dev/sdb is already unmounted"],
    }

    with patch("installer.cli.plan_storage_teardown", return_value=fake_plan), patch(
        "installer.cli.describe_storage_teardown", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_teardown", return_value=apply_result):

        result = runner.invoke(app, ["storage", "teardown"], input="/mnt/media\n")

    assert result.exit_code == 0
    assert "mdadm --stop /dev/md0" in result.output
    assert "already unmounted" in result.output


def test_storage_teardown_failure_exits_1():

    fake_plan = _fake_teardown_plan()
    apply_result = {
        "success": False,
        "error": "Failed running umount /mnt/media: exit code 1",
        "ran": [],
        "skipped": [],
    }

    with patch("installer.cli.plan_storage_teardown", return_value=fake_plan), patch(
        "installer.cli.describe_storage_teardown", return_value="a real rendered plan"
    ), patch("installer.cli.apply_storage_teardown", return_value=apply_result):

        result = runner.invoke(app, ["storage", "teardown"], input="/mnt/media\n")

    assert result.exit_code == 1
    assert "Failed running umount" in result.output


def test_offer_storage_setup_skips_when_no_blank_devices():

    with patch("installer.cli.list_blank_unprotected_devices", return_value=[]):

        result = _offer_storage_setup(non_interactive=False)

    assert result is None


def test_offer_storage_setup_skips_when_user_declines():

    blank_devices = [
        {"path": "/dev/sdb", "size": "4T", "model": "WD Red"},
        {"path": "/dev/sdc", "size": "4T", "model": "WD Red"},
    ]

    with patch("installer.cli.list_blank_unprotected_devices", return_value=blank_devices), patch(
        "installer.cli.typer.confirm", return_value=False
    ):

        result = _offer_storage_setup(non_interactive=False)

    assert result is None


def test_offer_storage_setup_applies_and_returns_mount_point():

    blank_devices = [
        {"path": "/dev/sdb", "size": "4T", "model": "WD Red"},
        {"path": "/dev/sdc", "size": "4T", "model": "WD Red"},
    ]
    fake_plan = _fake_apply_plan()
    apply_result = {"success": True, "already_provisioned": False, "ran": ["mdadm --create /dev/md0"], "skipped": []}

    with patch("installer.cli.list_blank_unprotected_devices", return_value=blank_devices), patch(
        "installer.cli.typer.confirm", return_value=True
    ), patch("installer.cli.typer.prompt", side_effect=["/mnt/media", "2", "/dev/sdb,/dev/sdc"]), patch(
        "installer.cli.plan_storage_layout", return_value=fake_plan
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result), patch(
        "installer.cli.device_tree_text", return_value="md0\n  sdb 4T\n  sdc 4T\n"
    ):

        result = _offer_storage_setup(non_interactive=False)

    assert result == "/mnt/media"


def test_offer_storage_setup_asks_raid_level_for_three_plus_devices():

    blank_devices = [
        {"path": "/dev/sdb", "size": "4T", "model": "WD Red"},
        {"path": "/dev/sdc", "size": "4T", "model": "WD Red"},
        {"path": "/dev/sdd", "size": "4T", "model": "WD Red"},
        {"path": "/dev/sde", "size": "4T", "model": "WD Red"},
    ]
    fake_plan = _fake_apply_plan()
    apply_result = {"success": True, "already_provisioned": False, "ran": [], "skipped": []}

    with patch("installer.cli.list_blank_unprotected_devices", return_value=blank_devices), patch(
        "installer.cli.typer.confirm", return_value=True
    ), patch(
        "installer.cli.typer.prompt", side_effect=["/mnt/media", "6", "/dev/sdb,/dev/sdc,/dev/sdd,/dev/sde"]
    ), patch("installer.cli.plan_storage_layout", return_value=fake_plan) as mock_plan, patch(
        "installer.cli.apply_storage_layout", return_value=apply_result
    ), patch("installer.cli.device_tree_text", return_value="md0\n"):

        result = _offer_storage_setup(non_interactive=False)

    assert result == "/mnt/media"
    assert mock_plan.call_args.kwargs["raid_level"] == "6"


def test_offer_storage_setup_mismatched_confirmation_returns_none():

    blank_devices = [
        {"path": "/dev/sdb", "size": "4T", "model": "WD Red"},
        {"path": "/dev/sdc", "size": "4T", "model": "WD Red"},
    ]
    fake_plan = _fake_apply_plan()

    with patch("installer.cli.list_blank_unprotected_devices", return_value=blank_devices), patch(
        "installer.cli.typer.confirm", return_value=True
    ), patch("installer.cli.typer.prompt", side_effect=["/mnt/media", "2", "/dev/sdz"]), patch(
        "installer.cli.plan_storage_layout", return_value=fake_plan
    ), patch("installer.cli.apply_storage_layout") as mock_apply:

        result = _offer_storage_setup(non_interactive=False)

    assert result is None
    mock_apply.assert_not_called()


def test_offer_storage_setup_plan_error_returns_none():

    blank_devices = [
        {"path": "/dev/sdb", "size": "4T", "model": "WD Red"},
        {"path": "/dev/sdc", "size": "4T", "model": "WD Red"},
    ]
    fake_plan = _fake_apply_plan()
    fake_plan["error"] = "Refusing to plan against protected device(s) /dev/sda."

    with patch("installer.cli.list_blank_unprotected_devices", return_value=blank_devices), patch(
        "installer.cli.typer.confirm", return_value=True
    ), patch("installer.cli.typer.prompt", side_effect=["/mnt/media", "2", "/dev/sdb,/dev/sdc"]), patch(
        "installer.cli.plan_storage_layout", return_value=fake_plan
    ), patch("installer.cli.apply_storage_layout") as mock_apply:

        result = _offer_storage_setup(non_interactive=False)

    assert result is None
    mock_apply.assert_not_called()


def test_offer_storage_setup_apply_failure_returns_none():

    blank_devices = [
        {"path": "/dev/sdb", "size": "4T", "model": "WD Red"},
        {"path": "/dev/sdc", "size": "4T", "model": "WD Red"},
    ]
    fake_plan = _fake_apply_plan()
    apply_result = {"success": False, "already_provisioned": False, "ran": [], "skipped": [], "error": "Failed running mdadm --create /dev/md0: exit code 1"}

    with patch("installer.cli.list_blank_unprotected_devices", return_value=blank_devices), patch(
        "installer.cli.typer.confirm", return_value=True
    ), patch("installer.cli.typer.prompt", side_effect=["/mnt/media", "2", "/dev/sdb,/dev/sdc"]), patch(
        "installer.cli.plan_storage_layout", return_value=fake_plan
    ), patch("installer.cli.apply_storage_layout", return_value=apply_result):

        result = _offer_storage_setup(non_interactive=False)

    assert result is None


def test_pull_no_stack_found_exits_1(tmp_path):

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"):

        result = runner.invoke(app, ["pull"])

    assert result.exit_code == 1
    assert "No stack found" in result.output


def test_pull_success_prints_command_reminder(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}\n")

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.pull_stack", return_value={"success": True, "error": None}
    ) as mock_pull:

        result = runner.invoke(app, ["pull"])

    assert result.exit_code == 0, result.output
    assert "Images pulled" in result.output
    assert "docker compose" in result.output
    assert "--env-file" in result.output

    args = mock_pull.call_args[0]
    assert args[0] == str(stack_dir / "docker-compose.yml")
    assert args[1] == str(stack_dir / ".env")


def test_pull_failure_exits_1(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}\n")

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.pull_stack",
        return_value={"success": False, "error": "Failed to pull images - check `docker compose logs`."}
    ):

        result = runner.invoke(app, ["pull"])

    assert result.exit_code == 1
    assert "Failed to pull images" in result.output


def test_pull_never_prompts_for_confirmation(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}\n")

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.pull_stack", return_value={"success": True, "error": None}
    ):

        result = runner.invoke(app, ["pull"], input="")

    assert result.exit_code == 0, result.output


def test_backup_success_prints_path_and_warnings():

    result_dict = {
        "success": True,
        "error": None,
        "backup_path": "/scratch/backups/vulcan-backup-20260101T000000Z.tar.gz",
        "warnings": ["This backup includes stack/.env, which may contain real credentials"]
    }

    with patch("installer.cli.backup_stack", return_value=result_dict):

        result = runner.invoke(app, ["backup"])

    assert result.exit_code == 0, result.output
    assert "vulcan-backup-20260101T000000Z.tar.gz" in result.output
    assert "may contain real credentials" in result.output


def test_backup_failure_exits_1():

    with patch(
        "installer.cli.backup_stack",
        return_value={
            "success": False, "error": "No stack found to back up.",
            "backup_path": None, "warnings": []
        }
    ):

        result = runner.invoke(app, ["backup"])

    assert result.exit_code == 1
    assert "No stack found to back up" in result.output


def test_backup_never_prompts_for_confirmation():

    result_dict = {
        "success": True, "error": None,
        "backup_path": "/scratch/backups/x.tar.gz", "warnings": []
    }

    with patch("installer.cli.backup_stack", return_value=result_dict):

        result = runner.invoke(app, ["backup"], input="")

    assert result.exit_code == 0, result.output


def test_export_success_prints_path():

    with patch(
        "installer.cli.export_images",
        return_value={"success": True, "error": None, "export_path": "/scratch/exports/x.tar"}
    ):

        result = runner.invoke(app, ["export"])

    assert result.exit_code == 0, result.output
    assert "/scratch/exports/x.tar" in result.output


def test_export_failure_exits_1():

    with patch(
        "installer.cli.export_images",
        return_value={"success": False, "error": "No stack found to export.", "export_path": None}
    ):

        result = runner.invoke(app, ["export"])

    assert result.exit_code == 1
    assert "No stack found to export" in result.output


def test_export_passes_explicit_output_path(tmp_path):

    output = str(tmp_path / "custom.tar")

    with patch(
        "installer.cli.export_images",
        return_value={"success": True, "error": None, "export_path": output}
    ) as mock_export:

        result = runner.invoke(app, ["export", "--output", output])

    assert result.exit_code == 0, result.output

    kwargs = mock_export.call_args[1]
    assert kwargs["output_path"] == Path(output)


def test_export_never_prompts_for_confirmation():

    with patch(
        "installer.cli.export_images",
        return_value={"success": True, "error": None, "export_path": "/scratch/exports/x.tar"}
    ):

        result = runner.invoke(app, ["export"], input="")

    assert result.exit_code == 0, result.output


def test_import_no_archive_found_exits_1():

    with patch("installer.cli.latest_export", return_value=None):

        result = runner.invoke(app, ["import"])

    assert result.exit_code == 1
    assert "No image archives found" in result.output


def test_import_defaults_to_latest_export(tmp_path):

    latest = tmp_path / "exports" / "vulcan-images-20260101T000000Z.tar"

    with patch("installer.cli.latest_export", return_value=latest), patch(
        "installer.cli.import_images", return_value={"success": True, "error": None}
    ) as mock_import:

        result = runner.invoke(app, ["import"])

    assert result.exit_code == 0, result.output
    mock_import.assert_called_once_with(str(latest))


def test_import_explicit_file_argument(tmp_path):

    tar_file = str(tmp_path / "custom.tar")

    with patch(
        "installer.cli.import_images", return_value={"success": True, "error": None}
    ) as mock_import:

        result = runner.invoke(app, ["import", tar_file])

    assert result.exit_code == 0, result.output
    mock_import.assert_called_once_with(tar_file)


def test_import_failure_exits_1(tmp_path):

    latest = tmp_path / "exports" / "vulcan-images-20260101T000000Z.tar"

    with patch("installer.cli.latest_export", return_value=latest), patch(
        "installer.cli.import_images",
        return_value={"success": False, "error": "Failed to load images from the archive."}
    ):

        result = runner.invoke(app, ["import"])

    assert result.exit_code == 1
    assert "Failed to load images" in result.output


def test_import_never_prompts_for_confirmation(tmp_path):

    latest = tmp_path / "exports" / "vulcan-images-20260101T000000Z.tar"

    with patch("installer.cli.latest_export", return_value=latest), patch(
        "installer.cli.import_images", return_value={"success": True, "error": None}
    ):

        result = runner.invoke(app, ["import"], input="")

    assert result.exit_code == 0, result.output


def test_restore_no_backup_found_exits_1():

    with patch("installer.cli.latest_backup", return_value=None):

        result = runner.invoke(app, ["restore"])

    assert result.exit_code == 1
    assert "No backup archives found" in result.output


def test_restore_explicit_path_not_found_exits_1(tmp_path):

    result = runner.invoke(app, ["restore", str(tmp_path / "nope.tar.gz")])

    assert result.exit_code == 1
    assert "Backup file not found" in result.output


def test_restore_non_interactive_without_yes_exits_1(tmp_path):

    backup_path = tmp_path / "vulcan-backup-20260101T000000Z.tar.gz"
    backup_path.write_text("fake")

    result = runner.invoke(app, ["restore", str(backup_path), "--non-interactive"])

    assert result.exit_code == 1
    assert "--yes is required" in result.output


def test_restore_confirm_declined_aborts(tmp_path):

    backup_path = tmp_path / "vulcan-backup-20260101T000000Z.tar.gz"
    backup_path.write_text("fake")

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"), patch(
        "installer.cli.restore_stack"
    ) as mock_restore:

        result = runner.invoke(app, ["restore", str(backup_path)], input="n\n")

    assert result.exit_code == 0
    assert "Aborted" in result.output
    mock_restore.assert_not_called()


def test_restore_confirm_accepted_calls_restore_stack(tmp_path):

    backup_path = tmp_path / "vulcan-backup-20260101T000000Z.tar.gz"
    backup_path.write_text("fake")
    stack_dir = tmp_path / "stack"

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.restore_stack", return_value={"success": True, "error": None}
    ) as mock_restore:

        result = runner.invoke(app, ["restore", str(backup_path)], input="y\nn\n")

    assert result.exit_code == 0, result.output
    assert "Stack restored" in result.output

    args = mock_restore.call_args[0]
    assert args[0] == backup_path
    assert args[1] == str(stack_dir / "docker-compose.yml")
    assert args[2] == str(stack_dir / ".env")


def test_restore_non_interactive_yes_reports_failure(tmp_path):

    backup_path = tmp_path / "vulcan-backup-20260101T000000Z.tar.gz"
    backup_path.write_text("fake")

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"), patch(
        "installer.cli.restore_stack",
        return_value={"success": False, "error": "'fake.tar.gz' isn't a valid backup archive"}
    ):

        result = runner.invoke(
            app, ["restore", str(backup_path), "--non-interactive", "--yes"]
        )

    assert result.exit_code == 1
    assert "isn't a valid backup archive" in result.output


def test_restore_uses_explicit_backup_file_instead_of_latest(tmp_path):

    backup_path = tmp_path / "vulcan-backup-20260101T000000Z.tar.gz"
    backup_path.write_text("fake")

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"), patch(
        "installer.cli.latest_backup"
    ) as mock_latest, patch(
        "installer.cli.restore_stack", return_value={"success": True, "error": None}
    ):

        result = runner.invoke(
            app, ["restore", str(backup_path), "--non-interactive", "--yes"]
        )

    assert result.exit_code == 0, result.output
    mock_latest.assert_not_called()


def test_restore_defaults_to_latest_backup_when_no_path_given(tmp_path):

    backup_path = tmp_path / "vulcan-backup-20260101T000000Z.tar.gz"
    backup_path.write_text("fake")

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"), patch(
        "installer.cli.latest_backup", return_value=backup_path
    ), patch(
        "installer.cli.restore_stack", return_value={"success": True, "error": None}
    ) as mock_restore:

        result = runner.invoke(app, ["restore", "--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output
    assert mock_restore.call_args[0][0] == backup_path


def test_restore_start_flag_starts_stack(tmp_path):

    backup_path = tmp_path / "vulcan-backup-20260101T000000Z.tar.gz"
    backup_path.write_text("fake")
    stack_dir = tmp_path / "stack"

    up_proc = MagicMock(returncode=0)

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.restore_stack", return_value={"success": True, "error": None}
    ), patch(
        "installer.cli.run_docker_command", return_value=up_proc
    ) as mock_run_docker:

        result = runner.invoke(
            app, ["restore", str(backup_path), "--non-interactive", "--yes", "--start"]
        )

    assert result.exit_code == 0, result.output
    assert "Stack is up" in result.output
    mock_run_docker.assert_called_once()

    command = mock_run_docker.call_args[0][0]
    assert command[:2] == ["docker", "compose"]
    assert "up" in command and "-d" in command


def test_restore_start_failure_exits_1(tmp_path):

    backup_path = tmp_path / "vulcan-backup-20260101T000000Z.tar.gz"
    backup_path.write_text("fake")
    stack_dir = tmp_path / "stack"

    up_proc = MagicMock(returncode=1)

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.restore_stack", return_value={"success": True, "error": None}
    ), patch(
        "installer.cli.run_docker_command", return_value=up_proc
    ):

        result = runner.invoke(
            app, ["restore", str(backup_path), "--non-interactive", "--yes", "--start"]
        )

    assert result.exit_code == 1
    assert "Failed to start the stack" in result.output


def test_uninstall_no_stack_found_exits_1(tmp_path):

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"), patch(
        "installer.cli.stack_containers_exist", return_value=False
    ):

        result = runner.invoke(app, ["uninstall"])

    assert result.exit_code == 1
    assert "No stack found" in result.output


def test_uninstall_proceeds_when_orphaned_containers_exist_without_stack_dir(tmp_path):
    """
    stack/ was deleted through some means other than a real
    `vulcan uninstall` run - real containers from a previous project
    can still exist even though the directory doesn't, confirmed a
    real, recurring scenario. `uninstall` should still act on those,
    not report "nothing to uninstall".
    """

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"), patch(
        "installer.cli.stack_containers_exist", return_value=True
    ), patch(
        "installer.cli.uninstall_stack", return_value={"success": True, "error": None}
    ) as mock_uninstall:

        result = runner.invoke(app, ["uninstall", "--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Stack removed" in result.output
    mock_uninstall.assert_called_once()


def test_uninstall_non_interactive_without_yes_exits_1(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()

    with patch("installer.cli.STACK_DIR", stack_dir):

        result = runner.invoke(app, ["uninstall", "--non-interactive"])

    assert result.exit_code == 1
    assert "--yes is required" in result.output


def test_uninstall_confirm_declined_aborts(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.uninstall_stack"
    ) as mock_uninstall:

        result = runner.invoke(app, ["uninstall"], input="n\n")

    assert result.exit_code == 0
    assert "Aborted" in result.output
    mock_uninstall.assert_not_called()


def test_uninstall_confirm_accepted_calls_uninstall_stack(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.uninstall_stack", return_value={"success": True, "error": None}
    ) as mock_uninstall:

        result = runner.invoke(app, ["uninstall"], input="y\n")

    assert result.exit_code == 0, result.output
    assert "Stack removed" in result.output

    args, kwargs = mock_uninstall.call_args
    assert args[0] == str(stack_dir / "docker-compose.yml")
    assert args[1] == str(stack_dir / ".env")
    assert kwargs["purge_artifacts"] is False


def test_uninstall_failure_exits_1(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.uninstall_stack",
        return_value={"success": False, "error": "Failed to stop the running stack - check `docker compose logs`."}
    ):

        result = runner.invoke(app, ["uninstall", "--non-interactive", "--yes"])

    assert result.exit_code == 1
    assert "Failed to stop the running stack" in result.output


def test_uninstall_purge_artifacts_threaded_through(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.uninstall_stack", return_value={"success": True, "error": None}
    ) as mock_uninstall:

        result = runner.invoke(
            app, ["uninstall", "--non-interactive", "--yes", "--purge-artifacts"]
        )

    assert result.exit_code == 0, result.output
    assert mock_uninstall.call_args.kwargs["purge_artifacts"] is True


def test_uninstall_prune_docker_not_called_by_default(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.uninstall_stack", return_value={"success": True, "error": None}
    ), patch("installer.cli.prune_docker_artifacts") as mock_prune:

        result = runner.invoke(app, ["uninstall", "--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output
    mock_prune.assert_not_called()


def test_uninstall_prune_docker_flag_calls_prune_docker_artifacts(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.uninstall_stack", return_value={"success": True, "error": None}
    ), patch(
        "installer.cli.prune_docker_artifacts",
        return_value={"success": True, "error": None}
    ) as mock_prune:

        result = runner.invoke(
            app, ["uninstall", "--non-interactive", "--yes", "--prune-docker"]
        )

    assert result.exit_code == 0, result.output
    assert "Stack removed" in result.output
    mock_prune.assert_called_once_with()


def test_uninstall_prune_docker_failure_exits_1(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.uninstall_stack", return_value={"success": True, "error": None}
    ), patch(
        "installer.cli.prune_docker_artifacts",
        return_value={"success": False, "error": "docker system prune -a failed: boom"}
    ):

        result = runner.invoke(
            app, ["uninstall", "--non-interactive", "--yes", "--prune-docker"]
        )

    assert result.exit_code == 1
    assert "docker system prune -a failed" in result.output


def test_uninstall_prune_docker_skipped_when_uninstall_stack_fails(tmp_path):

    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()

    with patch("installer.cli.STACK_DIR", stack_dir), patch(
        "installer.cli.uninstall_stack",
        return_value={"success": False, "error": "Failed to stop the running stack."}
    ), patch("installer.cli.prune_docker_artifacts") as mock_prune:

        result = runner.invoke(
            app, ["uninstall", "--non-interactive", "--yes", "--prune-docker"]
        )

    assert result.exit_code == 1
    mock_prune.assert_not_called()


def test_services_unknown_key_rejected_before_detection():

    with patch("installer.cli.detect_system") as mock_detect:

        result = runner.invoke(
            app,
            [
                "--services", "jellyfin,notreal",
                "--non-interactive", "--yes", "--tier", "light", "--media-path", "/tmp/x"
            ]
        )

    assert result.exit_code == 1
    assert "Unknown service(s)" in result.output
    assert "notreal" in result.output
    mock_detect.assert_not_called()


def test_services_non_interactive_sets_custom_services(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--services", "jellyfin,homepage,watchtower",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.custom_services == {"jellyfin", "homepage", "watchtower"}
    assert config.tier.name == "light"


def test_non_interactive_rerun_reuses_previous_custom_services(tmp_path):

    previous_state = {
        "tier": "light", "media_path": str(tmp_path / "previous-media"),
        "puid": 1000, "pgid": 1000, "timezone": "UTC",
        "enabled_optional": [], "gpu_vendor": None,
        "custom_services": ["jellyfin", "homepage"],
        "generated_at": "2026-01-01T00:00:00+00:00"
    }

    with patch(
        "installer.cli.load_previous_state", return_value=previous_state
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": previous_state["media_path"]}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(app, ["--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.custom_services == {"jellyfin", "homepage"}


def test_interactive_customize_accepted_with_edited_service_list(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
            input="y\njellyfin,homepage,watchtower\ny\n"
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.custom_services == {"jellyfin", "homepage", "watchtower"}


def test_interactive_customize_reprompts_on_unknown_service_key(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
            input="y\njellyfin,notreal\njellyfin,homepage\ny\n"
        )

    assert result.exit_code == 0, result.output
    assert "Unknown service(s): notreal" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.custom_services == {"jellyfin", "homepage"}


def test_non_interactive_custom_services_with_traefik_and_domain_flag(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,radarr,traefik",
                "--domain", "media.example.com",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.domain == "media.example.com"


def test_non_interactive_homepage_private_flag(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,homepage,traefik",
                "--domain", "media.example.com",
                "--homepage-private",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.homepage_private is True


def test_non_interactive_homepage_private_defaults_true_on_fresh_install(tmp_path):
    """
    Recommended default (opt-out, not opt-in) - a fresh install with a
    public domain and no explicit --homepage-private/--homepage-public
    flag keeps Homepage off the public routed set by default, matching
    the interactive prompt's own default=True.
    """

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,homepage,traefik",
                "--domain", "media.example.com",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.homepage_private is True


def test_non_interactive_homepage_public_flag_overrides_default(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,homepage,traefik",
                "--domain", "media.example.com",
                "--homepage-public",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.homepage_private is False


def test_non_interactive_cloudflare_dns_flag(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,radarr,traefik",
                "--domain", "media.example.com",
                "--cloudflare-dns", "--cloudflare-email", "me@example.com",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.cloudflare_dns is True
    assert config.cloudflare_email == "me@example.com"


def test_non_interactive_cloudflare_dns_defaults_off(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,radarr,traefik",
                "--domain", "media.example.com",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.cloudflare_dns is False
    assert config.cloudflare_email is None


def test_domain_flag_ignored_when_traefik_not_in_custom_selection(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "light", "--media-path", media_path,
                "--services", "jellyfin,homepage",
                "--domain", "media.example.com",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.domain is None


def test_non_interactive_rerun_reuses_previous_domain(tmp_path):

    previous_state = {
        "tier": "heavy", "media_path": str(tmp_path / "previous-media"),
        "puid": 1000, "pgid": 1000, "timezone": "UTC",
        "enabled_optional": [], "gpu_vendor": None,
        "custom_services": ["jellyfin", "traefik"],
        "domain": "media.example.com",
        "generated_at": "2026-01-01T00:00:00+00:00"
    }

    with patch(
        "installer.cli.load_previous_state", return_value=previous_state
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": previous_state["media_path"]}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(app, ["--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.domain == "media.example.com"


def test_non_interactive_rerun_reuses_previous_cloudflare_dns(tmp_path):

    previous_state = {
        "tier": "heavy", "media_path": str(tmp_path / "previous-media"),
        "puid": 1000, "pgid": 1000, "timezone": "UTC",
        "enabled_optional": [], "gpu_vendor": None,
        "custom_services": ["jellyfin", "traefik"],
        "domain": "media.example.com",
        "cloudflare_dns": True,
        "cloudflare_email": "me@example.com",
        "generated_at": "2026-01-01T00:00:00+00:00"
    }

    with patch(
        "installer.cli.load_previous_state", return_value=previous_state
    ), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": previous_state["media_path"]}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(app, ["--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.cloudflare_dns is True
    assert config.cloudflare_email == "me@example.com"


def test_interactive_customize_with_traefik_prompts_for_domain(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "heavy", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
            input="y\njellyfin,radarr,traefik\nmedia.example.com\nn\ny\n"
        )

    assert result.exit_code == 0, result.output
    assert "Base domain for Traefik routing" in result.output
    assert "You'll need to own this domain" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.domain == "media.example.com"


def test_interactive_cloudflare_dns_prompt_flow(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "heavy", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
            input="y\njellyfin,radarr,traefik\nmedia.example.com\ny\nme@example.com\ny\n"
        )

    assert result.exit_code == 0, result.output
    assert "Is this domain's DNS managed by Cloudflare" in result.output
    assert "scoped Cloudflare API token" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.cloudflare_dns is True
    assert config.cloudflare_email == "me@example.com"


def test_interactive_customize_with_traefik_domain_left_blank_skips_routing(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "heavy", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
            input="y\njellyfin,radarr,traefik\n\ny\n"
        )

    assert result.exit_code == 0, result.output

    config = mock_write_stack.call_args[0][0]
    assert config.domain is None


def test_non_interactive_authelia_without_auth_flags_exits_1(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ):

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,authelia,traefik",
                "--domain", "media.example.com",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 1
    assert "--auth-username and --auth-password are required" in result.output


def test_non_interactive_authelia_with_auth_flags_hashes_and_writes(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.hash_authelia_password",
        return_value={"success": True, "error": None, "hash": "$argon2id$fake$hash"}
    ) as mock_hash, patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,authelia,traefik",
                "--domain", "media.example.com",
                "--auth-username", "admin", "--auth-password", "supersecret",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output
    mock_hash.assert_called_once_with("supersecret")

    config = mock_write_stack.call_args[0][0]
    assert config.auth_username == "admin"
    assert config.auth_password_hash == "$argon2id$fake$hash"


def test_authelia_prompt_skipped_when_users_database_already_exists(tmp_path):

    media_path = str(tmp_path / "media")
    stack_dir = tmp_path / "stack"
    users_database_path = stack_dir / "config" / "authelia" / "users_database.yml"
    users_database_path.parent.mkdir(parents=True)
    users_database_path.write_text("users: {}\n")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", stack_dir
    ), patch(
        "installer.cli.hash_authelia_password"
    ) as mock_hash, patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,authelia,traefik",
                "--domain", "media.example.com",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 0, result.output
    mock_hash.assert_not_called()

    config = mock_write_stack.call_args[0][0]
    assert config.auth_username is None
    assert config.auth_password_hash is None


def test_authelia_hash_failure_aborts_before_write_stack(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch(
        "installer.cli.hash_authelia_password",
        return_value={"success": False, "error": "Failed to hash password via authelia's own CLI.", "hash": None}
    ), patch(
        "installer.cli.write_stack"
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--tier", "heavy", "--media-path", media_path,
                "--services", "jellyfin,authelia,traefik",
                "--domain", "media.example.com",
                "--auth-username", "admin", "--auth-password", "supersecret",
                "--non-interactive", "--yes"
            ]
        )

    assert result.exit_code == 1
    assert "Failed to hash password" in result.output
    mock_write_stack.assert_not_called()


def test_interactive_authelia_prompt_shows_context_line(tmp_path):

    media_path = str(tmp_path / "media")
    stack_dir = tmp_path / "stack"

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.STACK_DIR", stack_dir
    ), patch(
        "installer.cli.hash_authelia_password",
        return_value={"success": True, "error": None, "hash": "$argon2id$fake$hash"}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "heavy", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
            input="y\njellyfin,authelia,traefik\nmedia.example.com\nn\n\nsupersecret\nsupersecret\ny\n"
        )

    assert result.exit_code == 0, result.output
    assert "won't be shown again" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.auth_username == "admin"


def test_gpu_question_shown_in_custom_mode_even_for_light_tier(tmp_path):

    media_path = str(tmp_path / "media")

    with patch(
        "installer.cli.detect_system", return_value=make_system_info(gpu_vendor="amd")
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
            input="y\njellyfin,radarr\ny\ny\n"
        )

    assert result.exit_code == 0, result.output
    assert "Enable hardware transcoding" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.gpu_vendor == "amd"


def test_gpu_question_not_shown_for_non_custom_light_tier_even_with_gpu_detected(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")
    respond_to_prompts(monkeypatch)

    with patch(
        "installer.cli.detect_system", return_value=make_system_info(gpu_vendor="amd")
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Enable hardware transcoding" not in result.output
    assert mock_write_stack.call_args[0][0].gpu_vendor is None


def test_sabnzbd_question_shown_and_accepted_at_light_tier(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")
    respond_to_prompts(monkeypatch, {"Enable SABnzbd": "y", "Homepage": "n"})

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Enable SABnzbd" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"sabnzbd"}


def test_recyclarr_question_shown_and_accepted_at_light_tier(tmp_path, monkeypatch):

    media_path = str(tmp_path / "media")
    respond_to_prompts(monkeypatch, {"Enable Recyclarr": "y", "Homepage": "n"})

    with patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch(
        "installer.cli.detect_disk",
        return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ) as mock_write_stack:

        result = runner.invoke(
            app,
            [
                "--plain", "--tier", "light", "--media-path", media_path,
                "--puid", "1000", "--pgid", "1000", "--timezone", "UTC", "--no-start"
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Enable Recyclarr" in result.output

    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"recyclarr"}


def test_preflight_reports_ready_and_exits_zero():
    with patch("installer.cli.ensure_system_ready", return_value={
        "ready": True, "needs_root": False, "needs_reboot": False,
        "missing": [], "did": [], "group_added": False, "offline_rows": None,
    }):
        result = runner.invoke(app, ["preflight"])

    assert result.exit_code == 0
    assert "ready" in result.output.lower()


def test_preflight_fix_needs_root_hints_sudo_and_exits_one():
    with patch("installer.cli.ensure_system_ready", return_value={
        "ready": False, "needs_root": True, "needs_reboot": False,
        "missing": ["docker"], "did": [], "group_added": False, "offline_rows": None,
    }):
        result = runner.invoke(app, ["preflight", "--fix"])

    assert result.exit_code == 1
    assert "sudo ./install" in result.output


def test_preflight_fix_reboot_prints_message_exits_zero():
    with patch("installer.cli.ensure_system_ready", return_value={
        "ready": False, "needs_root": False, "needs_reboot": True,
        "missing": [], "did": ["installed Docker"], "group_added": False, "offline_rows": None,
    }):
        result = runner.invoke(app, ["preflight", "--fix"])

    assert result.exit_code == 0
    assert "reboot" in result.output.lower()


def test_preflight_offline_reports_missing_with_remediation_and_exits_one():
    with patch("installer.cli.ensure_system_ready", return_value={
        "ready": False, "needs_root": False, "needs_reboot": False,
        "missing": [], "did": [], "group_added": False,
        "offline_rows": [
            {"name": "python3", "present": True, "remediation": ""},
            {"name": "docker", "present": False, "remediation": "install Docker on a connected box"},
        ],
    }):
        result = runner.invoke(app, ["preflight", "--offline"])

    assert result.exit_code == 1
    assert "python3" in result.output
    assert "install Docker on a connected box" in result.output


def test_preflight_offline_everything_present_exits_zero():
    with patch("installer.cli.ensure_system_ready", return_value={
        "ready": True, "needs_root": False, "needs_reboot": False,
        "missing": [], "did": [], "group_added": False,
        "offline_rows": [{"name": "python3", "present": True, "remediation": ""}],
    }):
        result = runner.invoke(app, ["preflight", "--offline"])

    assert result.exit_code == 0
    assert "already present" in result.output.lower()


def test_gluetun_and_tailscale_are_not_a_conflict():
    # container-scoped download-egress VPN + host-mode admin-ingress mesh
    assert _check_service_conflicts({"gluetun", "tailscale", "qbittorrent"}) is None


def test_service_deps_still_enforced():
    # cloudflared/authelia/crowdsec still require traefik
    assert _check_service_conflicts({"cloudflared"}) is not None
    assert _check_service_conflicts({"cloudflared", "traefik"}) is None


_OK_BACKUP = {"success": True, "error": None, "backup_path": "backups/vulcan-backup-x.tar.gz", "warnings": []}


def test_backup_pushes_offsite_when_target_configured():

    env = {"BACKUP_OFFSITE_TARGET": "backup@nas:/v", "BACKUP_OFFSITE_SSH_KEY": ""}

    with patch("installer.cli.backup_stack", return_value=_OK_BACKUP), \
         patch("installer.cli._preserved_vpn_value", side_effect=lambda d, k, default: env.get(k, default)), \
         patch("installer.cli.push_offsite", return_value={"success": True, "pushed": ["backups"], "errors": []}) as push:

        result = runner.invoke(app, ["backup"])

    assert result.exit_code == 0, result.output
    assert push.call_args[0][0] == "backup@nas:/v"
    assert "Copied off-box to backup@nas:/v" in result.output


def test_backup_offsite_failure_keeps_local_backup_but_exits_2():

    with patch("installer.cli.backup_stack", return_value=_OK_BACKUP), \
         patch("installer.cli._preserved_vpn_value", side_effect=lambda d, k, default: "nas:/v" if k == "BACKUP_OFFSITE_TARGET" else default), \
         patch("installer.cli.push_offsite", return_value={"success": False, "pushed": [], "errors": ["backups"]}):

        result = runner.invoke(app, ["backup"])

    assert result.exit_code == 2
    assert "Backup written to" in result.output and "FAILED" in result.output


def test_backup_without_target_does_not_push():

    with patch("installer.cli.backup_stack", return_value=_OK_BACKUP), \
         patch("installer.cli._preserved_vpn_value", return_value=""), \
         patch("installer.cli.push_offsite") as push:

        result = runner.invoke(app, ["backup"])

    assert result.exit_code == 0
    push.assert_not_called()


def test_userdata_export_explains_missing_api_key():

    with patch("installer.cli._preserved_vpn_value", return_value=""):

        result = runner.invoke(app, ["userdata", "export"])

    assert result.exit_code == 1
    assert "JELLYFIN_API_KEY" in result.output and "API Keys" in result.output
def test_whisper_requires_bazarr():
    assert _check_service_conflicts({"whisper"}) is not None
    assert _check_service_conflicts({"whisper", "bazarr"}) is None


from installer.cli import _config_from_previous_state


def _build_travel(tmp_path, *extra, info=None):

    media_path = str(tmp_path / "media")

    with patch("installer.cli.detect_system", return_value=info or make_system_info(os_id="debian")), patch(
        "installer.cli.detect_disk", return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch("installer.cli.write_stack", return_value=READY_WRITE_RESULT) as mock_write_stack:

        result = runner.invoke(app, [
            "build", "--tier", "travel", "--media-path", media_path, "--non-interactive", "--yes", *extra
        ])

    return result, mock_write_stack


def test_build_travel_defaults(tmp_path):

    result, mock_write_stack = _build_travel(tmp_path)

    assert result.exit_code == 0, result.output
    config = mock_write_stack.call_args[0][0]
    assert config.tier.name == "travel"
    assert (config.hostname, config.travel_ip, config.kiosk) == ("vulcan", None, False)
    assert config.enabled_optional == set()
    assert config.ram_gb == 32.0


def test_build_travel_with_every_option(tmp_path):

    result, mock_write_stack = _build_travel(
        tmp_path, "--self-download", "--home-sync", "--kiosk", "--hostname", "trip", "--travel-ip", "192.168.8.50"
    )

    assert result.exit_code == 0, result.output
    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"sonarr", "radarr", "prowlarr", "qbittorrent", "gluetun", "tailscale"}
    assert (config.hostname, config.travel_ip, config.kiosk) == ("trip", "192.168.8.50", True)


def test_build_travel_rerun_keeps_previous_travel_options(tmp_path):

    previous = {**PREVIOUS_STATE, "tier": "travel", "media_path": str(tmp_path / "media"),
                "enabled_optional": ["tailscale"], "hostname": "trip", "travel_ip": "192.168.8.50", "kiosk": True}

    with patch("installer.cli.load_previous_state", return_value=previous):
        result, mock_write_stack = _build_travel(tmp_path)

    assert result.exit_code == 0, result.output
    config = mock_write_stack.call_args[0][0]
    assert config.enabled_optional == {"tailscale"}
    assert (config.hostname, config.travel_ip, config.kiosk) == ("trip", "192.168.8.50", True)


@pytest.mark.parametrize("flags, message", [
    (["--hostname", "Bad_Name"], "--hostname"),
    (["--travel-ip", "not-an-ip"], "--travel-ip"),
    (["--services", "jellyfin,watchtower"], "not part of the travel tier"),
    (["--domain", "media.example.com"], "not part of the travel tier"),
])
def test_build_travel_rejects_bad_input(tmp_path, flags, message):

    result, mock_write_stack = _build_travel(tmp_path, *flags)

    assert result.exit_code == 1
    assert message in result.output
    mock_write_stack.assert_not_called()


def test_travel_only_flags_rejected_on_home_tiers(tmp_path):

    media_path = str(tmp_path / "media")

    with patch("installer.cli.detect_system", return_value=make_system_info()), patch(
        "installer.cli.detect_disk", return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch("installer.cli.write_stack", return_value=READY_WRITE_RESULT):

        result = runner.invoke(app, [
            "build", "--tier", "light", "--media-path", media_path, "--non-interactive", "--yes", "--kiosk"
        ])

    assert result.exit_code == 1
    assert "only apply to --tier travel" in result.output


def test_unknown_tier_message_lists_travel(tmp_path):

    result = runner.invoke(app, [
        "build", "--tier", "bogus", "--media-path", str(tmp_path), "--non-interactive", "--yes"
    ])

    assert result.exit_code == 1
    assert "'travel'" in result.output


def test_config_from_previous_state_restores_travel_options():

    config = _config_from_previous_state(
        {**PREVIOUS_STATE, "tier": "travel", "hostname": "trip", "travel_ip": "192.168.8.50", "kiosk": True}
    )

    assert (config.tier.name, config.hostname, config.travel_ip, config.kiosk) == ("travel", "trip", "192.168.8.50", True)


def test_config_from_previous_state_defaults_travel_options_for_old_state():

    config = _config_from_previous_state(PREVIOUS_STATE)

    assert (config.hostname, config.travel_ip, config.kiosk) == ("vulcan", None, False)


def test_urls_shell_prints_dot_local_links_for_travel(tmp_path):

    state = {**PREVIOUS_STATE, "tier": "travel", "enabled_optional": [], "hostname": "trip"}

    with patch("installer.cli.STACK_DIR", tmp_path / "stack"), patch(
        "installer.cli.load_previous_state", return_value=state
    ), patch("installer.cli.detect_host_ip", return_value="192.168.1.50"):

        result = runner.invoke(app, ["urls"])

    assert result.exit_code == 0, result.output
    assert "http://trip.local:8096" in result.output
    assert "192.168.1.50" not in result.output


import installer.cli as cli_module

REAL_TRAVEL_HOST_SETUP = cli_module._travel_host_setup
TRAVEL_STATE = {**PREVIOUS_STATE, "tier": "travel", "enabled_optional": [], "hostname": "trip", "kiosk": False}


@pytest.fixture(autouse=True)
def _no_real_travel_host_setup():
    """Travel builds run host steps through sudo (Avahi, timers, kiosk) -
    never from the test suite."""

    with patch("installer.cli._travel_host_setup", return_value=True) as mock:
        yield mock


def test_build_travel_runs_host_setup(tmp_path, _no_real_travel_host_setup):

    result, _ = _build_travel(tmp_path)

    assert result.exit_code == 0, result.output
    assert _no_real_travel_host_setup.call_args[0][0].hostname == "vulcan"


def test_build_home_tier_skips_host_setup(tmp_path, _no_real_travel_host_setup):

    media_path = str(tmp_path / "media")

    with patch("installer.cli.detect_system", return_value=make_system_info()), patch(
        "installer.cli.detect_disk", return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}
    ), patch("installer.cli.write_stack", return_value=READY_WRITE_RESULT):

        result = runner.invoke(app, ["build", "--tier", "light", "--media-path", media_path,
                                     "--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output
    _no_real_travel_host_setup.assert_not_called()


def test_travel_host_setup_reports_each_step():

    config = _config_from_previous_state(TRAVEL_STATE)
    rows = [{"step": "avahi (trip.local)", "ok": True, "error": None, "skipped": False},
            {"step": "kiosk (removed)", "ok": True, "error": None, "skipped": True}]

    with patch("installer.cli.host_setup", return_value=rows) as mock_host_setup, patch(
        "installer.cli.detect_os", return_value={"os_id": "debian"}
    ):
        assert REAL_TRAVEL_HOST_SETUP(config) is True

    assert mock_host_setup.call_args[0][1] == "trip"


def test_travel_setup_command_needs_a_travel_stack():

    with patch("installer.cli.load_previous_state", return_value=PREVIOUS_STATE):
        result = runner.invoke(app, ["travel", "setup"])

    assert result.exit_code == 1
    assert "No Travel stack" in result.output


def test_travel_setup_command_exits_1_when_a_step_fails(_no_real_travel_host_setup):

    _no_real_travel_host_setup.return_value = False

    with patch("installer.cli.load_previous_state", return_value=TRAVEL_STATE):
        result = runner.invoke(app, ["travel", "setup"])

    assert result.exit_code == 1


def test_doctor_without_a_stack():

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "No Vulcan stack" in result.output


def test_doctor_on_a_home_tier_has_nothing_to_check():

    with patch("installer.cli.load_previous_state", return_value=PREVIOUS_STATE):
        result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0
    assert "Nothing to check" in result.output


def test_doctor_prints_fixes_and_exits_1_on_failure():

    checks = [{"name": "Avahi (avahi-daemon) running", "ok": True, "fix": ""},
              {"name": "trip.local resolves", "ok": False, "fix": "sudo apt install libnss-mdns"}]

    with patch("installer.cli.load_previous_state", return_value=TRAVEL_STATE), patch(
        "installer.cli.doctor_checks", return_value=checks
    ) as mock_checks:
        result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "libnss-mdns" in result.output
    mock_checks.assert_called_once_with("trip")


SYNC_STATE = {**TRAVEL_STATE, "enabled_optional": ["tailscale"]}
NOT_REACHABLE = {"reachable": False, "files": [], "bytes": 0, "limited_by": None, "error": None,
                 "inbox": "/m/downloads/from-home"}


def test_travel_sync_needs_a_home_host():

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE):
        result = runner.invoke(app, ["travel", "sync"])

    assert result.exit_code == 1
    assert "TRAVEL_SYNC_FROM" in result.output


def test_travel_sync_if_reachable_exits_0_when_home_is_away():

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
        "installer.cli.shutil.which", return_value="/usr/bin/rsync"
    ), patch("installer.cli.sync_from_home", return_value=NOT_REACHABLE):
        result = runner.invoke(app, ["travel", "sync", "--from", "you@home", "--if-reachable"])

    assert result.exit_code == 0
    assert "isn't reachable" in result.output


def test_travel_sync_reports_files_and_the_import_step():

    pulled = {**NOT_REACHABLE, "reachable": True, "files": ["movies/A/a.mkv", "tv/B/b.mkv"], "bytes": 3 * 10**9,
              "limited_by": "size cap"}

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
        "installer.cli.shutil.which", return_value="/usr/bin/rsync"
    ), patch("installer.cli.sync_from_home", return_value=pulled) as mock_sync:
        result = runner.invoke(app, ["travel", "sync", "--from", "you@home", "--max-gb", "5"])

    assert result.exit_code == 0, result.output
    assert "Pulled 2 files" in result.output and "vulcan media scan" in result.output
    assert mock_sync.call_args[0][3] == 5 * 10**9


def test_travel_sync_install_timer():

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
        "installer.cli.install_timer", return_value={"ok": True, "error": None}
    ) as mock_install, patch("installer.travel.home_host_problem", return_value=None):
        _env_with(Path("."), "TRAVEL_SYNC_FROM=you@home\n")
        result = runner.invoke(app, ["travel", "sync", "--install-timer"])

    assert result.exit_code == 0, result.output
    assert mock_install.call_args[0][0] == "vulcan-travel-sync"
    assert mock_install.call_args[0][2][-4:] == ["installer", "travel", "sync", "--if-reachable"]


def test_travel_sync_if_reachable_still_fails_on_an_ssh_refusal():

    refused = {**NOT_REACHABLE, "reachable": True, "error": "ssh to you@home was refused"}

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
        "installer.cli.shutil.which", return_value="/usr/bin/rsync"
    ), patch("installer.cli.sync_from_home", return_value=refused):
        result = runner.invoke(app, ["travel", "sync", "--from", "you@home", "--if-reachable"])

    assert result.exit_code == 1
    assert "refused" in result.output


def test_travel_sync_install_timer_needs_a_home_host():

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
        "installer.cli.install_timer"
    ) as mock_install:
        result = runner.invoke(app, ["travel", "sync", "--install-timer"])

    assert result.exit_code == 1
    assert "TRAVEL_SYNC_FROM" in result.output
    mock_install.assert_not_called()


def test_build_travel_refuses_kiosk_on_atomic_os(tmp_path):

    result, mock_write_stack = _build_travel(tmp_path, "--kiosk", info=make_system_info(os_is_atomic=True))

    assert result.exit_code == 1
    assert "atomic" in result.output
    mock_write_stack.assert_not_called()


def test_travel_host_setup_wires_the_kodi_addon_after_the_kiosk_step():

    config = _config_from_previous_state({**TRAVEL_STATE, "kiosk": True})
    rows = [{"step": "kiosk", "ok": True, "error": None, "skipped": False}]

    with patch("installer.cli.host_setup", return_value=rows), patch(
        "installer.cli.detect_os", return_value={"os_id": "debian"}
    ), patch("installer.cli._preserved_vpn_value", side_effect=lambda d, k, default: {"JELLYFIN_API_KEY": "key", "KIOSK_JELLYFIN_PASSWORD": "pw"}.get(k, default)), patch(
        "installer.cli.kiosk_jellyfin_login", return_value={"server_id": "s", "server_name": "n", "user_id": "u", "token": "t"}
    ) as mock_login, patch("installer.cli.install_kodi_addon", return_value={"ok": True, "error": None}) as mock_addon:

        assert REAL_TRAVEL_HOST_SETUP(config) is True

    mock_login.assert_called_once_with("http://localhost:8096", "key", "pw")
    assert mock_addon.call_args[0][1] == 8096


def test_kodi_login_401_gets_its_own_message():

    import urllib.error

    config = _config_from_previous_state({**TRAVEL_STATE, "kiosk": True})
    rows = [{"step": "kiosk", "ok": True, "error": None, "skipped": False}]
    notes = []
    panel = MagicMock()
    panel.note.side_effect = notes.append
    error = urllib.error.HTTPError("http://localhost:8096", 401, "Unauthorized", {}, None)

    with patch("installer.cli.host_setup", return_value=rows), patch(
        "installer.cli.detect_os", return_value={"os_id": "debian"}
    ), patch("installer.cli._preserved_vpn_value", side_effect=lambda d, k, default: {"JELLYFIN_API_KEY": "key", "KIOSK_JELLYFIN_PASSWORD": "pw"}.get(k, default)), patch(
        "installer.cli.kiosk_jellyfin_login", side_effect=error
    ), patch("installer.cli.install_kodi_addon", return_value={"ok": True, "error": None}):

        REAL_TRAVEL_HOST_SETUP(config, panel)

    text = " ".join(notes)
    assert "different one" in text and "didn't answer" not in text


def test_detect_shell_emits_previous_kiosk(tmp_path):

    with patch("installer.cli.detect_system", return_value=make_system_info()), patch(
        "installer.cli.STACK_DIR", tmp_path / "stack"
    ), patch("installer.cli.load_previous_state", return_value={**TRAVEL_STATE, "kiosk": True}):
        result = runner.invoke(app, ["detect"])

    assert "PREVIOUS_KIOSK='true'" in result.output.splitlines()


def _env_with(tmp_path, text="OTHER=keep\nTRAVEL_SYNC_MAX_GB=200\n"):

    (tmp_path / "stack").mkdir(exist_ok=True)
    env = tmp_path / "stack" / ".env"
    env.write_text(text)
    env.chmod(0o600)

    return env


def test_travel_sync_install_timer_saves_the_given_settings_to_env(tmp_path):

    env = _env_with(tmp_path)

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
        "installer.cli.install_timer", return_value={"ok": True, "error": None}
    ) as mock_install, patch("installer.travel.home_host_problem", return_value=None):
        result = runner.invoke(app, ["travel", "sync", "--from", "you@home-box", "--remote-path", "/m/media",
                                     "--max-gb", "50", "--install-timer"])

    assert result.exit_code == 0, result.output
    lines = env.read_text().splitlines()
    assert "TRAVEL_SYNC_FROM=you@home-box" in lines and "TRAVEL_SYNC_PATH=/m/media" in lines
    assert "TRAVEL_SYNC_MAX_GB=50.0" in lines and "OTHER=keep" in lines
    assert not any(line.startswith("TRAVEL_SYNC_MIN_FREE_GB") for line in lines)  # not given, not written
    assert oct(env.stat().st_mode & 0o777) == "0o600"
    mock_install.assert_called_once()


def test_travel_sync_install_timer_refuses_bad_settings_before_writing(tmp_path):

    env = _env_with(tmp_path)
    before = env.read_text()

    for args in (["--from", "-oProxyCommand=x"], ["--from", "you@h", "--remote-path", "/"],
                 ["--from", "you@h", "--max-gb", "-3"]):

        with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
            "installer.cli.install_timer"
        ) as mock_install, patch("installer.travel.home_host_problem", return_value=None):
            result = runner.invoke(app, ["travel", "sync", *args, "--install-timer"])

        assert result.exit_code == 1, args
        mock_install.assert_not_called()
        assert env.read_text() == before


def test_travel_sync_refuses_the_box_itself(tmp_path):

    for command in (["--install-timer"], []):

        with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
            "installer.cli.shutil.which", return_value="/usr/bin/rsync"
        ), patch("installer.cli.install_timer") as mock_install, patch(
            "installer.cli.socket.gethostname", return_value="vulcan"
        ):
            result = runner.invoke(app, ["travel", "sync", "--from", "you@vulcan", *command])

        assert result.exit_code == 1
        assert "this box itself" in result.output
        mock_install.assert_not_called()


def test_travel_teardown_runs_on_uninstall_of_a_travel_stack(tmp_path):

    (tmp_path / "stack").mkdir()

    with patch("installer.cli.load_previous_state", return_value=TRAVEL_STATE), patch(
        "installer.cli.uninstall_stack", return_value={"success": True, "error": None}
    ), patch("installer.cli.travel_teardown", return_value=[]) as mock_teardown:
        result = runner.invoke(app, ["uninstall", "--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output
    mock_teardown.assert_called_once()


def test_travel_teardown_skipped_on_uninstall_of_a_home_stack(tmp_path):

    (tmp_path / "stack").mkdir()

    with patch("installer.cli.load_previous_state", return_value=PREVIOUS_STATE), patch(
        "installer.cli.uninstall_stack", return_value={"success": True, "error": None}
    ), patch("installer.cli.travel_teardown", return_value=[]) as mock_teardown:
        result = runner.invoke(app, ["uninstall", "--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output
    mock_teardown.assert_not_called()


def test_rebuild_from_travel_to_a_home_tier_tears_the_travel_pieces_down(tmp_path):

    media_path = str(tmp_path / "media")

    with patch("installer.cli.load_previous_state", return_value={**TRAVEL_STATE, "media_path": media_path}), patch(
        "installer.cli.detect_system", return_value=make_system_info()
    ), patch("installer.cli.detect_disk", return_value={"disk_free_gb": 900.0, "disk_path_checked": media_path}), patch(
        "installer.cli.write_stack", return_value=READY_WRITE_RESULT
    ), patch("installer.cli.travel_teardown", return_value=[]) as mock_teardown:
        result = runner.invoke(app, ["build", "--tier", "light", "--media-path", media_path,
                                     "--non-interactive", "--yes"])

    assert result.exit_code == 0, result.output
    mock_teardown.assert_called_once()


def test_build_travel_refuses_kiosk_on_a_non_debian_host(tmp_path):

    result, mock_write_stack = _build_travel(tmp_path, "--kiosk", info=make_system_info(os_id="fedora"))

    assert result.exit_code == 1
    assert "Debian or Ubuntu" in result.output
    mock_write_stack.assert_not_called()


def test_travel_host_setup_tells_the_user_how_to_start_kodi():

    config = _config_from_previous_state({**TRAVEL_STATE, "kiosk": True})
    rows = [{"step": "kiosk", "ok": True, "error": None, "skipped": False}]
    notes = []

    class Panel:
        def note(self, text):
            notes.append(text)

    with patch("installer.cli.host_setup", return_value=rows), patch(
        "installer.cli.detect_os", return_value={"os_id": "debian"}
    ), patch("installer.cli._kiosk_addon", return_value=True):
        REAL_TRAVEL_HOST_SETUP(config, Panel())

    assert any("sudo systemctl start vulcan-kiosk" in note for note in notes)


def test_travel_sync_install_timer_refuses_nan_and_inf():

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
        "installer.cli.install_timer"
    ) as mock_install, patch("installer.travel.home_host_problem", return_value=None):
        for value in ("nan", "inf"):
            result = runner.invoke(app, ["travel", "sync", "--from", "you@home", "--max-gb", value, "--install-timer"])
            assert result.exit_code == 1 and "plain numbers" in result.output

    mock_install.assert_not_called()


def test_travel_sync_says_so_when_another_sync_is_running():

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
        "installer.cli.shutil.which", return_value="/usr/bin/rsync"
    ), patch("installer.cli.sync_from_home", return_value={**NOT_REACHABLE, "busy": True}):
        result = runner.invoke(app, ["travel", "sync", "--from", "you@home", "--if-reachable"])

    assert result.exit_code == 0 and "already running" in result.output


def test_set_env_values_creates_a_new_env_private(tmp_path):
    from installer.cli import _set_env_values

    env = tmp_path / ".env"
    _set_env_values(env, {"A": "1"})

    assert env.read_text() == "A=1\n" and (env.stat().st_mode & 0o777) == 0o600


def test_set_env_values_keeps_an_existing_env_mode(tmp_path):
    from installer.cli import _set_env_values

    env = tmp_path / ".env"
    env.write_text("A=1\nB=2\n")
    env.chmod(0o644)
    _set_env_values(env, {"A": "3"})

    assert env.read_text() == "A=3\nB=2\n" and (env.stat().st_mode & 0o777) == 0o644


def test_travel_sync_refuses_a_nan_size_saved_in_env():

    with patch("installer.cli.load_previous_state", return_value=SYNC_STATE), patch(
        "installer.cli.shutil.which", return_value="/usr/bin/rsync"
    ), patch("installer.cli.sync_from_home") as mock_sync:
        _env_with(Path("."), "TRAVEL_SYNC_FROM=you@home\nTRAVEL_SYNC_MAX_GB=nan\n")
        result = runner.invoke(app, ["travel", "sync"])

    assert result.exit_code == 1 and "plain numbers" in result.output
    mock_sync.assert_not_called()
