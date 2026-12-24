"""Local mode: targets open on this host instead of crossing the bridge."""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import tmux_opener_common as common  # noqa: E402
import tmux_opener_local as local  # noqa: E402

pytestmark = pytest.mark.skipif(platform.system() != "Linux", reason="uses fake Linux desktop commands")


def load_dashboard():
    loader = SourceFileLoader("tmux_opener_status_local_mode", str(SCRIPTS / "tmux-opener-status"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Desktop:
    """A host whose graphical session is known to systemd but not to this SSH login."""

    def __init__(self, root: Path) -> None:
        self.bin, self.log, self.settings = root / "bin", root / "opened", root / "config/tmux-opener/settings.json"
        self.runtime, self.project = root / "run", root / "project"
        for folder in (self.bin, self.runtime, self.project, root / "home"):
            folder.mkdir()
        (self.project / "main.py").write_text("print()\n")
        (self.project / "plot.pdf").write_bytes(b"%PDF")
        self.command("systemctl", "printf 'WAYLAND_DISPLAY=wayland-7\\nXDG_CURRENT_DESKTOP=Hyprland\\n'")
        for name in ("code", "xdg-open"):
            self.command(name, f'printf "%s\\n" {name} "$@" >"{self.log}.part"; env >"{self.log}.env"; '
                               f'mv "{self.log}.part" "{self.log}"')
        for name in ("env", "mv"):  # nothing else, so a real `code` on this machine is never found
            (self.bin / name).symlink_to(str(shutil.which(name)))
        self.env = {"PATH": str(self.bin), "HOME": str(root / "home"), "XDG_RUNTIME_DIR": str(self.runtime),
                    "XDG_CONFIG_HOME": str(root / "config"), "SSH_CONNECTION": "10.0.0.1 1 10.0.0.2 22",
                    "VSCODE_IPC_HOOK_CLI": "/tmp/remote.sock", "TMUX_OPENER_LOCAL_MODE": "on"}
        # The path is too long to bind directly under some pytest roots.
        self.display = socket.socket(socket.AF_UNIX)
        previous = os.getcwd()
        os.chdir(self.runtime)
        try:
            self.display.bind("wayland-7")
        finally:
            os.chdir(previous)

    def command(self, name: str, script: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    def configure(self, **settings: object) -> None:
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(json.dumps(settings))

    def dispatch(self, selection: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPTS / "tmux-opener-dispatch"), "--cwd", str(self.project),
                               "--socket", "/nonexistent/bridge.sock", "--no-log", *args, selection],
                              env={**self.env, **env}, capture_output=True, text=True, check=False)

    def opened(self) -> list[str]:
        deadline = time.monotonic() + 5
        while not self.log.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return self.log.read_text().splitlines()


@pytest.fixture
def desktop(tmp_path: Path):
    value = Desktop(tmp_path)
    yield value
    value.display.close()


def test_folder_opens_in_this_hosts_vscode(desktop: Desktop) -> None:
    result = desktop.dispatch(".")
    assert result.returncode == 0, result.stderr
    assert desktop.opened() == ["code", "--new-window", str(desktop.project)]


@pytest.mark.parametrize("window, flag", [("new", "--new-window"), ("reuse", "--reuse-window")])
def test_file_opens_at_its_line_with_the_window_policy(desktop: Desktop, window: str, flag: str) -> None:
    desktop.configure(vscode_file_window=window)
    assert desktop.dispatch("main.py:12:4").returncode == 0
    opened = desktop.opened()
    assert opened[:2] == ["code", flag]
    assert "--remote" not in opened
    assert opened[opened.index("--goto") + 1:] == [str(desktop.project), f"{desktop.project}/main.py:12:4"]


def test_without_the_code_command_a_vscode_link_opens(desktop: Desktop) -> None:
    (desktop.bin / "code").unlink()
    assert desktop.dispatch("main.py:12").returncode == 0
    assert desktop.opened() == ["xdg-open", f"vscode://file{desktop.project}/main.py:12"]


@pytest.mark.parametrize("url", ["https://example.org/a?b=c", "http://localhost:8888/lab?token=abc#top"])
def test_urls_open_unchanged_in_this_hosts_browser(desktop: Desktop, url: str) -> None:
    assert desktop.dispatch(url).returncode == 0
    assert desktop.opened() == ["xdg-open", url]


def test_this_hosts_opener_rules_apply(desktop: Desktop) -> None:
    desktop.configure(rules=[{"pattern": "*.pdf", "opener": "preview"}, {"pattern": "*.py", "opener": "download"}],
                      pdf_viewer="system")
    assert desktop.dispatch("plot.pdf").returncode == 0
    assert desktop.opened() == ["xdg-open", str(desktop.project / "plot.pdf")]
    refused = desktop.dispatch("main.py")
    assert refused.returncode == 1 and "already on this machine" in refused.stdout + refused.stderr


def test_local_mode_wins_over_bridge_policy_and_fallback(desktop: Desktop) -> None:
    assert desktop.dispatch(".", "--bridge-policy", "local", "--fallback", "none").returncode == 0
    assert desktop.opened()[0] == "code"


def test_programs_join_the_desktop_session_not_the_ssh_login(desktop: Desktop) -> None:
    assert desktop.dispatch(".", DISPLAY="localhost:10.0").returncode == 0
    desktop.opened()
    env = dict(line.split("=", 1) for line in Path(f"{desktop.log}.env").read_text().splitlines() if "=" in line)
    assert env["WAYLAND_DISPLAY"] == "wayland-7" and env["XDG_CURRENT_DESKTOP"] == "Hyprland"
    assert not {"DISPLAY", "SSH_CONNECTION", "VSCODE_IPC_HOOK_CLI", "TMUX"} & env.keys()


def test_a_host_without_a_desktop_says_so(desktop: Desktop) -> None:
    (desktop.runtime / "wayland-7").unlink()
    result = desktop.dispatch(".")
    assert result.returncode == 1 and "no desktop session is running" in result.stdout + result.stderr
    assert not desktop.log.exists()


def test_an_opener_that_fails_is_reported(desktop: Desktop) -> None:
    desktop.command("code", "exit 3")
    result = desktop.dispatch(".")
    assert result.returncode == 1 and "code exited with status 3" in result.stdout + result.stderr


def test_send_opens_pdfs_here_and_needs_no_bridge(desktop: Desktop) -> None:
    send = [sys.executable, str(SCRIPTS / "tmux-opener-send"), "--socket", "/nonexistent/bridge.sock", "--no-log"]
    assert subprocess.run([*send, "--check-bridge"], env=desktop.env).returncode == 0
    assert subprocess.run([*send, "--check-bridge"], env={**desktop.env, "TMUX_OPENER_LOCAL_MODE": "off"}).returncode != 0
    desktop.configure(pdf_viewer="system")
    result = subprocess.run([*send, "--pdf", str(desktop.project / "plot.pdf")], env=desktop.env, cwd=desktop.project,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert desktop.opened() == ["xdg-open", str(desktop.project / "plot.pdf")]


def test_inline_rules_are_left_to_the_caller(desktop: Desktop, monkeypatch: pytest.MonkeyPatch) -> None:
    desktop.configure(rules=[{"pattern": "*.py", "opener": "tmux"}])
    monkeypatch.setenv("XDG_CONFIG_HOME", desktop.env["XDG_CONFIG_HOME"])
    request = {"action": "open_vscode_remote", "path": str(desktop.project / "main.py"), "target_type": "file",
               "inline": True}
    assert local.open_locally(request) == "tmux"


def test_the_toggle_is_read_from_the_running_tmux_server(desktop: Desktop) -> None:
    tmux = shutil.which("tmux")
    if tmux is None:
        pytest.skip("tmux is not installed")
    server = [tmux, "-L", f"tmux-opener-local-mode-{os.getpid()}"]
    env = {key: value for key, value in desktop.env.items() if key != "TMUX_OPENER_LOCAL_MODE"}
    env["PATH"] = f"{env['PATH']}:{Path(tmux).parent}"
    status = desktop.project / "status"
    press = (f"{sys.executable} {SCRIPTS}/tmux-opener-dispatch --cwd {desktop.project} --socket /nonexistent/x.sock "
             f"--no-log --fallback none . ; echo $? >>{status}")
    subprocess.run([*server, "-f", "/dev/null", "new-session", "-d"], env=env, check=True)
    try:
        subprocess.run([*server, "run-shell", press], env=env, check=False, capture_output=True)
        assert not desktop.log.exists()
        subprocess.run([*server, "set-option", "-g", common.LOCAL_MODE_OPTION, "on"], env=env, check=True)
        subprocess.run([*server, "run-shell", press], env=env, check=False, capture_output=True)
        assert desktop.opened() == ["code", "--new-window", str(desktop.project)]
        assert status.read_text().split()[1] == "0"
    finally:
        subprocess.run([*server, "kill-server"], env=env, check=False)


class FakeScreen:
    def __init__(self, keys: list[int], width: int = 100) -> None:
        self.keys, self.width = list(keys), width
        self.rows: dict[int, str] = {}
        self.frames: list[str] = []

    def timeout(self, _milliseconds: int) -> None: ...

    def getmaxyx(self) -> tuple[int, int]:
        return 24, self.width

    def erase(self) -> None:
        self.rows = {}

    def addnstr(self, row: int, column: int, text: str, length: int, _attr: int = 0) -> None:
        self.rows[row] = self.rows.get(row, "").ljust(column)[:column] + text[:length]

    def refresh(self) -> None:
        self.frames.append("\n".join(self.rows[row] for row in sorted(self.rows)))

    def getch(self) -> int:
        return self.keys.pop(0) if self.keys else ord("q")


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A host dashboard with a fake tmux option and the client's settings behind the bridge."""

    dashboard = load_dashboard()
    dashboard.mode = "off"
    dashboard.client_settings = {"rules": [{"pattern": "*.log", "opener": "tmux"}], "pdf_viewer": "skim",
                                 "vscode_folder_window": "reuse"}

    def request_status(*_args: object, **_kwargs: object) -> dict[str, object]:
        if dashboard.client_settings is None:
            raise OSError("bridge is down")
        return {"ok": True, "version": 1, "client_info": {"hostname": "laptop"}, "hosts": [], "downloads": []}

    def send_request(_path: object, payload: dict[str, object], _timeout: float) -> dict[str, object]:
        if dashboard.client_settings is None:
            raise OSError("bridge is down")
        assert payload["action"] == "get_settings"
        return {"ok": True, "settings": dashboard.client_settings}

    monkeypatch.setenv("TMUX", "/tmp/fake,1,0")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(dashboard, "local_mode", lambda: dashboard.mode == "on")
    monkeypatch.setattr(dashboard, "set_local_mode", lambda enabled: setattr(dashboard, "mode", "on" if enabled else "off"))
    monkeypatch.setattr(dashboard, "request_status", request_status)
    monkeypatch.setattr(dashboard, "send_request", send_request)
    return dashboard


def run(dashboard, keys: list[int], width: int = 100) -> list[str]:
    screen = FakeScreen([*keys, ord("q")], width)
    dashboard.run_live_dashboard(screen, socket_path="/tmp/x.sock", cwd="/tmp", pane=None, ssh_host=None, timeout=1)
    return screen.frames


def test_dashboard_button_switches_local_mode_on_and_off(host) -> None:
    frames = run(host, [ord("L")])
    assert host.mode == "on"
    assert "local mode: off" in frames[0] and "local mode: ON" in frames[-1]
    assert f"targets open on {platform.node()}" in frames[-1]
    assert "local mode: off" in run(host, [ord("L")])[-1] and host.mode == "off"


@pytest.mark.parametrize("width", [60, 80, 140])
def test_the_button_fits_the_popup(host, width: int) -> None:
    row = run(host, [], width)[-1].splitlines()[1]
    assert "local mode: off" in row and "Openers" in row and len(row) <= width


def test_the_shortcut_is_listed_with_the_others_on_every_tab(host) -> None:
    for tabs in range(3):
        assert "q quit   L local mode" in run(host, [9] * tabs)[-1].splitlines()[-1]
    narrow = run(host, [9, 9], 80)[-1].splitlines()[-1]
    assert "q quit" in narrow and "L local" not in narrow  # never half a hint
    host.client_settings = None
    assert "L local mode" in run(host, [])[-1].splitlines()[-1]


@pytest.mark.parametrize("length", range(1, 27))  # longer names do not fit even without the shortcut
def test_the_shortcut_never_cuts_off_the_message(host, monkeypatch: pytest.MonkeyPatch, length: int) -> None:
    monkeypatch.setattr(host.platform, "node", lambda: "h" * length)
    assert run(host, [ord("L")])[-1].endswith(f"targets open on {'h' * length}")


def test_first_switch_copies_the_clients_openers_and_keeps_later_edits(host) -> None:
    module = host._local_settings_module()
    run(host, [ord("L")])
    settings = module.load()[0]
    assert settings["rules"] == [{"pattern": "*.log", "opener": "tmux"}]
    assert settings["vscode_folder_window"] == "reuse"
    assert settings["pdf_viewer"] == "auto"  # Skim is not available here
    module.save({**settings, "rules": []})
    run(host, [ord("L"), ord("L")])
    assert module.load()[0]["rules"] == []


def test_local_mode_works_from_the_dashboard_without_a_client(host) -> None:
    host.client_settings = None
    assert "ERROR" in run(host, [])[-1]
    frames = run(host, [ord("L")])
    assert host.mode == "on" and "not connected" in frames[-1] and "ERROR" not in frames[-1]
    host._local_settings_module().save({"rules": [{"pattern": "*.here", "opener": "tmux"}]})
    assert "*.here" in run(host, [9, 9])[-1]  # Openers shows this host's own settings


def test_a_tmux_that_refuses_the_option_is_reported(host, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_enabled: bool) -> None:
        raise subprocess.CalledProcessError(1, "tmux")

    monkeypatch.setattr(host, "set_local_mode", refuse)
    frames = run(host, [ord("L")])
    assert "local mode not changed" in frames[-1] and "local mode: off" in frames[-1]


def test_the_button_is_hidden_outside_tmux(host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TMUX")
    frames = run(host, [ord("L")])
    assert host.mode == "off" and "local mode" not in frames[-1]
