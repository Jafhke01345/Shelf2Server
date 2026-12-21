# Shelf2Server

Take a shelf of physical discs to a Jellyfin server without the manual work.

Scan a DVD's barcode and Shelf2Server looks up the title, matches it on TMDB, and builds the Jellyfin folder with `movie.nfo` and `poster.jpg`. It can then rip the disc with MakeMKV, convert it with HandBrake, and extract the English subtitles to a `.en.srt` next to the video. A dashboard shows how many discs still need ripping, converting or subtitles.

- **Rapid scanning.** Keep the page open and scan disc after disc with a USB barcode scanner. Sure matches save themselves, with a beep. Anything uncertain waits in a Review queue.
- **A real database.** Your library is one SQLite file on disk, with automatic backups, one-click restore and CSV import/export.
- **Jellyfin integration.** Creates `Title (Year) [tmdbid-123]` folders with `movie.nfo` (or `tvshow.nfo`) and `poster.jpg`, asks Jellyfin which discs you already have, and can write missing `.nfo` and poster files into the folders of movies Jellyfin already holds, never overwriting your media.
- **Rip, convert, subtitle.** MakeMKV and HandBrake wrapper with popular presets or your own HandBrake options, then subtitles with mkvmerge, mkvextract, vobsub2srt and ccextractor. Optional tools are found on the PATH; none are bundled.
- **No dependencies.** Python 3.9+ standard library only. One folder, or one Docker image.

Only rip discs you own, and check the rules where you live. This product uses the TMDB API but is not endorsed or certified by TMDB.

## Quick start

```
python3 -m shelf2server --open
```

(or double-click `start.bat` on Windows, run `./start.sh` on Linux/macOS, or `python3 server.py`).

It opens http://localhost:8000. Then:

1. **Settings, Title matching:** paste a free [TMDB API key](https://www.themoviedb.org/settings/api) and click **Test**.
2. **Settings, Library folders:** set your Movies (and TV) folder, the one Jellyfin reads.
3. **Scan:** click the box and scan. Fix anything in **Review**. Then **Library, Export new to Jellyfin folders**.

Your data lives in `./data` (change with `--data-dir` or `UPC_DATA_DIR`).

## Linux, macOS and Windows

Needs Python 3.9 or newer. Get it from python.org, `brew install python` on a Mac, or `winget install Python.Python.3.12` on Windows. Then start the app with the command above, `start.bat` (Windows) or `./start.sh` (Linux, macOS). On Windows the command is `python -m shelf2server` (or `py -3 -m shelf2server`).

The first-run setup guide (and Settings, Check my setup) lists the optional programs and the install command for your system:

| Program | Linux | macOS | Windows |
| --- | --- | --- | --- |
| MakeMKV | your distro's package or makemkv.com | download from makemkv.com | `winget install -e --id GuinpinSoft.MakeMKV` |
| HandBrake CLI | `handbrake-cli` package | `brew install handbrake` | `winget install -e --id HandBrake.HandBrake.CLI` |
| MKVToolNix | `mkvtoolnix` package | `brew install mkvtoolnix` | `winget install -e --id MoritzBunkus.MKVToolNix` |
| FFmpeg | `ffmpeg` package | `brew install ffmpeg` | `winget install -e --id Gyan.FFmpeg` |

Programs are found on the PATH, then in their usual install folders (for example `/Applications/MakeMKV.app` on a Mac and `C:\Program Files (x86)\MakeMKV` on Windows). If one is somewhere else, set its path in Settings (Advanced). vobsub2srt and ccextractor, used only for picture-based subtitles, are mostly Linux tools.

**How well this is tested.** GitHub runs the test suite on Linux, Windows and macOS for every change. The scanning, library, database, Jellyfin, prices, setup and web code are tested on all three. The ripping, subtitle and audio tests use stand-in programs that only run on Linux and macOS, so on Windows 86 of those tests are skipped; on Windows and macOS those features are checked by code review and the real FFmpeg test on Linux, not on a real disc drive. Please report anything that breaks. Docker cannot see a disc drive on macOS or Windows, so use the Python install there if you want to rip.

### Docker

```
UPC_PASSWORD='choose-a-password' docker compose up -d
```

Edit `docker-compose.yml` first to mount your media folders. The container runs as uid 1000, so that user must be able to write to them. The image has not been built in CI yet; treat the Docker files as a starting point and report problems.

## How a scan works

1. The UPC is checked (length and check digit) so typos and misreads are caught instantly.
2. The barcode is looked up on [UPCitemdb](https://www.upcitemdb.com/) to get the retail title, for example "Beetlejuice (20th Anniversary Edition) (Deluxe Edition) (DVD)".
3. The title is cleaned (edition, format and disc-count wording removed, a `(1988)` year kept as a hint) and searched on TMDB. If nothing matches, shorter versions of the title are tried.
4. The match is saved automatically only if it is certain: exactly one result has the same title. Remakes, shortened searches and unknown titles go to **Review** with posters to choose from, or a box to type the title yourself.

Lookups are cached, so rescanning never costs another request. Scans survive a restart.

## Jellyfin

Settings shows a status light for the connection: Connected (with server name, version and movie count), Key rejected, Can't reach server, or a specific problem such as a wrong address. The address may be typed as `192.168.1.10:8096`; a pasted `/web/` address is cleaned up. The API key is sent in Jellyfin's standard `Authorization` header (older servers fall back to the legacy header).

- **Export** never overwrites existing media and only replaces an NFO or poster when you ask. Folder names include the TMDB id, which Jellyfin uses to match the title.
- **Check Jellyfin** flags discs Jellyfin already has, matched by TMDB id.
- **Add Jellyfin movies** (Library) reads every movie Jellyfin has, adds it to your Library, and writes `movie.nfo` and `poster.jpg` into that movie's own folder. The folder is the one Jellyfin reports, or a folder of the same name inside your Movies folder if Jellyfin's path is not visible from this computer. Existing `.nfo` files, posters (`poster`, `folder`, `cover`) and all videos are left untouched. Movies without a TMDB id in Jellyfin are matched by title and year only when TMDB gives one sure answer; anything uncertain, loose in the Movies folder, or sharing a folder with other movies is skipped and listed in the summary. Imported movies are marked "From Jellyfin" and are not counted in the scan pipeline numbers.
- To use the key: Jellyfin, Dashboard, API Keys, add one, paste it in Settings.

## Dashboard: the disc pipeline

The Dashboard tab (and a strip on the Scan page) counts discs through the workflow: **scanned**, **not yet ripped**, **ripped but not converted**, and **ready in Jellyfin** (with how many Jellyfin has confirmed). Click a number to see those movies in the Library. A ripped movie that is still waiting for HandBrake shows a notice on the Dashboard, Scan and Library pages. A fifth tile, **needs .en.srt subtitles**, counts converted movies that do not have an English subtitle file yet.

## Simple and Advanced

A new install starts in **Simple**: Scan, Review, Library and Settings, with the extra buttons and settings hidden. Switch to **Advanced** in Settings, Interface and setup, to get the Dashboard and Rip tabs, the Rip/Subtitles/Audio buttons, price lookups, CSV import and export, Jellyfin import and the advanced settings cards. An existing library keeps the full interface it already had. Nothing is lost by switching.

The first time you open the app, a **setup guide** lists what is ready and what is missing, with the exact install command for your system where there is one (Settings, Check my setup brings it back any time). Only the TMDB key and your Movies folder are required.

**Process disc** (on every Library card and the movie page, when MakeMKV is installed) does the whole job in one click: copies the main movie off the first drive that has a disc, converts it with your saved quality setting (or keeps the full-quality MKV if that is your default), adds English subtitles when it can, and puts it in your Jellyfin folder. Audio normalization stays a separate button because it rewrites the file.

## Prices and collection value

Optional. Each movie gets a **median price**, shown on its Library card, and the bar at the bottom of the Library adds them up into a **collection value** for whatever the current search and filters show (with how many movies are priced and the low to high range). Click a card to open the movie page: its details plus the price breakdown (median, low, average, high, how many sales, and the individual sales with links).

- **CompSniper** (sold prices): add your own key in Settings, Prices. The app searches completed eBay sales by title, year and "DVD" and takes the median of what copies actually sold for. CompSniper searches by words, not by UPC, so a special edition or box set can pull in the wrong sales. The movie page lets you change the search words and search again.
- **eBay Browse API** (fallback): add your own eBay App ID and Cert ID (free from developer.ebay.com). It looks up current listings by UPC. These are asking prices, not sold prices, and the card and movie page say so. eBay's sold-price API is not open to most developers.
- A price is looked up automatically after each scan (turn this off in Settings) and **Update prices** in the Library refreshes the whole collection, skipping prices under 30 days old. It stops if CompSniper reports your quota is used up. A failed lookup never removes an earlier price.
- Very high or low outliers are trimmed when there are enough sales. Keys stay on the server and are never sent to the browser. Check each service's own terms and plan limits; you pay for your own usage.

## Audio normalization (FFmpeg)

Optional, and it only runs when you press **Normalize audio** (per movie from a card or the movie page, or for every converted movie from the Library). It adds a **second audio track** to the movie file; nothing is replaced:

1. the movie's main audio is mixed down to stereo, so loudness is measured on what a TV or phone really plays
2. `dynaudnorm` (Dynamic Audio Normalizer) lifts quiet dialogue and tames sudden loud scenes inside the movie
3. `loudnorm` (EBU R128) sets the whole track to -16 LUFS, so every movie starts at about the same volume (this is a single pass, so expect it to land within roughly a decibel of the target)

The new track is AAC stereo at 192 kbps, named "Normalized (-16 LUFS)", and is not flagged as default; pick it in Jellyfin's audio menu. AAC stereo is what iPhones, iPads, Apple TV and the common smart-TV apps play directly, so Jellyfin does not have to transcode it. The video, original audio, subtitles, chapters and attachments are copied untouched. The file is rewritten beside itself as `.part` and swapped in only after ffprobe confirms the new track exists, so a failure or a Stop leaves your original alone. MKV only; it needs free space about the size of the movie. Needs FFmpeg (the setup guide shows the install command for your system). The whole feature can be switched off in Settings.

## English subtitles (MKVToolNix)

After a movie is ripped or converted, the app pulls out its English subtitles and saves them as `Movie Name (Year) [tmdbid-N].en.srt` next to the video, where Jellyfin finds them on its next library scan. It follows this pipeline, running each tool as a separate process:

1. `mkvmerge -J` (falling back to `mkvmerge -i`) lists the tracks to find the English subtitle track and its codec. Forced tracks are skipped and text is preferred over pictures.
2. `mkvextract <video> tracks <ID>:<file>` pulls that track out (the current syntax from the MKVToolNix manual).
3. Text subtitles (SubRip) are renamed to `.en.srt`. DVD picture subtitles (an `.idx` and `.sub` pair) are converted to text with `vobsub2srt --tesseract-lang eng <base name without extension>`. If the video has no subtitle track and `ccextractor` is installed, it tries the closed captions in the video with `ccextractor <video> -out=srt -o <file>` (ccextractor lists Matroska as an input format, but whether it finds captions inside a given MakeMKV rip depends on the disc and the ccextractor version).
4. Work files use fixed names in a private temp folder, so spaces and brackets in folder names are never a problem. Temporary files are removed and the `.en.srt` is placed beside the video.

Install MKVToolNix (see the setup guide; on Arch it is `sudo pacman -S mkvtoolnix-cli`). vobsub2srt and ccextractor are optional; vobsub2srt also needs tesseract language data). Settings has the paths and an automatic on/off switch. The Dashboard and Rip pages have an **Extract subtitles** button for movies still waiting, and each Library card has a **Subtitles** button. An `.en.srt` you made yourself (for example with Whisper) is never replaced and counts as done the next time you press the button. If extraction fails or finds nothing, the movie stays in the "needs subtitles" count and the reason shows when you hover its tag. A subtitle problem never fails the movie itself. PGS (Blu-ray picture) subtitles are not converted.

## Ripping discs (MakeMKV and HandBrake)

Optional. If `makemkvcon` is installed, a **Rip** tab appears; without it the app works as a catalog only.
HandBrake is optional too: with only MakeMKV you can keep the MKV as ripped.

1. Pick the movie from your library (or press **Rip** on its Library row) and insert the disc.
2. Choose what happens after ripping: **Convert with a preset** (a short list of popular HandBrake presets with a one-line description each, plus every preset HandBrake has), **Convert with my own command**, or **Keep the MKV as ripped**.
3. Press the button. MakeMKV rips the longest title (change it under Advanced), then HandBrake converts it, then the file moves into `<Movies folder>/Title (Year) [tmdbid-N]/Title (Year).mkv` next to `movie.nfo` and `poster.jpg`. Existing media is never overwritten.
4. The ripped MKV is kept safe in a `pending` folder inside the staging folder until the final file is in place. If conversion fails or you cancel it, the movie shows as "ripped, not converted" and a **Convert now** button reruns just the HandBrake step. Tick "Also keep the original" to move the MKV to an Originals folder afterwards instead of deleting it.

**Custom command:** type HandBrakeCLI options such as `-e x264 -q 20 --encoder-preset medium -E av_aac -B 160 --all-audio`. Leave out `-i` and `-o`; the app supplies the ripped file and output path and rejects them. No shell is involved, so only quoting matters (`--encoder-preset "very fast"`). The output is `.mkv` unless your options include `-f av_mp4`.

On EndeavourOS / Arch: install MakeMKV from the AUR (`makemkv`), HandBrake with `sudo pacman -S handbrake-cli`,
and add yourself to the `optical` group (`sudo usermod -aG optical $USER`, then log out and in).
MakeMKV needs a license key (it has a free beta key); that is between you and MakeMKV.
Neither program is bundled. Whether you may rip a disc depends on where you live, so check before you do.
Movies only for now; TV discs with several episodes are planned.
The rip code is tested against stand-ins that print MakeMKV's and HandBrake's documented output, and has not yet been run on a real disc, so please report anything odd.

## Folder cleanup

Library, Advanced mode, **Tidy folders**. If your Movies folder is one big pile of videos with their subtitles next to them, this gives every movie the layout Jellyfin likes:

```
Movies/The Matrix (1999) [tmdbid-603]/The Matrix (1999).mkv
Movies/The Matrix (1999) [tmdbid-603]/The Matrix (1999).en.srt
Movies/The Matrix (1999) [tmdbid-603]/The Matrix (1999)-poster.jpg
```

- Scope: every video found under the Movies folder you set in Settings (not the rest of the disk). Needs your TMDB key.
- Matching: your Jellyfin library first (if connected), then the file name checked against TMDB. If it is not sure, or the year does not fit, the file is skipped and listed with the reason.
- Safe by default: a preview shows what would move and nothing changes until you press Apply (Settings: "Show a preview and wait for Apply"). Original file names are kept, files are never overwritten, and a folder that already holds one movie is left alone.
- Undo: every run saves an undo file in `data/tidy` (the newest 20 are kept) and the Library shows an Undo button. Files that changed since are left where they are.
- Afterwards run a library scan in Jellyfin so it sees the new folders. Jellyfin may treat moved files as new items, so watched marks could need checking.

## Backups and moving to another computer

- A backup is made every day and after every 25 changes; the newest 14 are kept in `data/backups`. Change this in `config.json` (`backup_keep`, `backup_every_changes`).
- **Settings, Backups** can create, download and restore backups (a safety backup is made before every restore).
- **Library, Download CSV** is a portable copy you can **Import CSV** anywhere. It also imports the CSV from the original single-page version of this tool.
- To move machines, copy the `data` folder, or import the CSV.

## Security

- Listens on `127.0.0.1` only by default, and rejects requests with an unexpected `Host` header.
- To use it from other devices (`--host 0.0.0.0`) it refuses to start without a password. Set one in Settings, with `python3 -m shelf2server set-password`, or with the `UPC_PASSWORD` environment variable. Passwords are stored as scrypt hashes; sessions are signed cookies that expire, and five wrong passwords in five minutes locks that address out for a while.
- API keys stay on the server and are never sent to the browser. `config.json` is written with owner-only permissions.
- The app uses a strict Content-Security-Policy, no inline scripts, and escapes all data it displays.
- There is no HTTPS built in. Put it behind a reverse proxy (Caddy, nginx) if you expose it beyond your home network.

## Bring your own TMDB key

This project ships with no TMDB key and never shares one. Each person creates their own free key at themoviedb.org and enters it in Settings, so each person's use is covered by their own agreement with TMDB. If you plan to charge money for software built on this, read the next section.

## Using it commercially: read this first

This project is open about the services it relies on, because a product built on them inherits their terms:

- **TMDB** is free for non-commercial use with attribution, and says a project is commercial if its primary purpose is to create revenue for its owner. Commercial use needs a separate license from TMDB ([FAQ](https://developer.themoviedb.org/docs/faq), [terms](https://www.themoviedb.org/api-terms-of-use)). The app already shows TMDB's required notice in its footer and Settings; if you sell it, get this sorted with TMDB first.
- **UPCitemdb** free tier: 100 requests per day and 6 per minute, counted per IP address. Paid plans need a key and have higher limits ([plans](https://www.upcitemdb.com/wp/docs/main/plan), [terms](https://upcitemdb.com/terms)). Each user entering their own key is the simplest model. If you bundle a key you carry the cost and the limits.
- No license file is included. Choose one before distributing.

## Development

```
python3 -m unittest discover -s tests -t .     # 263 tests, no network needed
python3 -m tests.dev_server 8123               # full app against a fake internet, no keys needed
```

```
shelf2server/
  app.py          wiring: config, database, services, clients
  web.py          HTTP server and JSON API
  scanner.py      background scan pipeline and review actions
  matcher.py      title search and auto-accept rule
  sources.py      UPCitemdb and TMDB clients, rate limiting
  jellyfin.py     NFO/folder export and Jellyfin API client
  jfimport.py     writes .nfo and posters into movies Jellyfin already has
  rip.py          MakeMKV and HandBrake wrapper
  subs.py         subtitle extraction (mkvmerge, mkvextract, vobsub2srt, ccextractor)
  setup.py        the setup check list and install hints
  audio.py        FFmpeg audio normalization (adds a second -16 LUFS track)
  tidy.py         folder cleanup: one folder per movie, with preview and undo
  prices.py       CompSniper and eBay price lookups, medians, collection value
  db.py           SQLite schema, migrations and queries
  backup.py       backups, rotation, restore
  auth.py         password hashing and sessions
  portability.py  CSV import/export
  cleaning.py     barcode check digits and title cleanup
  static/         the web app (plain HTML, CSS and JS; no build step)
```

### API

JSON over HTTP; everything under `/api/` except `/api/health`, `/api/state` and `/api/login` needs a signed-in session when a password is set. Write requests must send `Content-Type: application/json` (or `text/csv` for import). Main endpoints: `POST /api/scan`, `GET /api/scans`, `POST /api/scans/<id>/confirm`, `GET /api/discs`, `PUT /api/discs/<id>`, `POST /api/export-all`, `POST /api/jellyfin/sync`, `GET /api/export.csv`, `POST /api/import`, `GET|POST /api/backups`, `GET /api/discs/<id>` (with price breakdown), `POST /api/prices/refresh`, `GET /api/prices`, `POST /api/prices/cancel`, `GET /api/audio`, `POST /api/audio/start`, `POST /api/audio/cancel`, `POST /api/process`, `GET /api/setup`, `GET /api/tidy`, `POST /api/tidy/start|apply|cancel|undo`.

## Troubleshooting

- **"Barcode database has no entry"**: not every disc is listed. Open **Review**, type the title, or search TMDB by name.
- **"Rate limiting"**: the free UPCitemdb tier is slow on purpose (one disc per 10 seconds, 100 a day). Scans wait and retry on their own.
- **"Refusing to listen on ... without a password"**: see Security above.
- Logs are in `data/logs/app.log`.
