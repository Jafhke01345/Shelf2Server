# Shelf2Server repository audit — December 2026

This note supplements the Enterprise Upgrade Blueprint. It records code-backed findings and separates repository documentation from operator-confirmed real-world behavior.

## Operator-confirmed facts

- The operator reports extensive successful testing with physical discs and says the current ripping workflow works very well. This operational experience takes precedence over the stale limitation statement currently present in README.md.
- Primary host: EndeavourOS, native installation.
- Docker is an intentional, supported deployment option, not the primary runtime.
- Reference workstation: GIGABYTE AORUS SUPREME 5; AMD Ryzen 7 9800X3D; NVIDIA GeForce RTX 5090 32 GB; 64 GB DDR5; 2 TB Gen5 NVMe; Windows 11 hardware listing, with EndeavourOS confirmed as the actual operating system.
- Desired media scope: DVD, Blu-ray and UHD Blu-ray; single-drive and expandable multi-drive configurations.
- UI appearance must remain recognizably identical to the current Shelf2Server design.

## Confirmed implementation facts

### Ripping and drives
- `shelf2server/rip.py` discovers MakeMKV and HandBrake from configured paths/PATH, enumerates MakeMKV drives, parses title metadata, chooses a main title using TMDB runtime where available, and invokes both programs with argument arrays rather than a shell.
- The service has one active rip/encode job guard. The current tests explicitly assert this behavior. Multi-drive discovery exists, but concurrent extraction/encoding orchestration is not implemented as independent workers yet.
- The service stages the ripped MKV and supports retrying conversion when an encode fails. Existing safety and non-overwrite behavior are protected requirements.
- `shelf2server/autorip.py` polls optical-drive state on Linux using the CD-ROM ioctl where possible and associates inserted discs with queued/recently scanned movies. Its queue is an in-memory list, not a durable multi-worker scheduler.
- At startup, RipService removes temporary `job-*` directories from its default `data/rips` work area. The pending-MKV directory is separate; recovery tests must explicitly cover the default and custom staging paths before changing cleanup behavior.

### Monitoring
- `shelf2server/metrics.py` currently exports application-level Prometheus metrics: HTTP request counts/latency, library/scan counts, collection value and running job kinds.
- No host CPU/RAM/GPU/temperature/filesystem telemetry adapter was found in the inspected metrics implementation.
- Hardware telemetry should be a separate optional service; unsupported readings must be represented as unavailable, not zero.

### HandBrake and GPU
- Existing presets are parsed from the installed HandBrakeCLI, with fallback preset names if listing fails.
- The current ripping code does not implement a verified hardware-encoder capability probe or select NVENC/QSV/VAAPI based on actual installed encoder support.
- Do not assume that an RTX 5090 alone guarantees NVENC availability inside every HandBrake build/container. Probe the installed HandBrake build and perform a non-destructive test before offering a hardware profile.
- Preserve software encoding as a known-good option and make encoder choice/fallback explicit.

### Docker
- `Dockerfile` builds a Python application image. Its optional `WITH_TOOLS=1` layer installs FFmpeg and MKVToolNix; it does not install MakeMKV or HandBrake.
- `docker-compose.yml` documents optical device passthrough as optional, but its example device mapping is commented out.
- NVIDIA container runtime/toolkit access, host driver compatibility, optical device permissions, and MakeMKV/HandBrake provisioning need explicit deployment documentation and tests. Native EndeavourOS must not inherit container limitations.

### Platform and test coverage
- `pyproject.toml` declares Python >=3.9 and no mandatory runtime dependencies.
- CI runs the unit suite on Ubuntu, Windows and macOS, with Python version coverage on Ubuntu.
- The ripping tests use stand-in executables. README currently says physical ripping has not been run on a real disc; this conflicts with the operator's report of extensive successful physical-disc testing and should be corrected after documenting the actual supported host/drive/media test matrix.
- The README also says Docker cannot see a disc drive on macOS or Windows; preserve this caveat unless a specific supported host/runtime passthrough configuration is demonstrated.

## Immediate engineering priorities

1. Establish and record the current test/CI baseline before modifying application code.
2. Update stale documentation to reflect the operator's real-disc validation, without overstating untested OS/drive combinations.
3. Add a native EndeavourOS capability report: OS/kernel/architecture, CPU, RAM, GPU/driver, MakeMKV, HandBrake version, available encoders, optical drives, staging/library filesystems and permissions.
4. Add optional CPU/RAM/filesystem telemetry first; add GPU telemetry through capability adapters (NVML/nvidia-smi on NVIDIA where available, with graceful unsupported states elsewhere).
5. Add a HandBrake encoder capability probe and a short test encode before enabling NVENC profiles. Do not silently alter quality settings.
6. Design durable, separate extraction and encode queues before implementing concurrent multi-drive work. Preserve per-disc source retention and destination collision protection.
7. Test Docker GPU and optical-drive passthrough separately from native EndeavourOS.
8. Capture fresh screenshots from the operator's running installation before UI changes. Existing CSS tokens and components remain the only design system; preserve dark/light/system themes, navigation, typography, card density, spacing, and responsive behavior.

## Scope discipline

This is an audit note, not authorization to merge or deploy application changes. Keep all implementation work on feature branches and deliver reviewable pull requests. Never change the production branch or replace the established UI theme as part of this roadmap.
