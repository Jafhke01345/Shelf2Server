import os
import unittest
from pathlib import Path
from unittest.mock import patch

from shelf2server import filedialog
from shelf2server.restoration import RestorationError
from tests.helpers import AppCase

TYPES = (".mkv", ".mp4")
KDE = {"DISPLAY": ":0", "XDG_CURRENT_DESKTOP": "KDE"}


class Commands(unittest.TestCase):
    def cmd(self, folder=False, env=KDE, platform="linux", have=("kdialog", "zenity")):
        return filedialog.command(folder, "/m", TYPES, env=env, platform=platform, which=lambda t: t in have)[0]

    def test_each_desktop_gets_its_own_window(self):
        self.assertEqual(self.cmd()[:3], ["kdialog", "--getopenfilename", "/m"])
        self.assertEqual(self.cmd(folder=True)[:2], ["kdialog", "--getexistingdirectory"])
        self.assertEqual(self.cmd(env={"WAYLAND_DISPLAY": "w", "XDG_CURRENT_DESKTOP": "GNOME"})[0], "zenity")
        self.assertEqual(self.cmd(have=("zenity",))[0], "zenity")
        self.assertEqual(self.cmd(platform="darwin")[0], "osascript")
        self.assertEqual(self.cmd(platform="win32")[0], "powershell")
        for env, have in (({}, ("kdialog",)), (KDE, ())):
            with self.assertRaises(filedialog.DialogUnavailable):
                self.cmd(env=env, have=have)


@unittest.skipIf(os.name == "nt", "shell stand-in")
class Choosing(unittest.TestCase):
    def run_as(self, script):
        with patch.object(filedialog, "command", lambda *a: (["sh", "-c", script], {})):
            return filedialog.choose(False, "/", TYPES)

    def test_result_cancel_and_failure(self):
        self.assertEqual(self.run_as("echo '/a b/c.mkv'"), "/a b/c.mkv")
        self.assertEqual(self.run_as("exit 1"), "")
        with self.assertRaises(filedialog.DialogUnavailable):
            self.run_as("echo broken >&2; exit 3")


class PickedFiles(AppCase):
    def test_only_a_picked_file_may_come_from_outside_the_library(self):
        (Path(self.tmp) / "Movies").mkdir()
        self.app.config.update({"movies_dir": str(Path(self.tmp) / "Movies")})
        video = Path(self.tmp).resolve() / "download.mp4"
        video.write_bytes(b"x")
        r = self.app.restoration
        with patch.object(r, "tools", lambda: {"ffmpeg": "f", "ffprobe": "p", "video2x": "v"}), patch.object(r, "_work"):
            with self.assertRaises(RestorationError):
                r.start(str(video))
            r.picked.add(str(video))
            self.assertEqual(r.start(str(video))["source"], str(video))
