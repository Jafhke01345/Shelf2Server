"""Best-effort host hardware telemetry for Shelf2Server.

This module is deliberately optional and dependency-free. It never changes
encoder settings or assumes that a GPU/temperature sensor is available.
"""
import os
import platform
import shutil
import subprocess
import time
import threading


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            return stream.read()
    except (OSError, ValueError):
        return ""


def _run(args, timeout=2):
    try:
        result = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=timeout, check=False,
        )
        return result.stdout if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _linux_memory():
    values = {}
    for line in _read_text("/proc/meminfo").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                values[parts[0].rstrip(":")] = int(parts[1]) * 1024
            except ValueError:
                # Ignore malformed or unavailable kernel counters.
                continue
    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if not total:
        return {"total_bytes": None, "used_bytes": None, "percent": None}
    used = max(0, total - (available if available is not None else values.get("MemFree", 0)))
    return {"total_bytes": total, "used_bytes": used,
            "percent": round(used * 100 / total, 1)}



def _linux_cpu_times():
    """Return aggregate Linux CPU counters, or None when /proc is unavailable."""
    for line in _read_text("/proc/stat").splitlines():
        if line.startswith("cpu "):
            try:
                values = [int(value) for value in line.split()[1:]]
            except ValueError:
                return None
            if len(values) < 4:
                return None
            return sum(values), values[3] + (values[4] if len(values) > 4 else 0)
    return None


def _nvidia_gpus():
    binary = shutil.which("nvidia-smi")
    if not binary:
        return []
    output = _run([
        binary, "--query-gpu=name,utilization.gpu,utilization.memory,memory.total,memory.used,temperature.gpu",
        "--format=csv,noheader,nounits",
    ])
    devices = []
    for line in output.splitlines():
        fields = [part.strip() for part in line.split(",")]
        if len(fields) != 6:
            continue
        def number(value):
            try:
                return float(value)
            except ValueError:
                return None
        devices.append({
            "vendor": "nvidia", "name": fields[0],
            "utilization_percent": number(fields[1]),
            "memory_utilization_percent": number(fields[2]),
            "memory_total_mb": number(fields[3]),
            "memory_used_mb": number(fields[4]),
            "temperature_c": number(fields[5]),
        })
    return devices


def _linux_temperatures():
    readings = []
    root = "/sys/class/thermal"
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return readings
    for name in names:
        if not name.startswith("thermal_zone"):
            continue
        base = os.path.join(root, name)
        raw = _read_text(os.path.join(base, "temp")).strip()
        try:
            value = float(raw)
        except ValueError:
            continue
        if abs(value) > 1000:
            value /= 1000.0
        label = _read_text(os.path.join(base, "type")).strip() or name
        readings.append({"label": label, "temperature_c": round(value, 1)})
    return readings


def _filesystem(path):
    try:
        stats = os.statvfs(path)
        total = stats.f_blocks * stats.f_frsize
        free = stats.f_bavail * stats.f_frsize
        return {"path": os.path.abspath(path), "total_bytes": total,
                "free_bytes": free, "used_bytes": max(0, total - free),
                "percent": round((total - free) * 100 / total, 1) if total else None}
    except (AttributeError, OSError):
        # Windows and unusual filesystems: report unavailable, never fabricate.
        return {"path": os.path.abspath(path), "total_bytes": None,
                "free_bytes": None, "used_bytes": None, "percent": None}


class HardwareMonitor:
    """Collect a fresh, bounded-time snapshot of host hardware."""

    def __init__(self, storage_paths=None):
        self.storage_paths = storage_paths if callable(storage_paths) else list(storage_paths or [])
        self._cpu_previous = None
        self._lock = threading.Lock()

    def _sample_linux_cpu(self):
        current = _linux_cpu_times()
        if current is None:
            return None
        with self._lock:
            previous = self._cpu_previous
            self._cpu_previous = current
        if previous is None:
            return None
        total_delta, idle_delta = current[0] - previous[0], current[1] - previous[1]
        if total_delta <= 0:
            return None
        return round(max(0.0, min(100.0, (total_delta - idle_delta) * 100.0 / total_delta)), 1)

    def snapshot(self):
        system = {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "processor": platform.processor() or None,
            "logical_cpu_count": os.cpu_count(),
            "sampled_at": time.time(),
        }
        memory = _linux_memory() if system["system"] == "Linux" else {
            "total_bytes": None, "used_bytes": None, "percent": None,
        }
        # psutil is optional: use it when already installed, without making it
        # a runtime requirement or blocking startup when it is absent.
        try:
            import psutil
            vm = psutil.virtual_memory()
            memory = {"total_bytes": int(vm.total), "used_bytes": int(vm.used),
                      "percent": float(vm.percent)}
            system["cpu_percent"] = psutil.cpu_percent(interval=None)
        except ImportError:
            # Linux can provide a non-blocking delta without third-party packages.
            system["cpu_percent"] = self._sample_linux_cpu() if system["system"] == "Linux" else None
        except (OSError, RuntimeError):
            system["cpu_percent"] = None
        gpus = _nvidia_gpus()
        if not gpus:
            # Explicitly say unavailable rather than presenting 0% as a reading.
            gpus = []
        return {
            "system": system,
            "memory": memory,
            "gpus": gpus,
            "temperatures": _linux_temperatures() if system["system"] == "Linux" else [],
            "storage": [_filesystem(path) for path in (self.storage_paths() if callable(self.storage_paths) else self.storage_paths)],
        }
