"""Picking a hardware encoder, and getting the movie converted anyway when it does not work."""
import os
import unittest
from pathlib import Path

from shelf2server import encoders
from tests.helpers import AppCase
from tests.test_rip import HANDBRAKE, write_exec

HELP = """   -e, --encoder <string>  Select video encoder:
                               svt_av1
                               x264
                               nvenc_h264
                               nvenc_h265
                               qsv_h264
       --encoder-preset <string>
"""
FOUND = ["nvenc_h264", "nvenc_h265", "qsv_h264"]


class Choosing(unittest.TestCase):
    def test_reads_handbrake_help(self):
        self.assertEqual(encoders.parse_handbrake(HELP), FOUND)
        self.assertEqual(encoders.families(FOUND), ["nvenc", "qsv"])

    def test_keeps_the_codec_and_leaves_special_presets_alone(self):
        self.assertEqual(encoders.choose("auto", FOUND, "Fast 1080p30"), "nvenc_h264")
        self.assertEqual(encoders.choose("auto", FOUND, "H.265 MKV 1080p30"), "nvenc_h265")
        self.assertEqual(encoders.choose("qsv", FOUND, "Fast 1080p30"), "qsv_h264")
        for setting, preset in (("software", "Fast 1080p30"), ("auto", "AV1 MKV 2160p60 4K"), ("auto", "H.265 NVENC 1080p"),
                                ("auto", "Production Standard"), ("vce", "Fast 1080p30")):
            self.assertEqual(encoders.choose(setting, FOUND, preset), "", preset)
        self.assertEqual(encoders.choose("auto", [], "Fast 1080p30"), "")

    def test_ffmpeg_list(self):
        self.assertEqual([e[0] for e in encoders.ffmpeg_available(" V..... h264_amf  AMD\n V..... h264_qsv  Intel")],
                         ["h264_qsv", "h264_amf"])
        self.assertEqual([e[0] for e in encoders.ffmpeg_available("")], ["h264_nvenc"])


@unittest.skipIf(os.name == "nt", "fake tools are POSIX scripts")
class Converting(AppCase):
    def convert(self, broken):
        hb = Path(self.tmp) / "bin" / "HandBrakeCLI"
        hb.parent.mkdir()
        fake = HANDBRAKE.replace('if "--preset-list" in a:', 'if "--help" in a:\n    print("        nvenc_h264"); sys.exit(0)\n' +
                                 ('if "nvenc_h264" in a:\n    sys.exit(3)\n' if broken else "") + 'if "--preset-list" in a:')
        write_exec(hb, fake)
        log = Path(self.tmp) / "hb.log"
        os.environ["FAKE_LOG"] = str(log)
        self.addCleanup(os.environ.pop, "FAKE_LOG", None)
        movies = Path(self.tmp) / "Movies"
        movies.mkdir()
        self.app.config.update({"handbrake_path": str(hb), "movies_dir": str(movies), "subs_auto": False})
        disc = self.app.db.add_disc({"title": "Alien", "year": "1979", "tmdb_id": 348})
        pend = Path(self.tmp) / "pend.mkv"
        pend.write_bytes(b"V" * 100)
        self.app.db.mark_ripped(disc["id"], str(pend))
        self.app.rip.convert(disc["id"], preset="Fast 1080p30")
        job = self.app.rip.wait(60)
        self.assertEqual(job["status"], "done", job)
        return job, log.read_text()

    def test_uses_the_graphics_chip(self):
        job, ran = self.convert(broken=False)
        self.assertEqual(job["encoder"], "nvenc_h264")
        self.assertIn("-e nvenc_h264", ran)

    def test_falls_back_to_the_processor(self):
        job, ran = self.convert(broken=True)
        self.assertEqual(job["encoder"], "software")
        self.assertNotIn("nvenc", ran)       # only the software run got far enough to be logged


if __name__ == "__main__":
    unittest.main()
