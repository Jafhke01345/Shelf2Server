"""Persistent settings stored in <data dir>/config.json (secrets never leave the server)."""
import json
import os
import tempfile
import threading

DEFAULTS = {
    "tmdb_api_key": "",
    "upcitemdb_key": "",
    "language": "en-US",
    "jellyfin_url": "",
    "jellyfin_api_key": "",
    "movies_dir": "",
    "tv_dir": "",
    "auto_save": True,
    "backup_keep": 14,
    "backup_every_changes": 25,
    "upc_min_interval": 10.0,   # free UPCitemdb: 6 lookups/minute
    "upc_paid_interval": 2.0,   # paid UPCitemdb DEV plan: 15 lookups/30 seconds
    "makemkvcon_path": "",      # empty = find makemkvcon on the PATH
    "handbrake_path": "",       # empty = find HandBrakeCLI on the PATH
    "rip_drive": 0,             # MakeMKV drive index (disc:0 is the first drive)
    "rip_remux_only": True,     # True = keep MakeMKV's MKV as is, skip HandBrake
    "rip_preset": "Fast 1080p30",
    "rip_custom_args": "",      # last custom HandBrake options typed on the Rip screen
    "rip_staging_dir": "",      # empty = <data dir>/rips
    "rip_originals_dir": "",    # where "keep the original MKV" files go; empty = <staging>/originals
    "mkvmerge_path": "",        # empty = find mkvmerge on the PATH
    "mkvextract_path": "",
    "vobsub2srt_path": "",
    "ccextractor_path": "",
    "subs_auto": True,          # pull the English .en.srt out right after a movie is converted
    "tidy_preview": True,        # folder cleanup shows a preview and waits for Apply
    "ui_mode": "",              # "simple" or "advanced"; blank = choose on first start
    "setup_done": False,        # the first-run setup guide has been closed
    "ffmpeg_path": "",          # empty = find ffmpeg (and ffprobe beside it) on the PATH
    "audio_norm_enabled": True,  # show the Normalize audio step; it only ever runs when you ask
    "compsniper_key": "",       # eBay sold prices (CompSniper): each person uses their own key
    "ebay_app_id": "",          # eBay Browse API fallback (current asking prices by UPC)
    "ebay_cert_id": "",
    "price_auto": True,         # look a price up right after each scan
    "password_hash": "",
}
SECRETS = {"tmdb_api_key", "upcitemdb_key", "jellyfin_api_key", "compsniper_key", "ebay_app_id", "ebay_cert_id"}
# Environment variables win over the file, which suits Docker and service installs.
ENV = {
    "TMDB_API_KEY": "tmdb_api_key",
    "UPCITEMDB_KEY": "upcitemdb_key",
    "JELLYFIN_URL": "jellyfin_url",
    "JELLYFIN_API_KEY": "jellyfin_api_key",
    "COMPSNIPER_KEY": "compsniper_key",
    "EBAY_APP_ID": "ebay_app_id",
    "EBAY_CERT_ID": "ebay_cert_id",
    "MOVIES_DIR": "movies_dir",
    "TV_DIR": "tv_dir",
}


class Config:
    def __init__(self, path):
        self.path = path
        self._lock = threading.RLock()
        self._data = dict(DEFAULTS)
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                stored = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            # A corrupt file must not stop the app; keep it aside for inspection.
            try:
                os.replace(self.path, self.path + ".corrupt")
            except OSError:
                pass
            return
        for k, v in stored.items():
            if k in DEFAULTS:
                self._data[k] = v

    def env_override(self, key):
        for env, k in ENV.items():
            if k == key and os.environ.get(env):
                return os.environ[env].strip()
        return None

    def get(self, key):
        with self._lock:
            ov = self.env_override(key)
            return ov if ov is not None else self._data[key]

    def update(self, changes):
        with self._lock:
            for k, v in (changes or {}).items():
                if k not in DEFAULTS:
                    continue
                default = DEFAULTS[k]
                if isinstance(default, bool):
                    self._data[k] = bool(v)
                elif isinstance(default, int):
                    try:
                        self._data[k] = max(0, int(v))
                    except (TypeError, ValueError):
                        continue
                elif isinstance(default, float):
                    try:
                        self._data[k] = max(0.0, float(v))
                    except (TypeError, ValueError):
                        continue
                else:
                    self._data[k] = str(v or "").strip()
            self._save()

    def _save(self):
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".config-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2, sort_keys=True)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def public(self):
        """Settings safe to send to the browser: secrets become a set/hint pair."""
        out = {}
        for k in DEFAULTS:
            v = self.get(k)
            if k in SECRETS:
                out[k + "_set"] = bool(v)
                out[k + "_hint"] = ("\u2022\u2022\u2022\u2022" + v[-4:]) if len(v) >= 8 else ("\u2022\u2022\u2022\u2022" if v else "")
                out[k + "_env"] = self.env_override(k) is not None
            elif k == "password_hash":
                out["password_set"] = bool(v)
            else:
                out[k] = v
                if k in ENV.values():
                    out[k + "_env"] = self.env_override(k) is not None
        return out
