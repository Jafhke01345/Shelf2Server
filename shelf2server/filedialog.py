"""The desktop's own "open file" and "choose folder" windows, for someone sitting at the machine the server runs on."""
import os
import shutil
import subprocess
import sys
import threading

_open = threading.Lock()

_WINDOWS = (
    "Add-Type -AssemblyName System.Windows.Forms;"
    "$o = New-Object System.Windows.Forms.Form; $o.TopMost = $true;"
    "if ($env:S2S_FOLDER) { $d = New-Object System.Windows.Forms.FolderBrowserDialog; $d.SelectedPath = $env:S2S_START;"
    " if ($d.ShowDialog($o) -eq 'OK') { [Console]::Out.Write($d.SelectedPath) } else { exit 1 } }"
    " else { $d = New-Object System.Windows.Forms.OpenFileDialog; $d.InitialDirectory = $env:S2S_START;"
    " $d.Filter = 'Videos|' + $env:S2S_FILTER;"
    " if ($d.ShowDialog($o) -eq 'OK') { [Console]::Out.Write($d.FileName) } else { exit 1 } }")


class DialogUnavailable(Exception):
    pass


def command(folder, start, types, env=None, platform=None, which=shutil.which):
    """(argv, extra environment) for this desktop's file window. Paths are arguments, never shell text."""
    env = os.environ if env is None else env
    platform = platform or sys.platform
    globs = ["*" + t for t in types]
    if platform == "darwin":
        script = 'on run argv\nPOSIX path of (choose %s default location (POSIX file (item 1 of argv)))\nend run' % (
            "folder" if folder else "file")
        return ["osascript", "-e", script, start], {}
    if platform == "win32":
        return ["powershell", "-NoProfile", "-STA", "-Command", _WINDOWS], {
            "S2S_FOLDER": "1" if folder else "", "S2S_START": start, "S2S_FILTER": ";".join(globs)}
    if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        raise DialogUnavailable("The server is not running in a desktop session")
    tools = ["kdialog", "zenity"]
    if "KDE" not in env.get("XDG_CURRENT_DESKTOP", "").upper():
        tools.reverse()
    for tool in tools:
        if not which(tool):
            continue
        if tool == "kdialog":
            if folder:
                return ["kdialog", "--getexistingdirectory", start], {}
            return ["kdialog", "--getopenfilename", start, "Videos (%s)" % " ".join(globs)], {}
        args = ["zenity", "--file-selection", "--filename=" + os.path.join(start, "")]
        return args + (["--directory"] if folder else ["--file-filter=Videos | " + " ".join(globs)]), {}
    raise DialogUnavailable("Install kdialog (KDE) or zenity to use your system's file window")


def choose(folder, start, types):
    """The chosen path, or "" when the window was closed without choosing."""
    argv, extra = command(folder, start, types)
    if not _open.acquire(blocking=False):
        raise DialogUnavailable("A file window is already open")
    try:
        done = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=900,
                              env=dict(os.environ, **extra), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DialogUnavailable("Could not open the file window: %s" % exc)
    finally:
        _open.release()
    if done.returncode == 1 or (done.returncode and "-128" in done.stderr):
        return ""
    if done.returncode:
        raise DialogUnavailable("The file window failed: %s" % done.stderr.strip()[-200:])
    return done.stdout.rstrip("\r\n")
