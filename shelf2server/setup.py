"""The "Check my setup" list: what is ready, what is missing, and the exact command to install it.

Every check says whether it is needed or optional, and what it unlocks, in plain words. Nothing here changes anything.
Install commands are only given where the package name is well known; otherwise the hint says what to search for."""
import os
import sys

# package manager family -> command per tool. Missing entries fall back to a search hint.
INSTALL = {
    "arch": {"makemkv": "yay -S makemkv", "handbrake": "sudo pacman -S handbrake-cli", "mkvtoolnix": "sudo pacman -S mkvtoolnix-cli",
             "ffmpeg": "sudo pacman -S ffmpeg"},
    "debian": {"handbrake": "sudo apt install handbrake-cli", "mkvtoolnix": "sudo apt install mkvtoolnix", "ffmpeg": "sudo apt install ffmpeg",
               "ccextractor": "sudo apt install ccextractor"},
    "fedora": {"mkvtoolnix": "sudo dnf install mkvtoolnix", "ffmpeg": "sudo dnf install ffmpeg"},
    # MakeMKV has no Homebrew install (its cask is disabled), so it is a download from makemkv.com on a Mac.
    "mac": {"handbrake": "brew install handbrake", "mkvtoolnix": "brew install mkvtoolnix", "ffmpeg": "brew install ffmpeg"},
    "windows": {"makemkv": "winget install -e --id GuinpinSoft.MakeMKV", "handbrake": "winget install -e --id HandBrake.HandBrake.CLI",
                "mkvtoolnix": "winget install -e --id MoritzBunkus.MKVToolNix", "ffmpeg": "winget install -e --id Gyan.FFmpeg"},
}
FAMILY = {"arch": "arch", "endeavouros": "arch", "manjaro": "arch", "cachyos": "arch", "debian": "debian", "ubuntu": "debian",
          "linuxmint": "debian", "pop": "debian", "fedora": "fedora", "rhel": "fedora"}


def distro_family(path="/etc/os-release"):
    if sys.platform == "darwin":
        return "mac"
    if sys.platform == "win32":
        return "windows"
    ids = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                k, _, v = line.strip().partition("=")
                if k in ("ID", "ID_LIKE"):
                    ids += v.strip('"').lower().split()
    except OSError:
        return ""
    for i in ids:
        if i in FAMILY:
            return FAMILY[i]
    return ""


def checks(app):
    cfg = app.config
    fam = distro_family()
    rip = app.rip.tools()
    sub = app.subs.tools()
    aud = app.audio.tools()

    def how(tool, hint):
        cmd = INSTALL.get(fam, {}).get(tool)
        return {"command": cmd or "", "hint": hint if not cmd else ""}

    def folder_state(key):
        p = cfg.get(key)
        if not p:
            return False, "Not set"
        if not os.path.isdir(p):
            return False, "That folder does not exist"
        if not os.access(p, os.W_OK):
            return False, "That folder is not writable"
        return True, p

    movies_ok, movies_msg = folder_state("movies_dir")
    out = [
        {"id": "tmdb", "name": "TMDB key", "need": "required", "ok": bool(cfg.get("tmdb_api_key")),
         "detail": "Set" if cfg.get("tmdb_api_key") else "Not set",
         "unlocks": "Finds each movie's title, year, poster and details after you scan a barcode.",
         "fix": {"command": "", "hint": "Get a free key at themoviedb.org/settings/api, then paste it in Settings."}, "goto": "settings"},
        {"id": "movies", "name": "Movies folder", "need": "required", "ok": movies_ok, "detail": movies_msg,
         "unlocks": "The folder Jellyfin reads. Needed to put movies, posters and .nfo files in place.",
         "fix": {"command": "", "hint": "Type the folder Jellyfin uses for movies in Settings, Library folders."}, "goto": "settings"},
        {"id": "jellyfin", "name": "Jellyfin connection", "need": "optional", "ok": bool(cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key")),
         "detail": "Set" if cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key") else "Not set",
         "unlocks": "Shows which discs Jellyfin already has.", "fix": {"command": "", "hint": "Add the address and an API key in Settings."}, "goto": "settings"},
        {"id": "makemkv", "name": "MakeMKV", "need": "optional", "ok": bool(rip["makemkv"]), "detail": rip["makemkv"] or "Not found",
         "unlocks": "Copies the movie off the disc. Needed for the Process disc button.", "fix": how("makemkv", "Download and install MakeMKV from makemkv.com. Shelf2Server finds it in its usual install folder."), "goto": "settings"},
        {"id": "handbrake", "name": "HandBrake", "need": "optional", "ok": bool(rip["handbrake"]), "detail": rip["handbrake"] or "Not found",
         "unlocks": "Shrinks the ripped movie into a smaller file.", "fix": how("handbrake", "Install HandBrakeCLI, or set its path in Settings."), "goto": "settings"},
        {"id": "mkvtoolnix", "name": "MKVToolNix", "need": "optional", "ok": bool(sub["mkvmerge"] and sub["mkvextract"]),
         "detail": sub["mkvmerge"] or "Not found", "unlocks": "Pulls English subtitles out of the movie file.",
         "fix": how("mkvtoolnix", "Install MKVToolNix (mkvmerge and mkvextract)."), "goto": "settings"},
        {"id": "ffmpeg", "name": "FFmpeg", "need": "optional", "ok": bool(aud["ffmpeg"] and aud["ffprobe"]), "detail": aud["ffmpeg"] or "Not found",
         "unlocks": "Adds an even-volume audio track.", "fix": how("ffmpeg", "Install FFmpeg (ffmpeg and ffprobe)."), "goto": "settings"},
        {"id": "ocr", "name": "Subtitle text recognition", "need": "optional", "ok": bool(sub["vobsub2srt"]),
         "detail": sub["vobsub2srt"] or "Not found", "unlocks": "Turns DVD picture subtitles into text. Only needed for discs whose subtitles are pictures.",
         "fix": how("vobsub2srt", "Usually not available on this system. Subtitles stored as text still work without it." if fam in ("mac", "windows") else "Search your package manager for vobsub2srt (on Arch it is in the AUR)."), "goto": "settings"},
        {"id": "prices", "name": "Price lookup", "need": "optional", "ok": app.prices.configured(), "detail": "Set" if app.prices.configured() else "Not set",
         "unlocks": "Shows what each movie sells for and totals your collection.",
         "fix": {"command": "", "hint": "Add a CompSniper key or eBay keys in Settings, Prices."}, "goto": "settings"},
    ]
    required = [c for c in out if c["need"] == "required"]
    return {"checks": out, "distro": fam, "ready": all(c["ok"] for c in required),
            "can_process": bool(rip["makemkv"]), "missing_required": [c["id"] for c in required if not c["ok"]]}
