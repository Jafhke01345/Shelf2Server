# Roadmap: making shelf-to-Jellyfin as easy as possible

Done in 2.0.0: hands-free ripping (disc-insert detection, rip queue, auto-eject), main-title picking by TMDB runtime,
automatic Jellyfin library scan, notifications, camera barcode scanning, live updates.

## Next (biggest time savers)
1. **Separate rip and encode queues.** Free the drive as soon as MakeMKV finishes, so the next disc can go in while HandBrake works. Persist both queues in SQLite so a restart resumes. (ARM does this.)
2. **TV series and box sets.** Rip every title within ±15% of TMDB's episode runtime, ask "Season N, disc M" once, and write `Show (Year)/Season 01/Show S01E03.mkv`. Most shelves are full of these, and TV is rejected today.
3. **TheDiscDB lookup.** Identify the disc by its content hash and get the exact main title, extras and episode map from the community database before guessing.
4. **One rip worker per drive.** Several drives rip in parallel. Turn on SQLite WAL mode with a busy timeout.
5. **Hardware encoding.** Detect NVENC, QSV and VAAPI from `HandBrakeCLI --help` and offer only what works. Encodes run 5 to 10 times faster.

## Then
6. **Extras** into Jellyfin's `featurettes/`, `behind the scenes/` and `trailers/` folders.
7. **Multiple versions** (theatrical and director's cut) named `Movie (Year) [tmdbid-N] - Directors Cut.mkv`.
8. **Blu-ray and UHD:** detect `BDMV/`, skip VobSub OCR (Blu-ray uses PGS subtitles), and choose a preset by resolution.
9. **Forced subtitles** written as `.en.forced.srt`.
10. **Read-error recovery:** a plain "clean the disc and retry" message, an automatic retry at lower speed, and a "problem discs" list.
11. **Disc ID without a UPC:** dvdid CRC64 of the IFO files and volume-label fallback, cached against TMDB.

## Later
12. Archive raw rips and hard-link them into the library.
13. A "missing / wanted" view, per-movie history, and overnight encode windows.
14. Cover or spine photo OCR for discs with no barcode.
15. PostgreSQL and multiple replicas, if one SQLite file ever becomes the limit.
