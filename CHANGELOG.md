# Changelog

## 1.9.0

- Folder cleanup (Library, Advanced mode: **Tidy folders**). Gives every movie in your Movies folder its own folder named `Title (Year) [tmdbid-N]` and moves its subtitles and same-named files (poster, artwork) in with it. Video file names are kept. Nothing is overwritten.
- Movies are identified from your Jellyfin library first, then from the file name checked against TMDB. Anything it is not sure about is skipped and listed, never guessed.
- Folders that already hold one movie (or versions of the same movie) are left alone.
- Settings: "Show a preview and wait for Apply" (on by default). Every run writes an undo file and the Library shows an **Undo** button for the last cleanup.
- Fixed: POST requests to the cleanup routes now consume their body so keep-alive connections stay healthy. 263 tests.

## 1.8.0

- macOS and Windows: programs are also searched for in their usual install folders (MakeMKV, HandBrake, MKVToolNix and FFmpeg), the setup guide shows verified Homebrew and winget commands, and ffprobe is found beside ffmpeg on Windows.
- CI now runs the tests on Windows and macOS as well as Linux. Stand-in-program tests are skipped on Windows. 237 tests.

## 1.7.0

- Simple and Advanced interface. New installs start Simple (Scan, Review, Library, Settings, essential buttons only); an existing library stays Advanced. Switch in Settings.
- First-run setup guide and a "Check my setup" page: required items first, optional extras after, with the install command for Arch, Debian/Ubuntu or Fedora where the package is well known.
- Process disc: one button that rips the main movie from the drive with a disc, converts it with the saved defaults, adds subtitles and puts it in the Jellyfin folder.
- No database change. 234 tests.

## 1.6.0

- Audio normalization with FFmpeg: adds a second AAC stereo track (mixdown, dynaudnorm, then loudnorm to -16 LUFS) to a finished MKV, leaving the video and original audio untouched and the new track non-default. On demand only: per movie or for all converted movies, with a Stop button. Safe swap (`.part` file, verified with ffprobe). Can be switched off in Settings.
- Database migration 6. 219 tests (one runs the real FFmpeg when it is installed).

## 1.5.0

- Prices: median sold price per movie from CompSniper (your own key), with an eBay Browse fallback by UPC (asking prices, labelled as such). Looked up after each scan and on demand with Update prices (skips prices under 30 days old, stops at quota).
- Library: median price on every card, a Price column and sort, and a collection value bar at the bottom that follows the current search and filters.
- New movie page (click a card): metadata plus the price breakdown, the individual sales, and editable search words to correct a wrong match.
- Settings: Prices card with test buttons. Database migration 5. 196 tests.

## 1.4.0

- English subtitles: mkvmerge finds the track, mkvextract pulls it out, and it is saved as `.en.srt` next to the video (SubRip is renamed, DVD VobSub is converted with vobsub2srt, closed captions via ccextractor when there is no track). Runs automatically after a rip or conversion, or on demand for one movie or all waiting. Existing `.en.srt` files are never overwritten.
- New "Needs .en.srt subtitles" tile, "Pending subs" filter, subtitle tags on Library cards, a subtitles card on Dashboard and Rip, and a Subtitles section in Settings.
- Database migration 4. 162 tests.

## 1.3.0

- Renamed to Shelf2Server (the Python package is now `shelf2server`; it was `upc_to_meta`).
- New neon interface: header with scanner and Jellyfin status pills, Export and Scan buttons, colored pipeline tiles with progress bars, filter pills, and a poster-card grid in Library (with a Table toggle).

## 1.2.0

- Jellyfin: fixed "did not accept the API key". The key is now sent in the standard `Authorization` header (legacy header only as a fallback for old servers), addresses are normalised, and failures say what is wrong (key rejected, unreachable, certificate, not Jellyfin). Settings has a live connection status.
- Rip tab reworked: rip then convert in one step, popular HandBrake presets with descriptions, a custom HandBrake options box, "keep original MKV" option. The ripped file is kept if conversion fails or is cancelled, with a Convert now button.
- Dashboard tab and a stats strip on Scan: scanned, not yet ripped, ripped but not converted, ready in Jellyfin; click-through filters in Library; notices for movies waiting to convert.
- Library: "Add Jellyfin movies" imports what Jellyfin already has and writes movie.nfo and poster.jpg into each movie's folder without touching existing files or videos.
- Database migration 3 (pipeline columns). 132 tests.

## 1.1.0

- New **Rip** tab: a wrapper around MakeMKV and HandBrakeCLI for movies. Detects the tools (hidden if absent), picks the main feature, rips with live progress, optionally encodes with a HandBrake preset (or direct MKV remux), then files the video with its NFO and poster in the Jellyfin Movies folder.
- Settings: Disc ripping section; tool path overrides, default drive, staging folder, remux default, default preset.
- Library shows a Ripped chip and a Rip button per movie.
- Database migration adds `ripped_at`. 98 tests.

## 1.0.0

First product release, rebuilt from the single-page prototype.

- Web app with Scan, Review, Library and Settings screens; installable as a PWA.
- Rapid batch scanning with a background queue, sound feedback, duplicate and typo detection.
- Automatic matching with a strict auto-accept rule; everything else goes to a Review queue.
- SQLite storage with schema migrations, automatic backups, rotation and restore.
- Jellyfin: folder, NFO and poster export; "already in Jellyfin" check.
- CSV export and import, including the prototype's CSV format.
- Optional password, signed sessions, Host-header and CSRF protections, strict CSP.
- Docker image, CI workflow and a 68-test suite.

The prototype is kept in `legacy/`.
