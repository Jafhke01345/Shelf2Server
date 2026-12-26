# Shelf2Server 2.x → 3.x Upgrade Blueprint

**Status:** Proposal only — no application code or production branch changes  
**Baseline:** `main` at `b6301a81c37b24846ba11126d998334bb002ca5d`  
**Prepared:** 2026-12-25

This plan is based on inspection of the current source tree, including the Python services, SQLite schema/migrations, HTTP routes, browser UI, tests, metrics, Docker packaging and existing roadmap. It is deliberately additive: preserve the working physical-disc → MakeMKV → HandBrake → Jellyfin workflow and the current Shelf2Server visual identity.

## 1. Product direction

Shelf2Server remains a **local-first physical-media ripping and processing station**. The machine attached to the optical drive performs the actual disc access, MakeMKV extraction and HandBrake encoding. Network clients are useful for collection browsing, scan review, job visibility and administration, but must not imply that a remote phone or browser can operate a disc drive it cannot physically access.

The primary product promise remains:

1. Insert a disc (or use the existing hands-free flow).
2. Identify the correct title safely.
3. Extract the source with MakeMKV.
4. Encode/remux with HandBrake according to explicit settings.
5. Preserve recoverable source data on failures.
6. Deliver correctly named media and metadata to Jellyfin.

New features must improve that loop, not distract from it.

## 2. Current implementation inventory

The following capabilities already exist in the inspected `main` branch and should be extended rather than recreated:

| Area | Existing implementation | Planning implication |
|---|---|---|
| Physical ripping | `rip.py`, MakeMKV orchestration, progress, cancellation, staging, conversion retry and original-MKV retention options | Treat as protected core; preserve its failure semantics |
| Hands-free workflow | `autorip.py`, drive-state detection, waiting disc, scan association, auto-eject flow | Extend carefully; separate per-drive state from global state |
| Barcode/catalog | `scanner.py`, `sources.py`, `matcher.py`, review workflow | Keep confidence-based matching and human review |
| Jellyfin | `jellyfin.py`, `jfimport.py`, NFO/export/import paths | Add TV/edition support without breaking current movie paths |
| Audio/subtitles | `audio.py`, `subs.py` | Reuse existing service patterns and test fixtures |
| Library maintenance | `tidy.py`, `cleaning.py`, `prices.py` | Add inventory/history through existing DB conventions |
| Persistence | SQLite in `db.py`, explicit schema migrations | Add durable job records before adding queue complexity |
| Backups | `backup.py`, retention and off-site support | Extend recovery tests for new job state |
| Security | `auth.py`, `oidc.py`, role-based access, sessions, MFA, audit and path/host controls | Build on existing authorization model |
| Observability | `metrics.py`, Prometheus `/metrics`, health/readiness routes, SSE live state | Add hardware telemetry as a distinct, optional layer |
| Deployment | Dockerfile, Compose, Helm deployment, CI and enterprise tests | Preserve simple native install; document hardware-specific container passthrough |
| Frontend | Vanilla JS in `static/app.js`, CSS variables in `static/style.css`, theme.js, dark/light/system themes | No framework rewrite or visual redesign |

### Verified gaps and constraints

- `metrics.py` currently exposes application metrics (HTTP counts/latency, library/scan state, collection value and running jobs). It does not currently collect host CPU, RAM, GPU, temperatures or per-volume capacity.
- `rip.py` currently has a single active rip/encode job guard; `tests/test_rip.py` explicitly tests that only one job runs at a time.
- The existing autorip queue is an in-memory list. It is not the same as a durable, independently persisted rip queue.
- The rip test suite explicitly verifies that TV ripping is not yet supported.
- The existing roadmap already proposes separate rip/encode queues, TV/box-set support, TheDiscDB, multiple drives, hardware encoding, extras, multiple versions, Blu-ray/UHD, forced subtitles, read-error recovery and disc IDs without UPC.
- The Dockerfile documents optical-drive passthrough as optional and platform-dependent. Container deployments need explicit device and permissions configuration.
- The app has zero mandatory Python runtime dependencies today. Keep optional telemetry and hardware integrations optional; do not make a heavyweight monitoring dependency mandatory for a basic rip station.
- Existing UI already supports dark, light and system themes. Preserve all three, while using the dark theme and its existing visual language as the default visual reference.

## 3. Non-negotiable visual preservation contract

**The current Shelf2Server interface is the design system. Do not replace it.**

Existing dark-theme tokens in `static/style.css` include the navy surfaces, cyan accent, subtle grid background, 12px radius, cyan glow, and existing semantic success/warning/error colors. Continue using CSS custom properties such as `--bg`, `--panel`, `--panel2`, `--line`, `--tx`, `--mut`, `--ac`, `--ok`, `--warn`, `--bad` and `--r`. Do not introduce a second palette or hard-code a competing visual language.

Preserve:
- Current header, brand mark, navigation, dashboard hierarchy and page structure.
- Existing typography, compact technical labels, card/panel treatment, borders, spacing, radii, grid background and restrained glow.
- Existing status colors and meanings.
- Responsive behavior and dark/light/system theme support.
- Existing interactions, terminology and navigation unless an explicit usability bug requires a narrowly scoped fix.

New hardware tiles should use the existing tile component conventions and semantic CSS variables. Graphs should be small, restrained sparklines or compact history panels, not oversized analytics charts. Advanced detail belongs behind a disclosure or a dedicated detail view. Do not turn the dashboard into a wall of gauges.

### Visual QA gates

1. Capture fresh screenshots from the user's actual running version before UI work: dashboard, scan/review, ripping, library, settings/admin, plus narrow mobile and desktop widths.
2. Store approved baseline screenshots outside production runtime data and record viewport, theme and test fixture state.
3. For each UI PR, compare before/after screenshots at the same viewport and theme.
4. Reject accidental layout shifts, palette drift, altered typography, navigation changes or card-density changes.
5. New widgets must look native to the existing dashboard. No feature may require a global redesign.

Repository screenshot PNGs are useful historical references, but fresh captures from the running installation are the authoritative baseline.

## 4. Prioritized implementation roadmap

Effort estimates are relative (S/M/L/XL), not calendar promises. Each phase should be its own reviewable pull request or small series of PRs.

### P0 — Protect the proven ripping workflow (M)

- Establish a reproducible baseline: run the complete existing test suite and CI; record current results before code changes.
- Add end-to-end regression fixtures for disc detection → MakeMKV → staged MKV → HandBrake → final library placement → Jellyfin metadata.
- Add interruption tests at every boundary: before MakeMKV, during extraction, after extraction, during encode, after encode and during final move.
- Verify that cancellation, power-loss simulation and restart never delete the only good source copy.
- Formalize job state transitions and idempotency: retrying a stage must not create duplicate final media or corrupt an existing file.
- Add structured job correlation IDs across logs, status APIs, audit events and notifications.

**Acceptance:** all existing tests pass; failure/retry behavior remains unchanged; a simulated process restart cannot silently lose a completed rip or overwrite an existing movie.

### P1 — Hardware monitoring and diagnostics (M)

Add an optional host telemetry service with a small normalized schema and platform adapters.

Initial metrics:
- CPU utilization and load average where available.
- RAM total/used/available and swap.
- Filesystem free/total/used for configured staging and library volumes.
- Per-job process CPU and memory where available.
- Optical-drive presence and current operation state, without repeatedly spinning up the disc.
- GPU utilization, memory, temperature and encoder utilization only when the platform exposes reliable data.
- Sensor availability and last sample time, so unsupported readings are shown as unavailable, never fabricated as zero.

GPU adapter strategy:
- NVIDIA: prefer NVML via an optional binding when installed; allow a carefully bounded `nvidia-smi` fallback.
- Intel: expose supported telemetry through available platform tooling; do not assume every Intel iGPU exposes a portable utilization API.
- AMD: use supported OS/vendor interfaces where available; do not promise equivalent telemetry on every OS.
- Windows, Linux and macOS: capability detection with graceful degradation.

Security and reliability:
- No arbitrary shell strings; subprocess calls use argument arrays, strict timeouts and known executable paths.
- Never expose raw environment variables, command lines containing secrets or host filesystem paths to ordinary users.
- Sampling is bounded (e.g. 2–5 second UI refresh with slower history persistence); no tight polling loops.
- Metrics endpoint remains admin-only by default and must not leak hardware serials or sensitive host details.

UI: add a compact “SYSTEM” row or collapsible system-health card using the current tile styles. Show CPU, memory, GPU (only if available) and storage. Keep temperature and per-device detail in an expanded view. Respect dark/light/system tokens.

**Acceptance:** telemetry works when optional libraries/tools are absent; no metrics are invented; unsupported GPU shows “Not available”; monitoring does not block ripping or materially consume CPU.

### P2 — Hardware-aware HandBrake encoding (L)

- Detect encoder capabilities from the installed HandBrakeCLI version and actual encoder availability, not just GPU brand.
- Probe NVIDIA NVENC, Intel QSV and AMD/VAAPI paths where HandBrake supports them on that OS/build.
- Separate “detected” from “usable”: perform a short non-destructive encode capability check before enabling a hardware profile.
- Preserve the existing software presets as the known-good fallback.
- Add user-selectable profiles: best compatibility, balanced, faster hardware encode and custom advanced settings.
- Show selected encoder, source/target resolution, estimated output size only when defensible, and whether hardware or software encoding is active.
- Never silently switch encoder or quality settings. Make fallback visible and record it in job history.
- Support per-job override and a safe default in Settings.
- Add optional GPU telemetry during encoding, tied to the actual HandBrake process.

Important: “GPU acceleration” is not one universal switch. Hardware decode, hardware encode and video filters vary by GPU, driver, OS, HandBrake build and codec. Expose only combinations verified on the host.

**Acceptance:** known-good software encode remains available; hardware encode is opt-in until tested; unsupported combinations are hidden or disabled with an explanation; output is playable and metadata/audio/subtitle behavior remains correct.

### P3 — Durable dual-queue and multi-drive architecture (L/XL)

- Persist extraction jobs and encode jobs separately in SQLite.
- On successful MakeMKV completion, safely enqueue the staged MKV for encoding and release the optical drive so the next disc can be inserted.
- Use explicit queue/job tables, state transitions, retry counters, timestamps, lease/heartbeat fields and error summaries.
- On restart, reconcile stale “running” leases and resume only from safe checkpoints. Do not re-run a destructive stage automatically if its output is ambiguous.
- Add one extraction worker per detected drive, with a configurable global encode concurrency limit based on CPU/GPU capability.
- Use SQLite WAL and a busy timeout only after validating backup/restore and concurrency behavior.
- Add fair scheduling, pause/resume, cancel, retry and priority controls.
- Prevent two workers from writing the same destination; reserve destination paths transactionally.
- Keep original MKVs until final encode verification succeeds, according to the user's retention setting.

**Acceptance:** multiple drives can rip independently; encode queue survives restart; no duplicate destination writes; cancellation and retries are deterministic; one busy encoder cannot block disc extraction unnecessarily.

### P4 — Media format and collection expansion (L)

- TV series and box sets: identify episodes by runtime and disc structure; ask for season/disc mapping when uncertain; create Jellyfin-compatible season paths and episode naming.
- Blu-ray and UHD: detect BDMV structures, support MakeMKV title discovery, PGS subtitle handling and resolution-aware presets. Validate optical drive passthrough and host tooling.
- Multiple editions/versions: distinguish theatrical, extended and director's cuts without treating them as duplicates.
- Extras: map bonus features into Jellyfin-supported extras folders with user review when identification confidence is low.
- Forced subtitles: preserve forced flags and create clearly named sidecar files only when conversion is reliable.
- Disc identity without UPC: content-derived identifiers and volume-label fallback, with collision-safe matching and manual confirmation.
- Read-error recovery: classify errors, offer conservative retry/lower-speed options only when supported by the drive/tool, and maintain a problem-disc queue.

**Acceptance:** movie-only workflows remain unchanged; TV/Blu-ray paths are opt-in until fully tested; ambiguous title/episode/extra mappings always require review.

### P5 — Storage, integrity and collection management (M)

- Storage dashboard for configured staging, media and backup volumes, with reserved-space estimates and low-space warnings.
- Capacity forecasting based on actual recent encode output, not generic bitrate assumptions.
- Preflight space checks for both staging and final destination.
- Optional checksum verification for staged and final outputs; record algorithm and checksum in job history.
- Duplicate detection using normalized metadata plus file fingerprints; never delete automatically.
- Physical inventory: barcode, format, edition, condition, storage location, owned physical copy vs digital file, and rip/encode history.
- Wanted/missing view, per-title history and optional overnight encode windows.
- Multiple destinations and explicit routing rules; avoid silently moving existing files.

**Acceptance:** all destructive cleanup is opt-in, reversible where practical, logged and protected by confirmation.

### P6 — Enterprise operations and security (M)

- Health/readiness/liveness endpoints with documented semantics.
- JSON structured logs with request ID, user ID (non-secret), job ID, stage and duration.
- Metrics for queue depth/age, stage duration, retry/failure counts, encoder selection, disk-space thresholds and hardware telemetry availability.
- Alerting integrations for failed jobs, stuck queues, low disk, backup failure and host thermal warnings; rate-limit notifications.
- Granular permissions separating catalog review, disc operation, library maintenance, settings, user administration and audit access.
- API token scopes, expiry, revocation and last-used metadata.
- OIDC claim validation hardening, including audience/authorized-party handling where applicable, issuer and nonce/state protections, clock-skew policy and regression tests.
- Backup/restore drills, migration rollback strategy and disaster-recovery documentation.
- Dependency and container image scanning, SBOM generation, signed release artifacts and reproducible release notes.
- Retention controls for audit and job history; privacy-conscious log redaction.

**Acceptance:** operational features do not make a home install harder; enterprise controls are optional and default-safe; no secret or sensitive host detail appears in logs or metrics.

### P7 — Multi-station orchestration (XL, optional long-term)

A central dashboard may monitor multiple independent Shelf2Server stations, but each station remains responsible for its own optical drives, MakeMKV, HandBrake and local staging.

- Authenticated station registration with revocable credentials.
- Heartbeat and capability reporting.
- Central read-only fleet status and job visibility.
- Explicit job dispatch only to a station with the required drive/media/tool capabilities.
- No shared writable SQLite database over a network filesystem.
- Per-station queues and local recovery remain authoritative.

This is a separate optional architecture, not a prerequisite for improving a single-machine installation.

## 5. Enterprise-level ideas beyond the earlier suggestions

These are worthwhile differentiators, ranked below core ripping reliability:

1. **Job provenance ledger:** immutable record of source disc identity, tool versions, exact encoder, preset, command options (redacted), timestamps, checksums and final destination.
2. **Reproducible media profiles:** export/import named encoding profiles and bind them to codec/resolution/source rules.
3. **Preflight compatibility report:** before ripping, report available drive, MakeMKV, HandBrake, encoders, write permissions, staging capacity and Jellyfin connectivity.
4. **Media quality verification:** verify container readability, expected streams, duration sanity, file size and optional checksum after each stage.
5. **Safe maintenance mode:** pause new jobs, let active jobs finish or checkpoint, then perform DB migration/backup/upgrade.
6. **Release rollback:** retain previous application version and document schema compatibility so upgrades can be reversed safely.
7. **Station capability profiles:** identify host OS, drives, codecs, encoders, storage and tool versions to explain why a feature is or is not available.
8. **Audit-friendly operator history:** who scanned, approved a match, started/cancelled a rip, changed an encode profile or moved a file.
9. **Read-only remote mode:** network users can browse library and monitor jobs without being granted physical drive or destructive-operation permissions.
10. **Operational service levels:** track queue wait, rip duration, encode duration, failure rate and backup recency to help diagnose bottlenecks.

## 6. Architecture guardrails

- Keep the application local-first and dependency-light.
- Prefer standard library and optional adapters; do not make psutil, NVML or a vendor SDK mandatory.
- Keep all durable job state in SQLite migrations; do not use in-memory lists as the only source of truth for work that must survive a restart.
- Do not put long-running hardware probes or media processes in HTTP request handlers.
- Preserve subprocess safety: argument arrays, bounded timeouts, controlled environment, known binaries and cancellation.
- Keep the current single-machine install simple. Docker/Helm are deployment options, not requirements for core functionality.
- Avoid network-shared SQLite and avoid premature PostgreSQL conversion. Revisit PostgreSQL only if measured concurrency/availability requirements justify it.
- Treat filesystem paths, media metadata, NFO contents, external API responses and user-supplied HandBrake options as untrusted input.
- Keep security-sensitive routes role-protected and add tests for every new route.

## 7. Suggested delivery sequence

| PR | Scope | Risk | Release gate |
|---|---|---|---|
| 0 | Baseline CI/test report, job-state map, UI screenshots | Low | Existing suite green; visual baselines approved |
| 1 | Hardware telemetry service + admin API + compact dashboard card | Medium | Platform tests, graceful degradation, visual comparison |
| 2 | HandBrake capability detection and opt-in hardware profiles | High | Real encode matrix on target hardware; software fallback verified |
| 3 | Durable rip/encode queue schema and restart reconciliation | High | Fault-injection and restart tests |
| 4 | Multi-drive extraction workers and bounded encoders | High | Concurrent physical-drive soak test |
| 5 | TV/box-set support | High | Real-disc fixtures and Jellyfin library validation |
| 6 | Blu-ray/UHD support | High | Real BDMV discs, PGS/audio/subtitle checks |
| 7 | Storage/integrity/inventory | Medium | Non-destructive behavior and migration tests |
| 8 | Enterprise observability/security/release hardening | Medium | Security regression suite and deployment docs |
| 9 | Optional multi-station management | Very high | Separate architecture review and threat model |

## 8. Confirmed deployment and hardware requirements

The owner has confirmed the following project requirements:

- **Operating systems:** multi-architecture support is required; the exact host OS/platform mix is still to be confirmed from the forthcoming hardware photos and deployment details.
- **Install modes:** support both native installation and Docker.
- **Disc formats:** DVD, Blu-ray and UHD Blu-ray are all in scope.
- **Drive topology:** support a single-drive setup and an expandable multi-drive configuration.
- **CPU/GPU:** exact models are pending photos of the host rig. Do not assume a vendor, model, encoder, driver or platform capability until detected or confirmed.

### Cross-platform strategy

“Peak condition for all architectures” means capability-based optimization, not pretending every platform exposes identical hardware features.

- Build a common telemetry and encoder-capability interface with OS/vendor-specific adapters.
- Detect the actual OS, CPU architecture, CPU features, GPU vendor/model, driver, HandBrake build and available encoders at runtime.
- Prefer native host execution for optical-drive access and hardware telemetry when Docker device passthrough cannot expose required capabilities.
- Make Docker support explicit: document device mappings, permissions, GPU runtime requirements, host paths and limitations per platform.
- Keep the native install path first-class; neither install mode should be a second-class afterthought.
- Provide graceful fallbacks when a GPU API, sensor, codec or device is unavailable.
- Maintain a tested compatibility matrix rather than promising universal support without hardware validation.

### Format-specific implementation gates

- DVD, Blu-ray and UHD Blu-ray require separate real-disc test coverage, including title selection, audio/subtitle preservation, chapter handling and output verification.
- UHD support must validate the actual optical drive, firmware, host OS, MakeMKV version and disc access path. Do not infer UHD capability from a GPU model.
- Multiple optical drives require per-drive discovery, locking, health/error state and independent extraction workers; encode concurrency remains separately bounded by CPU/GPU capacity.

### Remaining questions (awaiting the rig photos)

1. Exact host CPU model(s), GPU model(s), RAM and storage layout.
2. Which operating systems and CPU architectures must be supported in the first release (for example x86-64 Windows/Linux, ARM64 Linux/macOS).
3. Which optical drives and connection types are available, and which are UHD-capable.
4. Which GPU(s) are physically installed and which OS will run HandBrake most often.

The owner recommends broad architecture support, both native and Docker installation modes, all three disc formats, and single-to-multiple-drive scalability. Hardware-specific tuning remains pending the photos and capability detection.

## 9. Definition of done for every upgrade



- Existing tests pass and new tests cover the new behavior.
- Physical ripping and current HandBrake output remain regression-tested.
- No migration loses user data; backup/restore tests cover schema changes.
- No feature silently deletes, overwrites or moves existing media.
- UI changes pass screenshot comparison in dark, light and system themes at desktop and mobile widths.
- New hardware features degrade gracefully when unsupported.
- Documentation covers configuration, permissions, rollback and troubleshooting.
- Changes land on a feature branch and are delivered as reviewable pull requests; `main` is not modified directly.

---

**Recommendation:** Start with PR 0 and P1 hardware monitoring, then P2 hardware-aware HandBrake profiles. In parallel, design (but do not rush) the durable dual-queue model. Hardware monitoring is a contained feature that adds immediate value without changing the proven disc pipeline; queue redesign is the highest-impact architectural change and deserves a dedicated test and migration plan.


## 10. Confirmed primary reference workstation: AORUS SUPREME 5 (AS5A7N9-5000)

User-supplied specifications (verify at runtime before relying on them):

| Component | Supplied specification | Engineering implication |
|---|---|---|
| OS | Windows 11 Home | First end-to-end validation platform |
| CPU | AMD Ryzen 7 9800X3D, 8 cores | x86-64 / AMD64 reference; benchmark worker limits |
| GPU | AORUS GeForce RTX 5090 MASTER, 32 GB GDDR7 | NVIDIA Blackwell-class; prioritize verified NVENC/NVDEC where supported |
| RAM | 64 GB DDR5-5600 | Good headroom, but bound concurrency and memory |
| Motherboard | GIGABYTE X870E AORUS PRO | AM5 / PCIe 5.0 platform |
| Storage | 2 TB Gen5 NVMe SSD | Candidate staging volume; not necessarily library storage |
| PSU/cooling | 1000 W ATX 3.1; 360 mm AIO | Monitor trustworthy sensors only; never change BIOS, fan curves or power limits |
| Network | Wi-Fi 7 / 2.5 GbE | Prefer wired LAN for large transfers where available |

### Reference-host priorities

1. Validate Windows 11 x64 first, while keeping Windows-specific APIs out of core services.
2. Detect HandBrakeCLI version and enumerate actual encoders. Offer NVENC only when the installed driver, HandBrake build and codec/profile expose a working encoder.
3. Use a short, temporary, non-destructive capability probe. GPU model alone does not prove a usable encoder.
4. NVIDIA telemetry: optional NVML binding first, bounded `nvidia-smi` fallback. If unavailable, show telemetry as unavailable without disabling encoding.
5. Use the Ryzen CPU as software-encode fallback and for CPU-bound filters/audio/subtitles. Benchmark actual media before choosing concurrent encode limits.
6. Use NVMe for staging only when configured and preflight space passes. Preserve source MKVs until final output verification succeeds.
7. Do not automatically overclock, undervolt, alter BIOS, fan curves or power limits.

### Cross-platform architecture strategy

The AORUS PC is the reference benchmark host, not the only supported architecture.

- **Core:** platform-neutral Python and SQLite; no mandatory vendor SDKs.
- **Windows x64:** native deployment first; NVIDIA telemetry and HandBrake/MakeMKV capability detection.
- **Linux x86-64:** native and Docker first-class; document NVIDIA Container Toolkit/device passthrough; Intel/AMD telemetry and VAAPI only when available.
- **macOS:** support only workflows whose optical-drive, MakeMKV and HandBrake dependencies are actually available. Detect Apple Silicon ARM64 and Intel x86-64 separately. Do not promise NVIDIA acceleration on modern macOS.
- **Docker:** distinguish container metrics from host metrics. Never report cgroup-limited CPU/RAM as whole-host utilization. Hardware telemetry requires explicit host integration and least-privilege device access.
- **CPU architectures:** x86-64/AMD64 first; ARM64 where dependencies and media tools are available. No feature-parity claim without CI and physical hardware validation.

### Performance policy

- Initially one active extraction per physical drive, subject to drive/tool stability.
- Decouple extraction and encoding so a verified extraction can release the optical drive.
- Start with one encode worker on the reference host. Benchmark software encode, NVENC, mixed workloads and simultaneous extraction before raising concurrency.
- Offer quality/balanced/speed profiles; retain the existing known-good software profile.
- Never silently lower quality, bitrate, resolution, audio or subtitle settings to improve throughput.
- Measure end-to-end throughput and output integrity, not GPU utilization alone.
- Show temperatures/thermal throttling only when trustworthy sensors exist; warn rather than control cooling.

### Runtime facts still to verify

The supplied description does not establish actual free disk space, filesystem, optical drive models/interfaces, BIOS settings, installed NVIDIA driver, HandBrake or MakeMKV versions, Docker Desktop/WSL2 configuration, or whether the drives are passed through to containers. Detect or ask before depending on these details.

## 11. Updated delivery recommendation

1. Capture the live Shelf2Server UI and record a successful DVD/Blu-ray workflow on Windows 11.
2. Add read-only hardware inventory and telemetry adapters, starting with Windows CPU/RAM/filesystem and NVIDIA GPU metrics.
3. Add HandBrake capability reporting and an opt-in verified NVENC profile while preserving the current software profile.
4. Benchmark representative DVD, Blu-ray and UHD workflows with stream-integrity checks. UHD depends on the actual optical drive, firmware, MakeMKV support and disc compatibility; an RTX 5090 does not solve optical-drive or disc-access requirements.
5. Port adapter contracts to Linux and Docker, then macOS/ARM64 where the media toolchain permits.
6. Increase concurrency and add multi-drive extraction only after repeatable benchmarks and fault-injection tests.

Interpret “peak performance across architectures” as the best verified configuration per host, not one universal setting or a promise of identical capability on every OS/GPU combination.


## 12. Operating-system clarification: EndeavourOS is the user's active environment

The user has clarified that they run **EndeavourOS**. Treat EndeavourOS (Arch Linux-based) as the active primary development and validation environment unless the user later confirms a dual-boot or separate Windows installation. The earlier Windows 11 specification came from the supplied prebuilt listing and must not be treated as confirmation that Windows is currently installed or used.

### Updated platform order

1. **EndeavourOS / Arch Linux x86-64:** first native integration and performance validation target on the Ryzen 7 9800X3D + RTX 5090 workstation.
2. **Linux Docker:** first container validation target on the same machine, with explicit optical-device and NVIDIA GPU passthrough.
3. **Windows 11 x64:** supported platform target and CI/build validation, but not assumed to be the user's active OS.
4. **Other Linux distributions:** Ubuntu/Debian/Fedora family compatibility through documented dependencies and capability detection; avoid Arch-only assumptions in core code.
5. **macOS and ARM64:** capability-based support after Linux/Windows workflows are stable and media-tool dependencies are verified.

### EndeavourOS-specific engineering notes

- Use distribution-neutral Linux interfaces in application code. Do not shell out to `pacman` or assume Arch package names from runtime services.
- Document optional host packages and NVIDIA driver prerequisites separately from the core Python install.
- Detect the actual NVIDIA driver, `nvidia-smi`, NVENC availability in HandBrakeCLI, MakeMKV and optical devices at runtime.
- For Docker, validate NVIDIA Container Toolkit configuration and explicit `/dev/sr*` device access; never assume that host GPU or optical drives are automatically visible in the container.
- Keep udev permissions and optical-drive group membership least-privilege; do not recommend running the whole application as root as a convenience.
- Keep the host's native install fully supported; Docker must not become a requirement to access GPU or drives.
- Build a diagnostic/preflight command that reports missing tools, versions, GPU/encoder visibility, optical-drive visibility, mount paths and writable staging/library destinations without changing host configuration.

### Updated first milestone

Before changing the dashboard, implement and test a read-only Linux hardware/tool inventory on EndeavourOS. It should report capability and availability, not modify drivers, install packages, change permissions or tune the machine. Capture the existing dashboard at the same viewport/theme before adding the compact telemetry panel. Windows and Docker adapters follow behind the same normalized interface.


## 13. Confirmed deployment choice: native EndeavourOS first; Docker is intentional secondary option

The user has clarified that Shelf2Server runs **directly on EndeavourOS**, not inside Docker. Docker support was an intentional design choice for portability and deployment flexibility, not the current runtime.

Implementation implications:

- Treat the native EndeavourOS process as the authoritative primary deployment and performance baseline.
- Native Shelf2Server should access host NVIDIA telemetry, HandBrakeCLI, MakeMKV and optical devices through normal host permissions and configured executable paths.
- Do not introduce Docker, container runtime dependencies, NVIDIA Container Toolkit or device passthrough into the native install path.
- Keep Docker as a separately tested, first-class optional deployment target. Its setup must explicitly document GPU and optical-drive device access and must not dictate native architecture.
- Ensure diagnostics clearly identify the active deployment mode (native vs container) and report host/container resource scope accurately.
- Prioritize native Linux hardware monitoring and verified NVENC capability first; validate Docker parity afterward.
