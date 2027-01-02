# Changelog

## Unreleased

- TheDiscDB: when the community catalogue knows a disc, episodes, special features and the main movie are identified from it.
- Keep working while discs rip: converting and filing no longer hold up the drive, the next disc of a box set can be ripped while the last waits to be checked, and a whole season folder can be queued for upscaling.
- Upscaling jobs can be queued. The queue is saved to disk, and a job interrupted by closing the app or a crash starts again.
- Conversions use the graphics chip automatically (NVENC, Quick Sync, VCE, VideoToolbox) and fall back to the processor; Settings can force either. Upscaling's final encode now tries Intel, AMD and Apple encoders too.
- TV discs and box sets: rip the episodes on a disc, have titles matched by title card, metadata, AI and running time, confirm the list, and file them into season folders.
- Upscaling has an Auto choice (now the default): it picks the profile and interlacing from the picture size, field pattern, Library details and, with AI on, a few frames, and says why.
- Compare folder: see what is in the Movies folder but not marked done, what still needs ripping and what is missing.
- AI helpers now run tasks by themselves (check Jellyfin and the Movies folder, update the tiles and, if you allow it, tidy names), guided by `skill.md`. The Library's Ask box is gone.
- Optional AI helpers (Ollama or any OpenAI-compatible server, off by default): file-name suggestions in folder cleanup, titles from box photos, failed-job explanations and plain-language Library search.
- A conversion queue, optional multiple ripping stations and health alerts.
- Settings is now a dashboard: pick a category on the left (across the top on phones) and only its settings are shown.
- Tidy folders now renames videos and subtitles to `Title (Year)`, matching disc rips, cleans up messy one-movie folders, and picks up loose subtitles with the same title and year. The preview shows each rename. Turn it off in Settings to keep file names.
- Upscaling: Browse and Choose folder open the desktop's own file window (KDE, GNOME, macOS, Windows).
- Export looks for the movie you already have and writes its .nfo and poster beside it.

## 2.0.0

Hands-free shelf-to-Jellyfin, and the security and operations features needed to run it for a household or a team.

**Easier**
- Hands-free ripping (Settings, or the Scan page): scan the box, put the disc in, and it rips for the movie you just scanned, then opens the tray. Works in either order: a disc that goes in first waits for its barcode. A queue sets the order for a stack of discs. Linux detects discs with an ioctl (no spin-up); other systems ask MakeMKV.
- Main-title detection uses the TMDB runtime, so "play all" titles and copy-protection decoy playlists are no longer picked. Uncertain picks are flagged on the Rip screen, or stop and ask (Settings: "Stop and ask").
- Jellyfin scans its library automatically after a movie or export lands (debounced to one scan per batch). Also `POST /api/jellyfin/refresh`.
- Notifications to ntfy, Discord, Slack, Gotify or any JSON webhook: rip done ("insert the next disc"), rip failed, needs review, disc inserted, off-site backup failed.
- Camera scanning: scan barcodes with a phone or laptop camera (browsers with BarcodeDetector, over HTTPS or localhost).
- Live updates over server-sent events; polling slows down when the stream is connected.

**Accounts and security** (fixes the two critical review findings)
- Multiple users with roles: viewer, scanner, operator, admin. Every route is checked on the server.
- Server-side sessions: logout really ends the session, "sign out everywhere", per-device list, optional idle timeout. Restarts no longer sign everyone out (the old signed-cookie scheme was bound to a fresh `UPC_PASSWORD` hash on every start).
- Two-step sign-in (TOTP) for local accounts; admins can reset it.
- Single sign-on with OpenID Connect (authorization code + PKCE): Authentik, Keycloak, Authelia, Entra ID, Google, Okta, Pocket ID. Groups map to roles.
- API tokens (`Authorization: Bearer s2s_...`) with a role no higher than their owner's, optional expiry, revocable.
- Program paths and folders can no longer be pointed at arbitrary binaries or system folders: they are validated (a program path must be named like the program), admin-only, need a password confirmation after 15 minutes, and `UPC_LOCK_PATHS=1` makes them environment-only.
- DNS-rebinding protection when listening on the network (`UPC_ALLOWED_HOSTS`); with no accounts, only IP addresses and this machine's own names are answered.
- The first password set over the network needs a setup code printed in the server console.
- Login throttling is per user and address (so one person's typos do not lock out a whole office behind a proxy), with a bounded memory footprint; unknown usernames take as long as wrong passwords.
- `UPC_TRUSTED_PROXIES`: real client addresses and HTTPS detection behind a reverse proxy; `Secure` cookies and HSTS over HTTPS.
- Jellyfin import only writes inside the Movies folder from Settings, whatever path Jellyfin reports.
- Append-only audit log of every change (who, from where, what, result), searchable and exportable to CSV.

**Operations**
- Job history kept in the database (survives restarts) with who started each job.
- Prometheus `/metrics` (requests, latency histogram, library counts, queue sizes, job state, login failures), `/api/ready` readiness check, `X-Request-ID` on every response, JSON logs (`UPC_LOG_FORMAT=json`).
- Off-site backup copies to any S3-compatible store (AWS SigV4, standard library only); every backup gets an SQLite integrity check, and "Verify" re-checks a stored one. Restoring a backup never rolls back accounts, sessions, tokens or the audit log.
- Retention settings for the audit log, scan feed and job history.
- Bounded web server: thread cap with fast 503s, socket timeouts, capped event streams.
- Automatic backups run on the backup thread, never inside a request. Bad numbers in requests are 400s, not 500s. Concurrent poster downloads no longer share a temp file. A late Cancel can no longer stop the next rip.
- Docker image hardened (read-only root, non-root, no capabilities), multi-arch signed release images with SBOM and provenance, Helm chart, CodeQL, ruff, bandit, pip-audit, coverage, Dependabot.
- MIT license.
- CLI: `create-user`, `list-users`, `reset-mfa`, `set-password --user`.
- Database migration 7 (adds users, sessions, api_tokens, audit, jobs). 299 tests.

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
