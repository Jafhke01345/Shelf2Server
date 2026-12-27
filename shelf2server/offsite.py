"""Off-site backup copies to any S3-compatible store (AWS S3, Backblaze B2, MinIO, Wasabi, Cloudflare R2).

Plain AWS Signature Version 4 over HTTPS with the standard library; path-style addressing so it works with MinIO
and custom endpoints. Each local backup is uploaded once, right after it is made, in a background thread.
"""
import datetime
import hashlib
import hmac
import logging
import os
import threading
import urllib.parse

log = logging.getLogger("shelf2server.offsite")


class OffsiteError(Exception):
    pass


def _sign(key, msg):
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sigv4_headers(method, url, region, access_key, secret_key, body=b"", extra=None, now=None, service="s3"):
    """Headers for one signed request (Authorization, x-amz-date, x-amz-content-sha256 and the extra ones)."""
    t = now or datetime.datetime.now(datetime.timezone.utc)
    amz_date, day = t.strftime("%Y%m%dT%H%M%SZ"), t.strftime("%Y%m%d")
    u = urllib.parse.urlsplit(url)
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {"host": u.netloc, "x-amz-date": amz_date, "x-amz-content-sha256": payload_hash}
    for k, v in (extra or {}).items():
        headers[k.lower()] = str(v).strip()
    names = sorted(headers)
    canonical_query = "&".join("%s=%s" % (urllib.parse.quote(k, safe="-_.~"), urllib.parse.quote(v, safe="-_.~"))
                               for k, v in sorted(urllib.parse.parse_qsl(u.query, keep_blank_values=True)))
    canonical = "\n".join([method, urllib.parse.quote(u.path or "/", safe="/-_.~%" if service == "s3" else "/-_.~"), canonical_query,
                           "".join("%s:%s\n" % (n, headers[n]) for n in names), ";".join(names), payload_hash])
    scope = "%s/%s/%s/aws4_request" % (day, region, service)
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _sign(_sign(_sign(_sign(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (
        access_key, scope, ";".join(names), signature)
    headers.pop("host")
    return headers


class Offsite:
    def __init__(self, app):
        self.app = app
        self._lock = threading.Lock()
        self.last = {"state": "off", "name": "", "at": None, "message": ""}

    def configured(self):
        c = self.app.config
        return all(c.get(k) for k in ("backup_s3_endpoint", "backup_s3_bucket", "backup_s3_access_key", "backup_s3_secret_key"))

    def status(self):
        with self._lock:
            return dict(self.last, configured=self.configured())

    def _url(self, name):
        c = self.app.config
        endpoint = c.get("backup_s3_endpoint").rstrip("/")
        if not endpoint.startswith("https://") and not endpoint.startswith("http://localhost") and not endpoint.startswith("http://127.0.0.1"):
            raise OffsiteError("Use an https:// address for the backup store")
        prefix = (c.get("backup_s3_prefix") or "").strip("/")
        key = (prefix + "/" if prefix else "") + name
        return "%s/%s/%s" % (endpoint, urllib.parse.quote(c.get("backup_s3_bucket"), safe=""), urllib.parse.quote(key, safe="/-_.~"))

    def upload(self, path):
        c = self.app.config
        name = os.path.basename(path)
        with open(path, "rb") as fh:
            body = fh.read()
        extra = {"content-type": "application/octet-stream", "content-length": str(len(body))}
        if c.get("backup_s3_sse"):
            extra["x-amz-server-side-encryption"] = "AES256"
        url = self._url(name)
        headers = sigv4_headers("PUT", url, c.get("backup_s3_region") or "us-east-1", c.get("backup_s3_access_key"),
                                c.get("backup_s3_secret_key"), body, extra)
        status, _, resp = self.app.fetch(url, headers, method="PUT", data=body, timeout=120)
        if status not in (200, 201):
            snippet = (resp or b"")[:200].decode("utf-8", "replace")
            raise OffsiteError("The backup store answered HTTP %d %s" % (status, snippet))
        return url

    def upload_async(self, path):
        if not self.configured():
            return
        name = os.path.basename(path)

        def run():
            try:
                self.upload(path)
                state, msg = "ok", "Copied off-site"
            except Exception as exc:   # network, signing or HTTP errors: record and tell someone, never crash
                state, msg = "failed", str(exc)[:300]
                log.warning("off-site backup of %s failed: %s", name, msg)
                notify = getattr(self.app, "notifier", None)
                if notify:
                    notify.send("backup_failed", "Off-site backup failed", "%s: %s" % (name, msg))
            with self._lock:
                self.last = {"state": state, "name": name, "at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "message": msg}
        t = threading.Thread(target=run, name="offsite", daemon=True)
        t.start()
        return t

    def test(self):
        """Upload a tiny object to prove the settings work."""
        if not self.configured():
            raise OffsiteError("Fill in the endpoint, bucket and both keys first")
        tmp = os.path.join(self.app.data_dir, "offsite-test.txt")
        with open(tmp, "wb") as fh:
            fh.write(b"Shelf2Server off-site backup test\n")
        try:
            return self.upload(tmp)
        finally:
            os.unlink(tmp)
