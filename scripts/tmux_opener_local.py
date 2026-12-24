"""Local mode: open targets on this host the way the Local Opener Client opens
them on the desktop, with this host's own opener settings and no SSH."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import tmux_opener_settings as opener_settings  # noqa: E402


URL_SCHEMES = ("http", "https")  # the client's default
# Long enough to report an opener that fails at once, short enough not to hold the picker's popup open.
LAUNCH_GRACE = 0.5
SESSION_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_CURRENT_DESKTOP",
                "XDG_SESSION_TYPE", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION", "HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK")
# These make desktop programs act as part of the SSH login or tmux pane that pressed the key.
PANE_KEYS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "VSCODE_IPC_HOOK_CLI", "TMUX", "TMUX_PANE")


class LocalOpenError(RuntimeError):
    pass


def _session_environment(runtime_dir: str) -> dict[str, str]:
    """The graphical session's variables, as its login exported them to systemd."""

    try:
        result = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True, timeout=2,
                                env={**os.environ, "XDG_RUNTIME_DIR": runtime_dir}, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    pairs = (line.partition("=") for line in result.stdout.splitlines())
    # systemd writes values with special characters as $'...'; none of the keys used here need them.
    return {key: value for key, _equals, value in pairs if value and not value.startswith("$'")}


def _display_running(env: dict[str, str]) -> bool:
    """Whether the variables name a display on this machine, not a stale or SSH-forwarded one."""

    if wayland := env.get("WAYLAND_DISPLAY"):
        if Path(env["XDG_RUNTIME_DIR"], wayland).is_socket():
            return True
    display = env.get("DISPLAY", "")
    return display.startswith(":") and Path("/tmp/.X11-unix", "X" + display[1:].split(".")[0]).is_socket()


def desktop_environment() -> dict[str, str]:
    """Environment for programs shown on this host's desktop.

    A tmux server started over SSH has no display variables, or a forwarded X
    display, so the running graphical session's own variables come first.
    """

    env = {key: value for key, value in os.environ.items() if key not in PANE_KEYS}
    if platform.system() != "Linux":
        return env
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    session = _session_environment(env["XDG_RUNTIME_DIR"])
    paths = [*env.get("PATH", "").split(":"), *session.get("PATH", "").split(":")]
    env["PATH"] = ":".join(dict.fromkeys(path for path in paths if path))
    desktop = {key: value for key, value in env.items() if key not in SESSION_KEYS}
    desktop.update((key, session[key]) for key in SESSION_KEYS if key in session)
    for candidate in (desktop, env):
        if _display_running(candidate):
            return candidate
    raise LocalOpenError(f"local mode: no desktop session is running on {platform.node()}")


def _launch(command: list[str], env: dict[str, str]) -> None:
    try:
        # A new session outlives the popup or tmux job that pressed the key.
        process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        raise LocalOpenError(f"local mode: cannot run {Path(command[0]).name}: {exc.strerror}") from exc
    try:
        returncode = process.wait(LAUNCH_GRACE)
    except subprocess.TimeoutExpired:
        return
    if returncode:
        raise LocalOpenError(f"local mode: {Path(command[0]).name} exited with status {returncode}")


def _system_open(target: str, env: dict[str, str]) -> None:
    system = platform.system()
    if system == "Windows":
        command = ["cmd", "/c", "start", "", target]
    else:
        name = "open" if system == "Darwin" else "xdg-open"
        opener = shutil.which(name, path=env.get("PATH"))
        if opener is None:
            raise LocalOpenError(f"local mode: {name} is not installed on {platform.node()}")
        command = [opener, target]
    _launch(command, env)


def _view(path: Path, settings: dict[str, object]) -> None:
    try:
        command = opener_settings.viewer_command(path, settings["pdf_viewer"])
    except ValueError as exc:
        raise LocalOpenError(f"local mode: {exc}") from exc
    env = desktop_environment()
    if command is None:
        _system_open(str(path), env)
    else:
        _launch(command, env)


def _open_vscode(request: dict[str, object], settings: dict[str, object]) -> None:
    path, target_type, line = str(request["path"]), str(request["target_type"]), request.get("line")
    workspace = request.get("workspace_path")
    env = desktop_environment()
    code = shutil.which("code", path=env.get("PATH"))
    if code is None:
        suffix = "".join(f":{value}" for value in (line, request.get("column")) if value is not None)
        _system_open(f"vscode://file{urllib.parse.quote(path, safe='/:._-')}{suffix}", env)
        return
    _launch(opener_settings.vscode_command(
        code, path, target_type, line=line, column=request.get("column"),
        workspace_path=str(workspace) if workspace else None, window=settings[f"vscode_{target_type}_window"],
    ), env)


def open_locally(request: dict[str, object]) -> str:
    """Carry out one Open Request here; return the opener used.

    "tmux" leaves showing the file inline to the caller.
    """

    action = request["action"]
    if action == "open_url":
        url = str(request["url"])
        if urllib.parse.urlparse(url).scheme.lower() not in URL_SCHEMES:
            raise LocalOpenError("local mode: only http and https URLs can be opened")
        _system_open(url, desktop_environment())
        return "browser"
    if action == "open_remote_localhost":
        url = urllib.parse.urlunparse((
            str(request["scheme"]), f"{request['remote_host']}:{request['remote_port']}", str(request["path"]), "",
            str(request["query"]), str(request["fragment"])))
        _system_open(url, desktop_environment())
        return "browser"

    settings = opener_settings.load()[0]
    path = str(request["path"])
    if action == "open_remote_pdf":
        if not request.get("refresh"):  # viewers watch the file themselves
            _view(Path(path), settings)
        return "preview"
    opener = opener_settings.opener_for(settings, path) if request["target_type"] == "file" else "vscode"
    if opener == "tmux" and request.get("inline") is True:
        return "tmux"
    if opener == "download":
        raise LocalOpenError("local mode: this file's rule is Download, and it is already on this machine")
    if opener == "preview":
        suffix = Path(path).suffix.lower()
        if suffix not in opener_settings.PREVIEW_SUFFIXES:
            raise LocalOpenError(f"local preview is not allowed for {suffix or 'extensionless'} files")
        _view(Path(path), settings)
        return "preview"
    _open_vscode(request, settings)
    return "vscode"
