"""Optional password protection: scrypt hashes and signed, expiring session cookies."""
import hashlib
import hmac
import os
import threading
import time

SESSION_TTL = 14 * 86400


def hash_password(password):
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$%s$%s" % (salt.hex(), digest.hex())


def verify_password(password, stored):
    try:
        scheme, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        calc = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(calc.hex(), digest)
    except (ValueError, TypeError):
        return False


class Auth:
    def __init__(self, data_dir, password_hash_getter):
        self._get_hash = password_hash_getter
        self._lock = threading.Lock()
        self._fails = {}
        path = os.path.join(data_dir, "secret.key")
        if not os.path.exists(path):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(os.urandom(32))
        with open(path, "rb") as fh:
            self._secret = fh.read()

    @property
    def enabled(self):
        return bool(self._get_hash())

    def _sig(self, expires):
        # Binding to the password hash means changing the password signs everyone out.
        msg = ("%d|%s" % (expires, self._get_hash())).encode()
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()

    def make_token(self):
        exp = int(time.time()) + SESSION_TTL
        return "%d.%s" % (exp, self._sig(exp))

    def valid(self, token):
        if not self.enabled:
            return True
        try:
            exp, sig = (token or "").split(".", 1)
            return int(exp) > time.time() and hmac.compare_digest(sig, self._sig(int(exp)))
        except (ValueError, TypeError):
            return False

    def throttled(self, ip):
        with self._lock:
            recent = [t for t in self._fails.get(ip, []) if t > time.time() - 300]
            self._fails[ip] = recent
            return len(recent) >= 5

    def failed(self, ip):
        with self._lock:
            self._fails.setdefault(ip, []).append(time.time())

    def login(self, ip, password):
        if self.throttled(ip):
            return None
        if verify_password(password or "", self._get_hash()):
            return self.make_token()
        self.failed(ip)
        return ""
