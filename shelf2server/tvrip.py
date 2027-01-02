"""TV discs: rip the episode-length titles, work out which episode each one is, and file them once a person agrees.

Evidence, strongest first: an episode name in the video's own metadata or on a title card in its frames (checked
here against TMDB's list), then the AI's reading of the plot from the frames, then running time and disc order.
Nothing is named or moved into the TV folder until someone confirms the list.
"""
import base64
import difflib
import glob
import json
import logging
import os
import re
import shutil
import statistics
import subprocess
import threading
from collections import deque
from pathlib import Path

from .ai import AIError
from .cleaning import normalize
from .jellyfin import ExportError, root_for
from .rip import PRESET_RE, PROBLEM_RE, RipError, eject, parse_line
from .sources import SourceError

log = logging.getLogger("shelf2server.tv")
EPISODE_FILE = re.compile(r"s(\d{1,2})[ ._-]?e(\d{1,3})(?:-e?(\d{1,3}))?", re.I)
CARD_TIMES = ((20, 60, 100, 150), (210, 270, 330))      # seconds: where episode title cards usually are


# ---------------------------------------------------------------- pure helpers
def season_from_label(label):
    """"I_DREAM_OF_JEANNIE_S2_D1" -> 2, or 0 when the disc label does not say."""
    m = re.search(r"(?:SEASON[ _-]*|(?<![A-Z])S)(\d{1,2})(?!\d)", str(label or "").upper())
    return int(m.group(1)) if m else 0


def episode_titles(titles, runtimes):
    """The titles on a disc that look like episodes: long enough, and not the "play all" title."""
    usual = statistics.median([r for r in runtimes if r]) * 60 if any(runtimes) else 0
    if not usual:
        longish = [t["seconds"] for t in titles if t["seconds"] >= 15 * 60]
        usual = statistics.median(longish) if longish else 0
    if not usual:
        return []
    rows = [t for t in titles if t["seconds"] >= usual * 0.7]
    if len(rows) > 2:
        total = sum(t["seconds"] for t in rows)
        rows = [t for t in rows if not (t["seconds"] >= usual * 1.8 and abs((total - t["seconds"]) - t["seconds"]) <= t["seconds"] * 0.15)]
    return sorted((t for t in rows if t["seconds"] <= usual * 2.6), key=lambda t: t["id"])


def by_order(items, episodes, first):
    """A starting proposal from disc order: consecutive episodes, a double-length title taking two."""
    numbers = [e["number"] for e in episodes]
    runtime = {e["number"]: e["runtime"] for e in episodes}
    at = next((n for n, num in enumerate(numbers) if num >= first), len(numbers))
    for item in items:
        if at >= len(numbers):
            item.update(episode=0, last=0, how="no episode left in this season", sure=False)
            continue
        num = numbers[at]
        want = (runtime.get(num) or 0) * 60
        double = want and item["seconds"] >= want * 1.7 and at + 1 < len(numbers)
        fits = not want or abs(item["seconds"] - want * (2 if double else 1)) <= max(300, want * 0.15)
        item.update(episode=num, last=numbers[at + 1] if double else 0,
                    how="disc order%s" % (" and running time" if fits and want else ""), sure=False)
        at += 2 if double else 1
    return items


def name_match(text, episodes):
    """The one episode whose name is this text (allowing small reading mistakes), or 0."""
    seen = normalize(text)
    if len(seen) < 4:
        return 0
    scored = sorted(((difflib.SequenceMatcher(None, seen, normalize(e["name"])).ratio(), e["number"]) for e in episodes
                     if e["name"] and not re.match(r"episode \d+$", e["name"], re.I)), reverse=True)
    if not scored or scored[0][0] < 0.85 or (len(scored) > 1 and scored[1][0] > scored[0][0] - 0.05):
        return 0
    return scored[0][1]


def present_episodes(series_dir, season):
    have = set()
    folder = Path(series_dir) / ("Season %02d" % season)
    for p in folder.glob("*") if folder.is_dir() else []:
        m = EPISODE_FILE.search(p.name)
        if m and int(m.group(1)) == season and p.suffix.lower() in (".mkv", ".mp4", ".m4v"):
            have.update(range(int(m.group(2)), int(m.group(3) or m.group(2)) + 1))
    return have


# ---------------------------------------------------------------- the service
class TvService:
    def __init__(self, app):
        self.app = app
        self.lock = threading.RLock()      # a disc being ripped and another being filed share one list

    # -- where things are ------------------------------------------------------------
    def _manifest_path(self, disc_id):
        return Path(self.app.data_dir) / "tv" / ("%d.json" % int(disc_id))

    def batches(self, disc_id):
        """The ripped discs of this series that are waiting to be checked or filed, oldest first."""
        try:
            data = json.loads(self._manifest_path(disc_id).read_text(encoding="utf-8"))
            if "items" in data:                       # saved by the first version: one disc only
                data = {"batches": [dict(data, id=1)]}
            return list(data["batches"])
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _put(self, disc_id, batch):
        """Save one disc's list without touching the others; an emptied one goes away with its files."""
        with self.lock:
            others = [b for b in self.batches(disc_id) if b["id"] != batch["id"]]
            if batch["items"]:
                others.append(batch)
            else:
                shutil.rmtree(self._folder(disc_id, batch["id"]), ignore_errors=True)
            path = self._manifest_path(disc_id)
            if not others:
                try:
                    path.unlink()
                except OSError:
                    pass
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"batches": sorted(others, key=lambda b: b["id"])}), encoding="utf-8")
            os.replace(str(tmp), str(path))

    def _folder(self, disc_id, batch_id):
        return self.app.rip._staging_root() / "pending" / ("tv-%d" % disc_id) / ("disc-%d" % batch_id)

    def _in_use(self, disc_id):
        return {j.get("batch") for j in self.app.rip.active_jobs() if j["disc_id"] == disc_id and j["mode"] in ("tvrip", "tvfile")}

    def manifest(self, disc_id):
        """The oldest disc that is ready to be checked, or None."""
        busy = self._in_use(int(disc_id))
        return next((b for b in self.batches(disc_id) if b["id"] not in busy), None)

    def _spoken_for(self, disc_id, season, skip=None):
        """Episode numbers other ripped discs of this series already claim."""
        taken = set()
        for b in self.batches(disc_id):
            if b["id"] != skip and b["season"] == season:
                taken.update(i["episode"] for i in b["items"] if i.get("episode"))
        for j in self.app.rip.active_jobs():
            if j["disc_id"] == disc_id and j["mode"] == "tvfile" and j.get("season") == season and j.get("batch") != skip:
                for p in j["plan"]:
                    if p["use"] == "episode":
                        taken.update(range(p["first"], p["last"] + 1))
        return taken

    def _disc(self, disc_id):
        disc = self.app.db.get_disc(int(disc_id))
        if not disc or disc["kind"] != "tv":
            raise RipError("Choose a TV series from your Library")
        if not disc.get("tmdb_id") or not disc.get("folder"):
            raise RipError("Match this series to TMDB first, so the episodes are known")
        try:
            root = root_for(self.app.config, "tv").resolve()
        except ExportError as exc:
            raise RipError(str(exc))
        series = (root / disc["folder"]).resolve()
        if series.parent != root:
            raise RipError("Refusing to write outside the TV folder")
        return disc, series

    def episodes(self, disc, season):
        try:
            rows = self.app.tmdb().season(disc["tmdb_id"], season)
        except SourceError as exc:
            raise RipError("TMDB: %s" % exc)
        if not rows:
            raise RipError("TMDB has no episodes for season %d" % season)
        return rows

    def status(self, disc_id, season=None):
        disc, series = self._disc(disc_id)
        data = self.manifest(disc["id"])
        busy = self._in_use(disc["id"])
        out = {"disc": {"id": disc["id"], "title": disc["title"], "year": disc["year"]}, "pending": data, "episodes": [], "have": [],
               "waiting": len([b for b in self.batches(disc["id"]) if b["id"] not in busy])}
        season = data["season"] if data else season
        if season is not None:
            out["season"] = season
            out["episodes"] = [{"number": e["number"], "name": e["name"], "runtime": e["runtime"]} for e in self.episodes(disc, season)]
            out["have"] = sorted(present_episodes(series, season))
        return out

    # -- step 1: rip and identify ------------------------------------------------------
    def start_rip(self, disc_id, season=None, drive=None):
        disc, series = self._disc(disc_id)
        rip = self.app.rip
        mk = rip._need_makemkv()
        cfg = self.app.config
        try:
            drive = int(cfg.get("rip_drive") if drive in (None, "") else drive)
            season = None if season in (None, "") else int(season)
        except (TypeError, ValueError):
            raise RipError("Invalid drive or season")
        if not 0 <= drive <= 99 or (season is not None and not 0 <= season <= 99):
            raise RipError("Invalid drive or season")
        with self.lock:
            batch = 1 + max([b["id"] for b in self.batches(disc["id"])]
                            + [j.get("batch") or 0 for j in rip.active_jobs() if j["disc_id"] == disc["id"]] + [0])
            job = rip._new_job("tvrip", disc, drive=drive, season=season, batch=batch)
        rip.spawn(job, disc, mk)
        return dict(job)

    def work(self, job, disc, mk):
        """Called from the rip worker thread. Returns the message for the finished job."""
        return self._rip_disc(job, disc, mk) if job["mode"] == "tvrip" else self._file(job, disc)

    def _rip_disc(self, job, disc, mk):
        rip = self.app.rip
        _, series = self._disc(disc["id"])
        rip._set(job, status="scanning", stage="Reading disc", message="Reading titles from the disc")
        info = rip.titles(job["drive"])
        known, release = self.app.discdb.identify(disc.get("tmdb_id"), "tv", info["titles"])
        seasons = [w["season"] for w in known.values() if w["type"].lower() == "episode" and w["season"]]
        season = job["season"] if job["season"] is not None else (
            max(set(seasons), key=seasons.count) if seasons else season_from_label(info["disc_name"]) or 1)
        episodes = self.episodes(disc, season)
        chosen = episode_titles(info["titles"], [e["runtime"] for e in episodes])
        if known:
            # The catalogue knows better than running time which titles are episodes, and finds the special features.
            wanted = {n for n, w in known.items() if w["type"].lower() in ("episode", "extra", "deletedscene")}
            wanted |= {t["id"] for t in chosen if t["id"] not in known}
            chosen = sorted((t for t in info["titles"] if t["id"] in wanted), key=lambda t: t["id"])
        if not chosen:
            raise RipError("No episode-length titles found on this disc")
        folder = self._folder(disc["id"], job["batch"])
        folder.mkdir(parents=True, exist_ok=True)
        need = sum(t["size"] for t in chosen) * 1.1
        free = shutil.disk_usage(folder).free
        if free < need:
            raise RipError("Not enough free space in %s: need about %.1f GB, have %.1f GB." % (folder.parent, need / 1e9, free / 1e9))
        data = {"id": job["batch"], "season": season, "disc_name": info["disc_name"], "items": []}
        stage = rip._stage(job)
        for n, title in enumerate(chosen):
            rip._check_cancel(job)
            rip._set(job, status="ripping", stage="Ripping title %d of %d" % (n + 1, len(chosen)), percent=round(n * 80.0 / len(chosen), 1))
            problems = deque(maxlen=3)

            def on_mk(line, n=n, problems=problems):
                tag, f = parse_line(line)
                if tag == "PRGV" and len(f) >= 3 and f[1].isdigit() and f[2].isdigit() and int(f[2]):
                    rip._set(job, percent=round((n + min(1.0, int(f[1]) / int(f[2]))) * 80.0 / len(chosen), 1))
                elif tag == "MSG" and len(f) >= 4 and PROBLEM_RE.search(f[3]):
                    problems.append(f[3])

            rc, tail = rip._exec(job, [mk, "-r", "--cache=256", "--progress=-same", "mkv", "disc:%d" % job["drive"], str(title["id"]), str(stage)], on_mk)
            made = sorted(stage.glob("*.mkv"), key=lambda p: p.stat().st_size, reverse=True)
            if rc != 0 or not made:
                raise RipError("MakeMKV did not produce title %d (%s)" % (title["id"], ("; ".join(problems) or (tail[-1] if tail else "no output"))[:200]))
            dest = folder / ("title_%02d.mkv" % title["id"])
            shutil.move(str(made[0]), str(dest))
            for extra in made[1:]:
                extra.unlink()
            data["items"].append({"title": title["id"], "seconds": title["seconds"], "name": title["name"], "file": str(dest), "thumb": ""})
            have = present_episodes(series, season) | self._spoken_for(disc["id"], season, skip=data["id"])
            by_order(data["items"], episodes, max(have) + 1 if have else 1)
            self._apply_catalogue(data, known, release, episodes)
            self._put(disc["id"], data)         # after every title: a failure never loses what is already ripped
        if self.app.config.get("rip_auto_eject"):
            eject(rip.drive_device(job["drive"]))
        rip._set(job, ripped=True)              # the drive is free for the next disc while this one is identified
        self.identify(job, disc, data, episodes)
        self._put(disc["id"], data)
        return "%d titles ripped. Check the episode list, then file them." % len(data["items"])

    @staticmethod
    def _apply_catalogue(data, known, release, episodes):
        numbers = {e["number"] for e in episodes}
        for item in data["items"]:
            what = known.get(item["title"])
            if not what:
                continue
            kind = what["type"].lower()
            if kind == "episode" and what["season"] == data["season"] and what["episode"] in numbers:
                item.update(episode=what["episode"], last=what["last"] if what["last"] > what["episode"] else 0,
                            how="TheDiscDB lists this disc (%s)" % release, sure=True, listed=True)
            elif kind == "episode":
                item.update(episode=0, last=0, sure=False, listed=True,
                            how="TheDiscDB says this is season %d episode %d" % (what["season"], what["episode"]))
            else:
                item.update(use="extra", episode=0, last=0, sure=True, listed=True, label=what["name"],
                            how="TheDiscDB: special feature%s" % (", \"%s\"" % what["name"] if what["name"] else ""))

    # -- telling episodes apart -----------------------------------------------------------
    def _still(self, video, at, path, width):
        ffmpeg = self.app.audio.tools().get("ffmpeg")
        if not ffmpeg:
            return None
        try:
            subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", str(at), "-i", str(video), "-frames:v", "1", "-vf", "scale=%d:-2" % width, str(path)],
                           capture_output=True, timeout=120, check=True)
            return "data:image/jpeg;base64," + base64.b64encode(Path(path).read_bytes()).decode("ascii")
        except (OSError, subprocess.SubprocessError):
            return None

    def identify(self, job, disc, data, episodes):
        """Improve the disc-order guess with what each file itself says."""
        rip = self.app.rip
        scratch = self._manifest_path(disc["id"]).parent
        use_ai = self.app.ai.enabled()
        for n, item in enumerate(data["items"]):
            rip._check_cancel(job)
            rip._set(job, status="scanning", stage="Identifying episode %d of %d" % (n + 1, len(data["items"])),
                     percent=round(80 + n * 20.0 / len(data["items"]), 1))
            still = scratch / ("%d-%d.jpg" % (disc["id"], item["title"]))
            item["thumb"] = self._still(item["file"], min(90, item["seconds"] // 4), still, 240) or ""
            if item.get("listed"):              # the catalogue has said what this one is
                if still.exists():
                    still.unlink()
                continue
            found, how = 0, ""
            _, tag = self.app.tidy.probe(item["file"])
            for text, where in ((tag, "the video's title tag"), (item["name"], "the disc's title name")):
                found = name_match(text, episodes)
                if found:
                    how = "%s names it" % where
                    break
            stills = []
            if not found and use_ai:
                try:
                    for times in CARD_TIMES:
                        batch = [s for s in (self._still(item["file"], t, still, 640) for t in times if t < item["seconds"]) if s]
                        stills += batch
                        card = self.app.ai.title_card(batch) if batch else ""
                        found = name_match(card, episodes)
                        if found:
                            how = "title card reads \"%s\"" % card
                            break
                    if not found and stills:
                        guess = self.app.ai.match_episode(stills[:4], disc["title"], episodes)
                        if guess and guess == item["episode"]:
                            item["how"] += ", and the AI agrees from the picture"
                            item["sure"] = True
                        elif guess:
                            item["how"] += ". The AI thinks it may be episode %d: check" % guess
                except AIError as exc:
                    log.info("tv: AI helper: %s", exc)
                    use_ai = False
            if still.exists():
                still.unlink()
            if found:
                item.update(episode=found, last=0, how=how, sure=True)
        taken = [i["episode"] for i in data["items"] if i["episode"]]
        for item in data["items"]:
            if item["episode"] and taken.count(item["episode"]) > 1:
                item["sure"] = False
                item["how"] += ". Another title has the same episode: check"

    # -- step 2: file what was confirmed -----------------------------------------------------
    def start_file(self, disc_id, choices, remux=None):
        """choices: [{"title": n, "use": "episode"|"extra"|"discard", "episode": n, "last": n}]"""
        disc, series = self._disc(disc_id)
        data = self.manifest(disc["id"])
        if not data:
            raise RipError("Nothing is waiting for this series")
        cfg = self.app.config
        remux = cfg.get("rip_remux_only") if remux is None else bool(remux)
        preset = (cfg.get("rip_preset") or "").strip()
        if not remux and (not self.app.rip.tools()["handbrake"] or not PRESET_RE.match(preset)):
            raise RipError("Choose a HandBrake preset in Settings, or keep the episodes as ripped")
        items = {i["title"]: i for i in data["items"]}
        plan, used = [], present_episodes(series, data["season"])
        for j in self.app.rip.active_jobs():      # and what is being filed right now
            if j["disc_id"] == disc["id"] and j["mode"] == "tvfile" and j["season"] == data["season"]:
                for p in j["plan"]:
                    if p["use"] == "episode":
                        used.update(range(p["first"], p["last"] + 1))
        for c in choices if isinstance(choices, list) else []:
            try:
                title, use = int(c["title"]), c.get("use", "episode")
                first = int(c.get("episode") or 0)
                last = int(c.get("last") or 0) or first
            except (TypeError, ValueError, KeyError, AttributeError):
                raise RipError("That episode list is not valid")
            if title not in items or use not in ("episode", "extra", "discard"):
                raise RipError("That episode list is not valid")
            if use == "episode":
                if not (0 < first <= last <= 999 and last - first <= 3):
                    raise RipError("Give every episode a number")
                numbers = set(range(first, last + 1))
                if numbers & used:
                    raise RipError("Episode %d is already on your server or chosen twice" % min(numbers & used))
                used |= numbers
            plan.append({"title": title, "use": use, "first": first, "last": last})
        if not plan or len({p["title"] for p in plan}) != len(plan):
            raise RipError("That episode list is not valid")
        job = self.app.rip._new_job("tvfile", disc, season=data["season"], batch=data["id"], plan=plan, remux=remux,
                                    preset="" if remux else preset, custom_args="")
        self.app.rip.spawn(job, disc, None)
        return dict(job)

    def _file(self, job, disc):
        rip = self.app.rip
        _, series = self._disc(disc["id"])
        data = next((b for b in self.batches(disc["id"]) if b["id"] == job["batch"]), None)
        if not data:
            raise RipError("Those ripped titles are gone")
        season = data["season"]
        base = re.sub(r"\s*\[tmdbid-\d+\]$", "", disc["folder"])
        rip._stage(job)
        self.app.export_one(disc)                 # series folder, tvshow.nfo and poster; never overwrites
        filed = 0
        for n, p in enumerate(job["plan"]):
            rip._check_cancel(job)
            item = next(i for i in data["items"] if i["title"] == p["title"])
            source = Path(item["file"])
            if p["use"] != "discard":
                if not source.is_file():
                    raise RipError("A ripped title is missing: %s" % source.name)
                if p["use"] == "episode":
                    folder = series / ("Season %02d" % season)
                    name = "%s S%02dE%02d%s" % (base, season, p["first"], "-E%02d" % p["last"] if p["last"] != p["first"] else "")
                else:
                    folder = series / "extras"
                    name = "Season %d %s title %d" % (season, re.sub(r"[^\w ]+", " ", data["disc_name"] or "disc").strip()[:60], p["title"])
                    label = re.sub(r"[^\w ()\[\],.'&!-]+", " ", item.get("label") or "").strip(" .")[:100]
                    if label:
                        name = label if not list((series / "extras").glob(glob.escape(label) + ".*")) else "%s (%s)" % (label, name)
                out, ext, span = source, ".mkv", 100.0 / len(job["plan"])
                if not job["remux"]:
                    while not rip._encode.acquire(timeout=0.2):
                        rip._check_cancel(job)
                    try:
                        out, ext = rip._encode_file(job, source, n * span, (n + 1) * span)
                    finally:
                        rip._encode.release()
                folder.mkdir(parents=True, exist_ok=True)
                final = folder / (name + ext)
                if final.exists():
                    raise RipError("%s already exists; left it alone" % final.name)
                rip._set(job, status="moving", stage="Adding to the TV folder", message=final.name)
                part = final.with_name(final.name + ".part")
                shutil.move(str(out), str(part))
                os.replace(str(part), str(final))
                filed += 1
            if source.is_file():
                source.unlink()
            data["items"].remove(item)
            self._put(disc["id"], data)
        rip._set(job, output=str(series))
        return "%d files added to your TV folder" % filed

    def discard(self, disc_id):
        """Throw away the ripped disc that is up for checking; others stay."""
        disc, _ = self._disc(disc_id)
        data = self.manifest(disc["id"])
        if not data:
            raise RipError("Nothing is waiting for this series")
        self._put(disc["id"], dict(data, items=[]))
