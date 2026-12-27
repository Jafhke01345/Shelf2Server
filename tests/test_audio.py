"""Audio normalization tests. ffmpeg and ffprobe are replaced by small scripts: ffprobe lists audio streams as JSON
(adding the normalized one once the file contains the marker) and ffmpeg writes the output file and logs its arguments."""
import json
import os
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.test_rip import RipCase, write_exec
from shelf2server import audio
from shelf2server.audio import AudioError

FFPROBE = r'''#!%(py)s
import json, os, sys
f = sys.argv[-1]
data = open(f, "rb").read()
mode = os.environ.get("AUD_MODE", "two")
st = []
if mode == "two":
    st = [{"index": 1, "codec_name": "ac3", "channels": 6, "tags": {"language": "fre"}, "disposition": {"default": 0}},
          {"index": 2, "codec_name": "ac3", "channels": 6, "tags": {"language": "eng"}, "disposition": {"default": 1}}]
elif mode == "one":
    st = [{"index": 1, "codec_name": "aac", "channels": 2, "disposition": {"default": 1}}]
elif mode == "already":
    st = [{"index": 1, "codec_name": "ac3", "channels": 6, "tags": {"title": "Normalized (-16 LUFS)"}, "disposition": {}}]
if os.environ.get("AUD_PROBE_FAIL"):
    print("moov atom not found"); sys.exit(1)
if b"NORM" in data and mode in ("two", "one") and not os.environ.get("AUD_NO_TRACK"):
    st = st + [{"index": 9, "codec_name": "aac", "channels": 2, "tags": {"title": "Normalized (-16 LUFS)"}, "disposition": {"default": 0}}]
print(json.dumps({"streams": st}))
'''
FFMPEG = r'''#!%(py)s
import os, sys
a = sys.argv[1:]
open(os.environ.get("FAKE_LOG", os.devnull), "a").write("ffmpeg " + "\x1f".join(a) + "\n")
if os.environ.get("AUD_FFMPEG_FAIL"):
    print("Conversion failed!"); sys.exit(1)
src = a[a.index("-i") + 1]
open(a[-1], "wb").write(open(src, "rb").read() + b"NORM")
'''


class AudioCase(RipCase):
    def setUp(self):
        super().setUp()
        write_exec(self.bin / "ffmpeg", FFMPEG)
        write_exec(self.bin / "ffprobe", FFPROBE)
        self.app.config.update({"ffmpeg_path": str(self.bin / "ffmpeg")})
        self.log = Path(self.tmp) / "ff.log"
        self.env(AUD_MODE="two", FAKE_LOG=str(self.log))

    def env(self, **kw):
        e = mock.patch.dict(os.environ, kw)
        e.start()
        self.addCleanup(e.stop)

    def video(self, name="Beetlejuice (1988).mkv"):
        d = self.movies / self.folder
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(b"V" * 100)
        self.app.db.mark_converted(self.disc, "remux", str(d / name))
        return d / name

    def args(self):
        return [l.split("\x1f") for l in self.log.read_text().splitlines()] if self.log.exists() else []


class Pure(unittest.TestCase):
    def test_parse_and_helpers(self):
        s = audio.parse_probe(json.dumps({"streams": [{"index": 1, "codec_name": "ac3", "channels": 6, "tags": {"language": "eng", "title": "Main"}, "disposition": {"default": 1}}]}))
        self.assertEqual((s[0]["language"], s[0]["title"], s[0]["default"], s[0]["channels"]), ("eng", "Main", True, 6))
        self.assertEqual(audio.parse_probe('{"streams": []}'), [])
        self.assertFalse(audio.is_normalized(s))
        self.assertTrue(audio.is_normalized([{"title": "Normalized (-16 LUFS)"}]))
        self.assertEqual(audio.pick_source([{"default": False}, {"default": True}]), 1)
        self.assertEqual(audio.pick_source([{"default": False}]), 0)

    def test_filter_chain_is_the_requested_one_in_order(self):
        names = [p.split("=")[0] for p in audio.CHAIN.split(",")]
        self.assertEqual(names, ["aformat", "dynaudnorm", "loudnorm", "aresample"])
        self.assertIn("loudnorm=I=-16", audio.CHAIN)

    def test_command_adds_a_second_non_default_track_and_keeps_everything_else(self):
        streams = [{"language": "fre", "default": False}, {"language": "eng", "default": True}]
        cmd = audio.build_command("/usr/bin/ffmpeg", Path("/m/A (1) [x].mkv"), Path("/m/A (1) [x].mkv.part"), streams)
        self.assertEqual(cmd[cmd.index("-i") + 1], str(Path("/m/A (1) [x].mkv")))   # one argument, spaces and brackets intact
        self.assertEqual(cmd[cmd.index("-map") + 1], "0")                         # everything is carried over
        self.assertIn("0:a:1", cmd)                                               # the default (English) track is the source
        self.assertEqual(cmd[cmd.index("-c") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a:2") + 1], "aac")                     # new track is output audio stream 2
        self.assertEqual(cmd[cmd.index("-b:a:2") + 1], "192k")
        self.assertEqual(cmd[cmd.index("-filter:a:2") + 1], audio.CHAIN)
        self.assertEqual(cmd[cmd.index("-disposition:a:2") + 1], "0")
        self.assertIn("language=eng", cmd)
        self.assertEqual(cmd[-3:], ["-f", "matroska", str(Path("/m/A (1) [x].mkv.part"))])
        self.assertNotIn("-ac", cmd)


class OneMovie(AudioCase):
    def test_adds_track_and_swaps_file_in(self):
        v = self.video()
        state, note = self.app.audio.run_for_disc(self.disc)
        self.assertEqual(state, "done", note)
        self.assertTrue(v.read_bytes().endswith(b"NORM"))
        self.assertEqual(list(v.parent.glob("*.part")), [])
        d = self.app.db.get_disc(self.disc)
        self.assertTrue(d["norm_at"]); self.assertIn("-16 LUFS", d["norm_note"])
        self.assertEqual(d["video_path"], str(v))

    def test_running_twice_does_nothing_the_second_time(self):
        self.video()
        self.app.audio.run_for_disc(self.disc)
        n = len(self.args())
        state, note = self.app.audio.run_for_disc(self.disc)
        self.assertEqual(state, "done"); self.assertIn("already", note)
        self.assertEqual(len([a for a in self.args() if "-filter:a:2" in a]), 1)   # no second ffmpeg run

    def test_already_normalized_file_is_left_alone(self):
        self.env(AUD_MODE="already")
        v = self.video()
        self.assertEqual(self.app.audio.run_for_disc(self.disc)[0], "done")
        self.assertEqual(v.read_bytes(), b"V" * 100)
        self.assertEqual(self.args(), [])

    def test_ffmpeg_failure_keeps_the_original(self):
        self.env(AUD_FFMPEG_FAIL="1")
        v = self.video()
        state, note = self.app.audio.run_for_disc(self.disc)
        self.assertEqual(state, "failed"); self.assertIn("Conversion failed", note)
        self.assertEqual(v.read_bytes(), b"V" * 100)
        self.assertEqual(list(v.parent.glob("*.part")), [])
        self.assertIsNone(self.app.db.get_disc(self.disc)["norm_at"])

    def test_new_track_missing_means_no_swap(self):
        self.env(AUD_NO_TRACK="1")
        v = self.video()
        state, note = self.app.audio.run_for_disc(self.disc)
        self.assertEqual(state, "failed"); self.assertIn("original was left alone", note)
        self.assertEqual(v.read_bytes(), b"V" * 100)
        self.assertEqual(list(v.parent.glob("*.part")), [])

    def test_unreadable_video(self):
        self.env(AUD_PROBE_FAIL="1")
        self.video()
        self.assertIn("could not read", self.app.audio.run_for_disc(self.disc)[1])

    def test_silent_video(self):
        self.env(AUD_MODE="silent")
        self.video()
        state, note = self.app.audio.run_for_disc(self.disc)
        self.assertEqual(state, "none"); self.assertIn("no audio", note)

    def test_non_mkv_is_skipped(self):
        self.video("Beetlejuice (1988).mp4")
        self.assertEqual(self.app.audio.run_for_disc(self.disc)[0], "none")

    def test_no_video_found(self):
        self.app.db.mark_converted(self.disc, "remux", "")
        self.assertEqual(self.app.audio.run_for_disc(self.disc)[0], "none")

    def test_not_enough_disk_space(self):
        self.video()
        with mock.patch("shelf2server.audio.shutil.disk_usage", return_value=mock.Mock(free=10)):
            state, note = self.app.audio.run_for_disc(self.disc)
        self.assertEqual(state, "failed"); self.assertIn("free space", note)

    def test_spaces_and_brackets_in_folder_names(self):
        v = self.video("Beetlejuice (1988) [tmdbid-605].mkv")
        self.assertEqual(self.app.audio.run_for_disc(self.disc)[0], "done")
        self.assertIn(str(v), self.args()[0])

    def test_converting_again_clears_the_flag(self):
        self.video()
        self.app.audio.run_for_disc(self.disc)
        self.app.db.mark_converted(self.disc, "remux", "/x.mkv")
        self.assertIsNone(self.app.db.get_disc(self.disc)["norm_at"])


class Settings(AudioCase):
    def test_off_switch(self):
        self.video()
        self.app.config.update({"audio_norm_enabled": False})
        with self.assertRaises(AudioError):
            self.app.audio.start()
        self.assertEqual(self.app.audio.run_for_disc(self.disc)[0], "failed")
        self.assertEqual(self.args(), [])
        self.assertFalse(self.app.audio.tools_public()["audio_norm"])

    def test_missing_ffmpeg(self):
        self.app.config.update({"ffmpeg_path": "/nowhere/ffmpeg"})
        self.assertFalse(self.app.audio.tools_public()["ffmpeg"])
        with self.assertRaises(AudioError) as cm:
            self.app.audio.start([self.disc])
        self.assertIn("FFmpeg", str(cm.exception))

    def test_nothing_runs_by_itself(self):
        self.video()
        self.app.audio.wait(1)
        self.assertEqual(self.args(), [])
        self.assertIsNone(self.app.db.get_disc(self.disc)["norm_at"])


class Batch(AudioCase):
    def test_batch_does_every_waiting_movie_and_reports(self):
        self.video()
        b = self.app.db.add_disc({"title": "Alien", "year": "1979", "upc": "012345678905", "folder": "Alien (1979)"})
        self.app.db.mark_converted(b["id"], "remux", "")
        self.app.audio.start(); self.app.audio.wait()
        job = self.app.audio.status()["job"]
        self.assertEqual((job["status"], job["total"], job["added"], job["none"]), ("done", 2, 1, 1))
        self.assertTrue(any("Alien" in p for p in job["problems"]))
        self.assertEqual([d["title"] for d in self.app.db.waiting_for_norm()], ["Alien"])


class Api(AudioCase):
    def setUp(self):
        super().setUp()
        from tests.test_web import Client
        from shelf2server.web import make_server
        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = Client(self.srv.server_address[1])

    def test_status_start_cancel_and_state(self):
        self.video()
        st, body, _ = self.c.call("GET", "/api/audio")
        self.assertTrue(body["tools"]["ffmpeg"])
        self.assertEqual(self.c.call("POST", "/api/audio/start", {"disc_id": self.disc})[0], 200)
        self.app.audio.wait()
        st, state, _ = self.c.call("GET", "/api/state")
        self.assertTrue(state["rip"]["ffmpeg"]); self.assertTrue(state["rip"]["audio_norm"])
        st, lst, _ = self.c.call("GET", "/api/discs")
        self.assertTrue(lst["discs"][0]["norm_at"])
        self.assertEqual(self.c.call("POST", "/api/audio/cancel", {})[0], 200)

    def test_errors(self):
        self.assertEqual(self.c.call("POST", "/api/audio/start", {"disc_id": 9999})[0], 404)
        self.assertEqual(self.c.call("POST", "/api/audio/start", {"disc_id": "x"})[0], 400)
        self.app.config.update({"audio_norm_enabled": False})
        st, body, _ = self.c.call("POST", "/api/audio/start", {})
        self.assertEqual(st, 400); self.assertIn("turned off", body["error"])

    def test_settings_roundtrip(self):
        self.c.call("PUT", "/api/config", {"audio_norm_enabled": False, "ffmpeg_path": "/usr/bin/ffmpeg"})
        self.assertFalse(self.app.config.get("audio_norm_enabled"))
        self.assertEqual(self.app.config.get("ffmpeg_path"), "/usr/bin/ffmpeg")



@unittest.skipUnless(__import__("shutil").which("ffmpeg") and __import__("shutil").which("ffprobe"), "needs real ffmpeg and ffprobe")
class RealFfmpeg(AudioCase):
    """Runs the real programs on a generated 5.1 + stereo movie with a space-and-bracket folder name."""
    def test_real_track_is_added_and_the_rest_is_kept(self):
        import subprocess
        self.app.config.update({"ffmpeg_path": ""})
        d = self.movies / "Beetlejuice (1988) [tmdbid-605]"
        d.mkdir(parents=True)
        v = d / "Beetlejuice (1988) [tmdbid-605].mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=3",
                        "-f", "lavfi", "-i", "sine=frequency=300:duration=3,aformat=channel_layouts=5.1",
                        "-map", "0", "-map", "1", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", "-metadata:s:a:0", "language=eng", "-disposition:a:0", "default", str(v)], check=True)
        self.app.db.mark_converted(self.disc, "remux", str(v))
        state, note = self.app.audio.run_for_disc(self.disc)
        self.assertEqual(state, "done", note)
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,channels:stream_tags=title:stream_disposition=default",
                              "-of", "json", str(v)], capture_output=True, text=True).stdout
        streams = json.loads(out)["streams"]
        self.assertEqual([s["codec_type"] for s in streams], ["video", "audio", "audio"])
        self.assertEqual((streams[1]["codec_name"], streams[1]["channels"], streams[1]["disposition"]["default"]), ("ac3", 6, 1))
        self.assertEqual((streams[2]["codec_name"], streams[2]["channels"], streams[2]["disposition"]["default"]), ("aac", 2, 0))
        self.assertEqual(streams[2]["tags"]["title"], audio.TRACK_TITLE)
        self.assertEqual(list(d.glob("*.part")), [])


if __name__ == "__main__":
    unittest.main()
