"""Persistent settings stored in <data dir>/config.json (secrets never leave the server)."""
import json
import os
import re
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
    "video_encoder": "auto",     # conversions: auto, software, or nvenc / qsv / vce / vt
    "rip_custom_args": "",      # last custom HandBrake options typed on the Rip screen
    "rip_auto_eject": True,     # open the tray when a rip is finished, ready for the next disc
    "rip_strict_title": False,  # stop and ask when the main title is uncertain (instead of the best guess)
    "autorip": False,           # watch the drive: a disc going in is ripped for the movie just scanned
    "autorip_poll_seconds": 5,
    "autorip_window_minutes": 30,   # a scan this recent counts as "the disc you are holding"
    "jellyfin_auto_refresh": True,  # ask Jellyfin to scan its library after a movie lands
    "rip_staging_dir": "",      # empty = <data dir>/rips
    "rip_originals_dir": "",    # where "keep the original MKV" files go; empty = <staging>/originals
    "mkvmerge_path": "",        # empty = find mkvmerge on the PATH
    "mkvextract_path": "",
    "vobsub2srt_path": "",
    "ccextractor_path": "",
    "subs_auto": True,          # pull the English .en.srt out right after a movie is converted
    "tidy_preview": True,        # folder cleanup shows a preview and waits for Apply
    "tidy_rename": True,         # folder cleanup renames files to "Title (Year)", like a disc rip
    "rip_stations": 1,          # how many jobs may run at once (one rip per drive)
    "health_min_free_gb": 20,   # warn when a library or staging folder has less free space (0 = off)
    "discdb_enabled": True,     # ask TheDiscDB what the titles on a disc are (sends the TMDB number only)
    "ai_enabled": False,        # optional AI helpers (Ollama or any OpenAI-compatible server)
    "ai_url": "http://localhost:11434/v1",
    "ai_model": "qwen3.5:4b",
    "ai_api_key": "",
    "auto_tasks": True,         # with AI helpers on: check Jellyfin and the Movies folder and update the tiles by itself
    "auto_tidy": False,         # ... and move/rename movie files it is sure about (off until you ask for it)
    "auto_minutes": 30,
    "ui_mode": "",              # "simple" or "advanced"; blank = choose on first start
    "setup_done": False,        # the first-run setup guide has been closed
    "ffmpeg_path": "",          # empty = find ffmpeg (and ffprobe beside it) on the PATH
    "restoration_gpu": "auto", # Video2X Vulkan device index, or auto-detect
    "restoration_encoder": "auto", # auto, cpu (x264), or gpu (NVENC)
    "audio_norm_enabled": True,  # show the Normalize audio step; it only ever runs when you ask
    "compsniper_key": "",       # eBay sold prices (CompSniper): each person uses their own key
    "ebay_app_id": "",          # eBay Browse API fallback (current asking prices by UPC)
    "ebay_cert_id": "",
    "price_auto": True,         # look a price up right after each scan
    "password_hash": "",        # versions before 2.0 kept one password here; it becomes the 'admin' account
    # Security and retention
    "session_idle_hours": 0,    # sign out after this many idle hours (0 = only the 14-day limit)
    "audit_keep_days": 365,     # 0 keeps the audit log forever
    "scan_keep_days": 0,        # delete finished scans from the feed after this many days (0 = keep)
    "job_keep_days": 365,
    # Single sign-on (OpenID Connect); off until issuer and client id are set
    "oidc_issuer": "",
    "oidc_client_id": "",
    "oidc_client_secret": "",
    "oidc_redirect_url": "",    # blank = https://<this host>/api/oidc/callback
    "oidc_scopes": "openid profile email",
    "oidc_groups_claim": "groups",
    "oidc_role_map": "",        # e.g. "media-admins=admin, media-ops=operator, family=scanner"
    "oidc_default_role": "viewer",   # role for SSO users in none of the mapped groups; blank refuses them
    "oidc_label": "Sign in with SSO",
    # Off-site copies of every backup (any S3-compatible store: AWS S3, Backblaze B2, MinIO, Wasabi, R2)
    "backup_s3_endpoint": "",   # e.g. https://s3.us-east-1.amazonaws.com or https://s3.us-west-004.backblazeb2.com
    "backup_s3_bucket": "",
    "backup_s3_region": "us-east-1",
    "backup_s3_prefix": "shelf2server/",
    "backup_s3_access_key": "",
    "backup_s3_secret_key": "",
    "backup_s3_sse": False,     # ask the store to encrypt at rest (x-amz-server-side-encryption: AES256)
    # Notifications (ntfy, Discord, Slack, Gotify, or any webhook that takes JSON)
    "notify_url": "",
    "notify_events": "rip_done,rip_failed,review,backup_failed,health",
}
SECRETS = {"tmdb_api_key", "upcitemdb_key", "jellyfin_api_key", "compsniper_key", "ebay_app_id", "ebay_cert_id",
           "oidc_client_secret", "backup_s3_access_key", "backup_s3_secret_key", "notify_url", "ai_api_key"}
# Settings that name a program the server runs, or a folder it writes into. Changing them is an admin action that
# needs a recent sign-in, and UPC_LOCK_PATHS=1 makes them read-only (set them through environment variables instead).
TOOL_KEYS = {"makemkvcon_path": ("makemkvcon",), "handbrake_path": ("handbrakecli",), "mkvmerge_path": ("mkvmerge",),
             "mkvextract_path": ("mkvextract",), "vobsub2srt_path": ("vobsub2srt",), "ccextractor_path": ("ccextractor",),
             "ffmpeg_path": ("ffmpeg",)}
DIR_KEYS = {"movies_dir", "tv_dir", "rip_staging_dir", "rip_originals_dir"}
SENSITIVE = set(TOOL_KEYS) | DIR_KEYS | {"ai_url", "ai_api_key", "jellyfin_url", "oidc_issuer", "oidc_client_id", "oidc_client_secret", "oidc_redirect_url",
                                         "oidc_role_map", "oidc_default_role", "oidc_groups_claim",
                                         "backup_s3_endpoint", "backup_s3_bucket", "backup_s3_access_key", "backup_s3_secret_key"}
SYSTEM_DIRS = ["/etc", "/bin", "/sbin", "/boot", "/proc", "/sys", "/dev", "/lib", "/lib32", "/lib64", "/usr/bin", "/usr/sbin",
               "/usr/lib", "/usr/libexec", "/root", "/var/lib/dpkg", "/System", "/Library", "/private/etc"]
WINDOWS_DIRS = ["windows", "program files", "program files (x86)", "programdata"]


class PathError(ValueError):
    pass


def check_tool_path(key, value):
    """A program path must be absolute and named like the program it stands for (so it cannot point at a shell)."""
    value = (value or "").strip()
    if not value:
        return ""
    path = os.path.expanduser(value)
    if not os.path.isabs(path):
        raise PathError("Use the full path for %s, or leave it blank" % key)
    base = os.path.basename(path).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if not any(base.startswith(n) for n in TOOL_KEYS[key]) or "\x00" in path:
        raise PathError("%s must point at %s" % (key, " or ".join(TOOL_KEYS[key])))
    return value


def check_dir(key, value, data_dir=None):
    """A library or work folder must be absolute and not a system folder or the app's own data folder."""
    value = (value or "").strip()
    if not value:
        return ""
    path = os.path.expanduser(value)
    if not os.path.isabs(path) or "\x00" in path:
        raise PathError("Use the full path for %s" % key)
    real = os.path.realpath(path)
    norm = real.replace("\\", "/").rstrip("/") or "/"
    if norm == "/" or re.match(r"^[A-Za-z]:$", norm):
        raise PathError("%s cannot be the root of a drive" % key)
    # Check the path as typed and as resolved, with and without a drive letter (on Windows "/etc" becomes "D:\etc").
    forms = set()
    for p in (path, real):
        n = p.replace("\\", "/").rstrip("/") or "/"
        forms.add(n)
        forms.add(re.sub(r"^[A-Za-z]:", "", n) or "/")
    for sysdir in SYSTEM_DIRS:
        if any(f == sysdir or f.startswith(sysdir + "/") for f in forms):
            raise PathError("%s cannot be inside the system folder %s" % (key, sysdir))
    m = re.match(r"^[A-Za-z]:/([^/]+)", norm)
    if m and m.group(1).lower() in WINDOWS_DIRS:
        raise PathError("%s cannot be inside a Windows system folder" % key)
    if data_dir:
        dd = os.path.realpath(data_dir).replace("\\", "/").rstrip("/")
        if (norm == dd or norm.startswith(dd + "/")) and key != "rip_staging_dir" and key != "rip_originals_dir":
            raise PathError("%s cannot be the app's own data folder" % key)
    return value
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
    "OIDC_ISSUER": "oidc_issuer",
    "OIDC_CLIENT_ID": "oidc_client_id",
    "OIDC_CLIENT_SECRET": "oidc_client_secret",
    "OIDC_REDIRECT_URL": "oidc_redirect_url",
    "OIDC_ROLE_MAP": "oidc_role_map",
    "OIDC_DEFAULT_ROLE": "oidc_default_role",
    "BACKUP_S3_ENDPOINT": "backup_s3_endpoint",
    "BACKUP_S3_BUCKET": "backup_s3_bucket",
    "BACKUP_S3_REGION": "backup_s3_region",
    "BACKUP_S3_PREFIX": "backup_s3_prefix",
    "BACKUP_S3_ACCESS_KEY": "backup_s3_access_key",
    "BACKUP_S3_SECRET_KEY": "backup_s3_secret_key",
    "NOTIFY_URL": "notify_url",
    "MAKEMKVCON_PATH": "makemkvcon_path",
    "HANDBRAKE_PATH": "handbrake_path",
    "FFMPEG_PATH": "ffmpeg_path",
    "RIP_STAGING_DIR": "rip_staging_dir",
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
