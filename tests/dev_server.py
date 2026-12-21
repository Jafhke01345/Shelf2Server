"""Run the full app against a fake internet (no keys or network needed): python -m tests.dev_server [port]
Handy for trying the UI and for the browser smoke test."""
import os
import sys
import tempfile

from tests.helpers import FakeWeb
from shelf2server import branding
from shelf2server.app import App
from shelf2server.web import make_server

if __name__ == "__main__":
    if os.environ.get("DEV_DONATE"):
        branding.DONATIONS.append({"coin": "Bitcoin", "symbol": "BTC", "address": "bc1qexampleexampleexampleexample0000"})
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8123
    app = App(tempfile.mkdtemp(), fetch=FakeWeb(), sleep=lambda s: None)
    app.config.update({"tmdb_api_key": "k" * 32, "upc_min_interval": 0, "movies_dir": tempfile.mkdtemp()})
    app.limiter.interval = 0
    if os.environ.get("DEV_RIP"):  # fake makemkvcon/HandBrakeCLI so the Rip tab can be tried without a disc
        from pathlib import Path
        from tests.test_rip import HANDBRAKE, MAKEMKV, write_exec
        b = Path(tempfile.mkdtemp())
        write_exec(b / "makemkvcon", MAKEMKV)
        write_exec(b / "HandBrakeCLI", HANDBRAKE)
        from tests.test_subs import MKVEXTRACT, MKVMERGE
        write_exec(b / "mkvmerge", MKVMERGE)
        write_exec(b / "mkvextract", MKVEXTRACT)
        app.config.update({"mkvmerge_path": str(b / "mkvmerge"), "mkvextract_path": str(b / "mkvextract")})
        movies = Path(app.config.get("movies_dir"))
        (movies / "Existing (1990)").mkdir()
        (movies / "Existing (1990)" / "e.mkv").write_bytes(b"v")
        app.fetch.jellyfin_items["Movie"] = [{"Name": "Beetlejuice", "ProductionYear": 1988, "ProviderIds": {"Tmdb": "605"},
                                              "Path": str(movies / "Existing (1990)" / "e.mkv")}]
        app.config.update({"jellyfin_url": "http://jf.local:8096", "jellyfin_api_key": "jfkey"})
        app.config.update({"makemkvcon_path": str(b / "makemkvcon"), "handbrake_path": str(b / "HandBrakeCLI")})
    if os.environ.get("DEV_DEMO"):  # a few discs with generated placeholder posters, for screenshots
        from PIL import Image, ImageDraw
        demo = [("Beetlejuice", 1988, 603, (120, 40, 160), "done"), ("Blade Runner", 1982, 78, (200, 90, 30), "done"),
                ("Dune", 2021, 438631, (190, 150, 90), "pending"), ("Alien", 1979, 348, (20, 90, 70), "new"),
                ("The Thing", 1982, 1091, (30, 110, 180), "done"), ("Back to the Future", 1985, 105, (210, 60, 60), "done")]
        for n, (title, year, tid, col, state) in enumerate(demo):
            name = "demo%d.jpg" % n
            im = Image.new("RGB", (300, 450), col)
            dr = ImageDraw.Draw(im)
            for y in range(450):
                dr.line([(0, y), (300, y)], fill=tuple(int(c * (1 - y / 700)) for c in col))
            dr.ellipse([90, 120, 210, 240], outline=(255, 255, 255), width=4)
            dr.text((20, 380), title.upper(), fill=(255, 255, 255))
            im.save(os.path.join(app.data_dir, "posters", name))
            d = app.db.add_disc({"title": title, "year": str(year), "tmdb_id": tid, "poster_path": "/" + name, "upc": "0000000%05d" % n})
            if state != "new":
                app.db.mark_ripped(d["id"], "/nowhere")
            if state == "done":
                app.db.mark_converted(d["id"], "Fast 1080p30")
            if state != "new" or n == 3:
                app.db.mark_exported(d["id"])
            if state == "done":
                app.db.set_jellyfin_flags({("movie", tid)})
    if os.environ.get("DEV_AUDIO"):  # fake ffmpeg/ffprobe and a real (tiny) video file for the first demo movie
        from pathlib import Path
        from tests.test_audio import FFMPEG, FFPROBE
        from tests.test_rip import write_exec
        b = Path(tempfile.mkdtemp())
        write_exec(b / "ffmpeg", FFMPEG)
        write_exec(b / "ffprobe", FFPROBE)
        os.environ["AUD_MODE"] = "two"
        app.config.update({"ffmpeg_path": str(b / "ffmpeg")})
        for disc in app.db.all_discs():
            if disc["converted_at"]:
                v = b / (disc["title"] + ".mkv")
                v.write_bytes(b"V" * 100)
                app.db.mark_converted(disc["id"], "remux", str(v))
    if os.environ.get("DEV_PRICES"):  # fake CompSniper so prices can be tried without keys
        app.config.update({"compsniper_key": "cs_dev"})
        for t, y, v in (("Beetlejuice", 1988, (6, 8, 9, 11)), ("Blade Runner", 1982, (9, 12, 14)), ("Dune", 2021, (5, 6, 8)), ("Alien", 1979, (12, 15, 18)),
                        ("The Thing", 1982, (14, 19, 22)), ("Back to the Future", 1985, (7, 9, 10))):
            app.fetch.cs_items["%s %d DVD" % (t, y)] = [{"soldPrice": x, "soldCurrency": "USD", "endedAt": "2026-12-%02dT12:00:00Z" % (n + 1), "condition": "Pre-Owned",
                                                          "title": t + " DVD", "url": "https://www.ebay.com/itm/%d" % (n + 1)} for n, x in enumerate(v)]
    if os.environ.get("DEV_TIDY"):  # loose movies and subtitles in the Movies folder, to try Tidy folders
        from pathlib import Path
        movies = Path(app.config.get("movies_dir"))
        for n in ("The Matrix (1999).mkv", "The Matrix (1999).en.srt", "The Matrix (1999)-poster.jpg", "Home Video 2019.mp4"):
            (movies / n).write_bytes(b"x")
    if os.environ.get("DEV_MODE") != "fresh":
        app.config.update({"ui_mode": os.environ.get("DEV_MODE", "advanced"), "setup_done": True})
    srv = make_server(app, "127.0.0.1", port)
    print("ready", port, flush=True)
    srv.serve_forever()
