"""Accounts and sign-in: users with roles, scrypt passwords, server-side sessions, API tokens, TOTP and an audit trail.

Everything lives in the library database (tables users, sessions, api_tokens, audit). Session cookies and API tokens
are random strings; only their SHA-256 is stored, so a copied database or backup cannot be used to sign in.

Roles, each including everything of the ones before it:
  viewer    look at the library, the queues and job progress
  scanner   scan discs, work the Review queue, add and edit discs, look up prices
  operator  rip, convert, subtitles, audio, folder cleanup, export to Jellyfin, backups, CSV import
  admin     settings, users, the audit log, restoring backups
With no accounts at all (a fresh install on this computer only) the app runs open and every request acts as admin.
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
import struct
import threading
import time
from urllib.parse import quote

from .db import now

ROLES = ("viewer", "scanner", "operator", "admin")
SESSION_TTL = 14 * 86400
REAUTH_WINDOW = 15 * 60          # settings that can run programs need a sign-in this recent (or the password again)
THROTTLE_WINDOW, THROTTLE_MAX = 300, 5
TOKEN_PREFIX = "s2s_"
USERNAME_RE = re.compile(r"^[^\s/\\:]{1,64}$")
LOCAL_USER = {"id": 0, "username": "local", "display_name": "This computer", "role": "admin", "source": "local",
              "totp_secret": "", "password_hash": "", "disabled": 0}


def role_at_least(role, needed):
    try:
        return ROLES.index(role) >= ROLES.index(needed)
    except ValueError:
        return False


# ---------------------------------------------------------------- passwords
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
    except (ValueError, TypeError, AttributeError):
        return False


_DUMMY_HASH = hash_password(secrets.token_hex(8))   # unknown usernames cost as much time as wrong passwords


# ---------------------------------------------------------------- TOTP (RFC 6238: SHA-1, 6 digits, 30 s)
def totp_secret():
    return base64.b32encode(os.urandom(20)).decode().rstrip("=")


def totp_code(secret, at=None, step=30, digits=6):
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    counter = int((time.time() if at is None else at) // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    n = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(n).zfill(digits)


def totp_verify(secret, code, at=None, window=1):
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if not secret or len(code) != 6:
        return False
    t = time.time() if at is None else at
    try:
        return any(hmac.compare_digest(totp_code(secret, t + k * 30), code) for k in range(-window, window + 1))
    except (ValueError, TypeError):
        return False


def totp_uri(secret, username, issuer="Shelf2Server"):
    return "otpauth://totp/%s:%s?secret=%s&issuer=%s" % (quote(issuer), quote(username), secret, quote(issuer))


def _sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


class AuthError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Auth:
    def __init__(self, db, env_password=None, legacy_hash=""):
        self.db = db
        self._lock = threading.Lock()
        self._reserve_lock = threading.Lock()
        self._fails = {}
        self._seen = {}
        self.env_managed = bool(env_password)
        self._bootstrap(env_password, legacy_hash)

    # -- setup ---------------------------------------------------------------
    def _bootstrap(self, env_password, legacy_hash):
        """UPC_PASSWORD (or the single password of an older version) becomes the account 'admin'."""
        admin = self.get_user_by_name("admin")
        if env_password:
            if not admin:
                self.create_user("admin", env_password, "admin", allow_short=True)
            else:
                changes = {"role": "admin", "disabled": 0}
                if not verify_password(env_password, admin["password_hash"]):
                    changes["password_hash"] = hash_password(env_password)
                self._update_user(admin["id"], **changes)
        elif legacy_hash and not self.count_users():
            self.db._run("INSERT INTO users(username,password_hash,role,created_at,updated_at) VALUES('admin',?,'admin',?,?)",
                         (legacy_hash, now(), now()))

    @property
    def enabled(self):
        return bool(self.db._one("SELECT 1 AS x FROM users WHERE disabled=0 LIMIT 1"))

    def count_users(self):
        return self.db._one("SELECT COUNT(*) AS n FROM users")["n"]

    # -- users ---------------------------------------------------------------
    @staticmethod
    def public_user(u):
        if not u:
            return None
        return {"id": u["id"], "username": u["username"], "display_name": u.get("display_name") or "", "role": u["role"],
                "disabled": bool(u.get("disabled")), "source": u.get("source") or "local", "mfa": bool(u.get("totp_secret")),
                "has_password": bool(u.get("password_hash")), "created_at": u.get("created_at"), "last_login_at": u.get("last_login_at")}

    def get_user(self, uid):
        return self.db._one("SELECT * FROM users WHERE id=?", (uid,))

    def get_user_by_name(self, name):
        return self.db._one("SELECT * FROM users WHERE username=?", ((name or "").strip(),))

    def get_user_by_subject(self, source, subject):
        return self.db._one("SELECT * FROM users WHERE source=? AND subject=?", (source, subject))

    def list_users(self):
        return [self.public_user(u) for u in self.db._all("SELECT * FROM users ORDER BY username COLLATE NOCASE")]

    @staticmethod
    def check_username(name):
        name = (name or "").strip()
        if not USERNAME_RE.match(name):
            raise AuthError("Use a username of 1 to 64 characters without spaces, slashes or colons")
        return name

    @staticmethod
    def check_password(pw):
        if len(pw or "") < 8:
            raise AuthError("Use at least 8 characters")
        if len(pw) > 1024:
            raise AuthError("That password is too long")
        return pw

    def create_user(self, username, password, role="viewer", display_name="", source="local", subject="", allow_short=False):
        username = self.check_username(username)
        if role not in ROLES:
            raise AuthError("Unknown role")
        if password and not allow_short:
            self.check_password(password)
        pw_hash = hash_password(password) if password else ""
        if source == "local" and not pw_hash:
            raise AuthError("Set a password for the new account")
        if self.get_user_by_name(username):
            raise AuthError("That username is taken", 409)
        cur = self.db._run("INSERT INTO users(username,display_name,password_hash,role,source,subject,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                           (username, (display_name or "")[:120], pw_hash, role, source, subject, now(), now()))
        return self.get_user(cur.lastrowid)

    def _update_user(self, uid, **fields):
        allowed = {"display_name", "password_hash", "role", "totp_secret", "disabled", "last_login_at"}
        sets = [(k, v) for k, v in fields.items() if k in allowed]
        if sets:
            self.db._run("UPDATE users SET %s,updated_at=? WHERE id=?" % ",".join("%s=?" % k for k, _ in sets),
                         [v for _, v in sets] + [now(), uid])
        return self.get_user(uid)

    def update_user(self, uid, actor_id, role=None, disabled=None, display_name=None, password=None, reset_mfa=False):
        u = self.get_user(uid)
        if not u:
            raise AuthError("No such user", 404)
        changes = {}
        if role is not None and role != u["role"]:
            if role not in ROLES:
                raise AuthError("Unknown role")
            changes["role"] = role
        if disabled is not None and bool(disabled) != bool(u["disabled"]):
            changes["disabled"] = 1 if disabled else 0
        if display_name is not None:
            changes["display_name"] = str(display_name)[:120]
        if password:
            changes["password_hash"] = hash_password(self.check_password(password))
        if reset_mfa:
            changes["totp_secret"] = ""
        if self.env_managed and u["username"].lower() == "admin" and ({"password_hash", "role", "disabled"} & set(changes)):
            raise AuthError("The admin account is managed by the UPC_PASSWORD environment variable.", 409)
        if uid == actor_id and ({"role", "disabled"} & set(changes)):
            raise AuthError("You cannot change your own role or disable yourself", 409)
        losing_admin = u["role"] == "admin" and not u["disabled"] and (changes.get("role", "admin") != "admin" or changes.get("disabled"))
        if losing_admin and self._active_admins(exclude=uid) == 0:
            raise AuthError("Keep at least one active admin", 409)
        u = self._update_user(uid, **changes)
        if {"password_hash", "disabled", "role", "totp_secret"} & set(changes):
            self.revoke_sessions(uid)
        return u

    def delete_user(self, uid, actor_id):
        u = self.get_user(uid)
        if not u:
            raise AuthError("No such user", 404)
        if uid == actor_id:
            raise AuthError("You cannot delete your own account", 409)
        if self.env_managed and u["username"].lower() == "admin":
            raise AuthError("The admin account is managed by the UPC_PASSWORD environment variable.", 409)
        if u["role"] == "admin" and not u["disabled"] and self._active_admins(exclude=uid) == 0:
            raise AuthError("Keep at least one active admin", 409)
        self.db._run("DELETE FROM users WHERE id=?", (uid,))
        return u

    def _active_admins(self, exclude=None):
        return self.db._one("SELECT COUNT(*) AS n FROM users WHERE role='admin' AND disabled=0 AND id!=?", (exclude or -1,))["n"]

    def set_own_password(self, uid, current, new, keep_token=None):
        u = self.get_user(uid)
        if u["source"] != "local":
            raise AuthError("Your sign-in is managed by your SSO provider", 409)
        if self.env_managed and u["username"].lower() == "admin":
            raise AuthError("The password is set by the UPC_PASSWORD environment variable.", 409)
        if u["password_hash"] and not verify_password(current or "", u["password_hash"]):
            raise AuthError("Current password is wrong", 403)
        self._update_user(uid, password_hash=hash_password(self.check_password(new)))
        self.revoke_sessions(uid, keep_token=keep_token)

    def check_user_password(self, uid, password):
        u = self.get_user(uid)
        return bool(u and u["password_hash"] and verify_password(password or "", u["password_hash"]))

    def check_user_password_limited(self, uid, password, ip):
        """True or False like check_user_password, or None when there have been too many wrong tries."""
        u = self.get_user(uid)
        if not u:
            return False
        attempt = self._reserve(ip, "reauth:" + u["username"])
        if attempt is None:
            return None
        ok = self.check_user_password(uid, password)
        if ok:
            self._release(ip, "reauth:" + u["username"], attempt)
        return ok

    # -- MFA -------------------------------------------------------------------
    def mfa_enable(self, uid, secret, code):
        if not totp_verify(secret, code):
            raise AuthError("That code does not match. Check the time on your phone and try again.")
        self._update_user(uid, totp_secret=secret)

    def mfa_disable(self, uid, password):
        u = self.get_user(uid)
        if u["password_hash"] and not verify_password(password or "", u["password_hash"]):
            raise AuthError("Password is wrong", 403)
        self._update_user(uid, totp_secret="")

    # -- throttling --------------------------------------------------------------
    @staticmethod
    def _key(ip, username):
        return "%s|%s" % (ip, (username or "").lower())

    def throttled(self, ip, username=""):
        cutoff = time.time() - THROTTLE_WINDOW
        with self._lock:
            if len(self._fails) > 5000:
                self._fails = {k: [t for t in v if t > cutoff] for k, v in self._fails.items() if any(t > cutoff for t in v)}
            key = self._key(ip, username)
            recent = [t for t in self._fails.get(key, []) if t > cutoff]
            if recent:
                self._fails[key] = recent
            else:
                self._fails.pop(key, None)
            ip_total = sum(1 for k, v in self._fails.items() if k.startswith(ip + "|") for t in v if t > cutoff)
            return len(recent) >= THROTTLE_MAX or ip_total >= THROTTLE_MAX * 6

    def _reserve(self, ip, username):
        """Count an attempt before the slow password check, so parallel guesses cannot all slip past the limit."""
        with self._reserve_lock:
            if self.throttled(ip, username):
                return None
            stamp = time.time()
            with self._lock:
                self._fails.setdefault(self._key(ip, username), []).append(stamp)
            return stamp

    def _release(self, ip, username, stamp):
        with self._lock:
            tries = self._fails.get(self._key(ip, username), [])
            if stamp in tries:
                tries.remove(stamp)

    def failed(self, ip, username=""):
        with self._lock:
            self._fails.setdefault(self._key(ip, username), []).append(time.time())

    # -- sign in -------------------------------------------------------------------
    def login(self, ip, password, username="", code="", user_agent=""):
        """Returns (status, token, user). status: ok | throttled | wrong | mfa."""
        username = (username or "admin").strip()
        attempt = self._reserve(ip, username)
        if attempt is None:
            return "throttled", None, None
        u = self.get_user_by_name(username)
        ok = verify_password(password or "", u["password_hash"] if u and u["password_hash"] else _DUMMY_HASH)
        if not ok or not u or u["disabled"]:
            return "wrong", None, None            # the reserved attempt stays counted
        if u["totp_secret"]:
            if not code:
                self._release(ip, username, attempt)
                return "mfa", None, u
            if not totp_verify(u["totp_secret"], code):
                return "wrong", None, None
        self._release(ip, username, attempt)
        return "ok", self.start_session(u["id"], ip, user_agent), u

    def start_session(self, uid, ip="", user_agent=""):
        token = secrets.token_urlsafe(32)
        t = time.time()
        self.db._run("INSERT INTO sessions(id,user_id,created_at,expires_at,last_seen_at,auth_at,ip,user_agent) VALUES(?,?,?,?,?,?,?,?)",
                     (_sha(token), uid, t, t + SESSION_TTL, t, t, ip or "", (user_agent or "")[:200]))
        self.db._run("UPDATE users SET last_login_at=? WHERE id=?", (now(), uid))
        self.db._run("DELETE FROM sessions WHERE expires_at < ?", (t,))
        return token

    def resolve_session(self, token, idle_hours=0):
        """(user, session) for a valid cookie, else (None, None)."""
        if not token or len(token) > 200:
            return None, None
        sid, t = _sha(token), time.time()
        s = self.db._one("SELECT * FROM sessions WHERE id=?", (sid,))
        if not s or s["expires_at"] < t or (idle_hours and t - s["last_seen_at"] > float(idle_hours) * 3600):
            return None, None
        u = self.get_user(s["user_id"])
        if not u or u["disabled"]:
            return None, None
        if t - self._seen.get(sid, 0) > 60:
            self._seen[sid] = t
            if len(self._seen) > 10000:
                self._seen.clear()
            self.db._run("UPDATE sessions SET last_seen_at=? WHERE id=?", (t, sid))
        return u, s

    def mark_reauth(self, token):
        if token:
            self.db._run("UPDATE sessions SET auth_at=? WHERE id=?", (time.time(), _sha(token)))

    def end_session(self, token):
        if token:
            self.db._run("DELETE FROM sessions WHERE id=?", (_sha(token),))

    def revoke_sessions(self, uid, keep_token=None):
        if keep_token:
            return self.db._run("DELETE FROM sessions WHERE user_id=? AND id!=?", (uid, _sha(keep_token))).rowcount
        return self.db._run("DELETE FROM sessions WHERE user_id=?", (uid,)).rowcount

    def list_sessions(self, uid, current_token=None):
        cur = _sha(current_token) if current_token else ""
        rows = self.db._all("SELECT * FROM sessions WHERE user_id=? AND expires_at>? ORDER BY last_seen_at DESC", (uid, time.time()))
        return [{"id": r["id"][:16], "created_at": r["created_at"], "last_seen_at": r["last_seen_at"], "ip": r["ip"],
                 "user_agent": r["user_agent"], "current": r["id"] == cur} for r in rows]

    def revoke_session_prefix(self, uid, prefix):
        if not prefix or len(prefix) < 16:
            return 0
        return self.db._run("DELETE FROM sessions WHERE user_id=? AND substr(id,1,16)=?", (uid, prefix[:16])).rowcount

    # -- API tokens --------------------------------------------------------------------
    def create_token(self, uid, name, role=None, days=None):
        u = self.get_user(uid)
        if not u:
            raise AuthError("Sign in with an account to create API tokens", 409)
        role = role or u["role"]
        if role not in ROLES or not role_at_least(u["role"], role):
            raise AuthError("A token cannot have more rights than its owner")
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        try:
            exp = time.time() + float(days) * 86400 if days else None
        except (TypeError, ValueError):
            raise AuthError("Invalid expiry")
        cur = self.db._run("INSERT INTO api_tokens(user_id,name,token_hash,prefix,role,created_at,expires_at) VALUES(?,?,?,?,?,?,?)",
                           (uid, (name or "token").strip()[:80], _sha(token), token[:10], role, now(), exp))
        return token, cur.lastrowid

    def resolve_token(self, token):
        if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
            return None, None
        r = self.db._one("SELECT * FROM api_tokens WHERE token_hash=?", (_sha(token),))
        if not r or (r["expires_at"] and r["expires_at"] < time.time()):
            return None, None
        u = self.get_user(r["user_id"])
        if not u or u["disabled"]:
            return None, None
        if not r["last_used_at"] or r["last_used_at"][:15] != now()[:15]:
            self.db._run("UPDATE api_tokens SET last_used_at=? WHERE id=?", (now(), r["id"]))
        # A token acts with the lower of its own role and its owner's current role.
        eff = r["role"] if role_at_least(u["role"], r["role"]) else u["role"]
        return dict(u, role=eff), r

    def list_tokens(self, uid=None):
        sql = "SELECT t.*, u.username FROM api_tokens t JOIN users u ON u.id=t.user_id"
        rows = self.db._all(sql + (" WHERE t.user_id=?" if uid else "") + " ORDER BY t.id DESC", (uid,) if uid else ())
        return [{"id": r["id"], "name": r["name"], "prefix": r["prefix"], "role": r["role"], "username": r["username"],
                 "created_at": r["created_at"], "last_used_at": r["last_used_at"], "expires_at": r["expires_at"]} for r in rows]

    def revoke_token(self, token_id, uid=None):
        if uid is None:
            return self.db._run("DELETE FROM api_tokens WHERE id=?", (token_id,)).rowcount
        return self.db._run("DELETE FROM api_tokens WHERE id=? AND user_id=?", (token_id, uid)).rowcount

    # -- audit trail -------------------------------------------------------------------
    def audit(self, user, ip, action, target="", status=200, detail=""):
        self.db._run("INSERT INTO audit(ts,user_id,username,ip,action,target,status,detail) VALUES(?,?,?,?,?,?,?,?)",
                     (now(), (user or {}).get("id") or None, (user or {}).get("username", ""), ip or "", action[:80], str(target)[:200],
                      int(status), str(detail)[:1000]))

    def audit_list(self, limit=100, offset=0, q="", username=""):
        where, params = [], []
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(action LIKE ? ESCAPE '\\' OR target LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\' OR username LIKE ? ESCAPE '\\')")
            params += [like] * 4
        if username:
            where.append("username=?")
            params.append(username)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        total = self.db._one("SELECT COUNT(*) AS n FROM audit" + clause, params)["n"]
        rows = self.db._all("SELECT * FROM audit%s ORDER BY id DESC LIMIT ? OFFSET ?" % clause,
                            params + [max(1, min(int(limit), 1000)), max(0, int(offset))])
        return rows, total
