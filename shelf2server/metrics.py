"""Prometheus metrics in the text exposition format, without a client library."""
import threading
import time

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


def _esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(d):
    return "{" + ",".join('%s="%s"' % (k, _esc(v)) for k, v in sorted(d.items())) + "}" if d else ""


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self.started = time.time()
        self.requests = {}      # (method, route, status) -> count
        self.latency = {}       # route -> [bucket counts..., sum, count]
        self.counters = {}      # (name, labels tuple) -> value

    def observe_request(self, method, route, status, seconds):
        with self._lock:
            k = (method, route, int(status))
            self.requests[k] = self.requests.get(k, 0) + 1
            h = self.latency.setdefault(route, [0] * len(BUCKETS) + [0.0, 0])
            for i, b in enumerate(BUCKETS):
                if seconds <= b:
                    h[i] += 1
            h[-2] += seconds
            h[-1] += 1

    def inc(self, name, value=1, **labels):
        with self._lock:
            k = (name, tuple(sorted(labels.items())))
            self.counters[k] = self.counters.get(k, 0) + value

    def render(self, app):
        out = []

        def gauge(name, help_, value, labels=None, kind="gauge"):
            out.append("# HELP %s %s\n# TYPE %s %s\n%s%s %s" % (name, help_, name, kind, name, _labels(labels or {}), value))

        from . import __version__
        gauge("shelf2server_info", "Build information", 1, {"version": __version__})
        gauge("shelf2server_uptime_seconds", "Seconds since start", round(time.time() - self.started, 1))
        stats = app.db.stats()
        out.append("# HELP shelf2server_discs Discs in the library by pipeline state\n# TYPE shelf2server_discs gauge")
        for k, v in sorted(stats.items()):
            out.append('shelf2server_discs{state="%s"} %d' % (_esc(k), v))
        out.append("# HELP shelf2server_scans Scans by status\n# TYPE shelf2server_scans gauge")
        for k, v in sorted(app.db.scan_counts().items()):
            out.append('shelf2server_scans{status="%s"} %d' % (_esc(k), v))
        value = app.db.value_summary()
        gauge("shelf2server_collection_value_usd", "Sum of median prices", value["total"] or 0)
        out.append("# HELP shelf2server_job_running 1 while a job of this kind runs\n# TYPE shelf2server_job_running gauge")
        for kind, running in sorted(app.jobs_running().items()):
            out.append('shelf2server_job_running{kind="%s"} %d' % (kind, 1 if running else 0))
        with self._lock:
            out.append("# HELP shelf2server_http_requests_total HTTP requests\n# TYPE shelf2server_http_requests_total counter")
            for (m, r, s), n in sorted(self.requests.items()):
                out.append("shelf2server_http_requests_total%s %d" % (_labels({"method": m, "route": r, "status": s}), n))
            out.append("# HELP shelf2server_http_request_duration_seconds Request latency\n# TYPE shelf2server_http_request_duration_seconds histogram")
            for r, h in sorted(self.latency.items()):
                for i, b in enumerate(BUCKETS):
                    out.append("shelf2server_http_request_duration_seconds_bucket%s %d" % (_labels({"route": r, "le": b}), h[i]))
                out.append("shelf2server_http_request_duration_seconds_bucket%s %d" % (_labels({"route": r, "le": "+Inf"}), h[-1]))
                out.append("shelf2server_http_request_duration_seconds_sum%s %.6f" % (_labels({"route": r}), h[-2]))
                out.append("shelf2server_http_request_duration_seconds_count%s %d" % (_labels({"route": r}), h[-1]))
            names = sorted({n for n, _ in self.counters})
            for name in names:
                out.append("# TYPE %s counter" % name)
                for (n, labels), v in sorted(self.counters.items()):
                    if n == name:
                        out.append("%s%s %s" % (n, _labels(dict(labels)), v))
        return "\n".join(out) + "\n"
