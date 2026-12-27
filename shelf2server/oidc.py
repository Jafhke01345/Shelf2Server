"""Single sign-on with OpenID Connect (authorization code flow with PKCE), standard library only.

Works with Authentik, Keycloak, Authelia, Microsoft Entra ID, Google, Okta, Pocket ID and other OIDC providers.
The ID token comes straight from the provider's token endpoint over HTTPS with our client secret, so, as OpenID
Connect Core 3.1.3.7 allows, TLS authenticates it; we still check issuer, audience, expiry and nonce.
"""
import base64
import hashlib
import json
import re
import secrets
import threading
import time
import urllib.parse

from .auth import ROLES
from .sources import SourceError

PENDING_TTL = 600


def _b64url_json(part):
    pad = "=" * (-len(part) % 4)
    return json.loads(base64.urlsafe_b64decode(part + pad).decode("utf-8"))


def parse_role_map(text):
    """'admins=admin, ops=operator' -> [('admins', 'admin'), ('ops', 'operator')] (first match wins, highest role first)."""
    out = []
    for item in re.split(r"[,;\n]", text or ""):
        if "=" in item:
            group, role = (x.strip() for x in item.split("=", 1))
            if group and role in ROLES:
                out.append((group, role))
    return sorted(out, key=lambda gr: -ROLES.index(gr[1]))


class OidcError(Exception):
    pass


class Oidc:
    def __init__(self, app):
        self.app = app
        self._lock = threading.Lock()
        self._pending = {}
        self._discovery = (None, None, 0)

    @property
    def enabled(self):
        c = self.app.config
        return bool(c.get("oidc_issuer") and c.get("oidc_client_id"))

    def public(self):
        return {"enabled": self.enabled, "label": self.app.config.get("oidc_label") or "Sign in with SSO"}

    def discovery(self):
        issuer = (self.app.config.get("oidc_issuer") or "").rstrip("/")
        cached_issuer, doc, at = self._discovery
        if doc and cached_issuer == issuer and time.time() - at < 3600:
            return doc
        try:
            status, _, body = self.app.fetch(issuer + "/.well-known/openid-configuration", {"Accept": "application/json"})
        except SourceError as exc:
            raise OidcError(str(exc))
        if status != 200:
            raise OidcError("The SSO provider did not answer (HTTP %d) at %s" % (status, issuer))
        try:
            doc = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise OidcError("The SSO provider's discovery document is not JSON")
        for key in ("authorization_endpoint", "token_endpoint", "issuer"):
            if not doc.get(key):
                raise OidcError("The SSO provider's discovery document has no %s" % key)
        if not doc["token_endpoint"].startswith("https://") and not re.match(r"^http://(localhost|127\.0\.0\.1)(:|/)", doc["token_endpoint"]):
            raise OidcError("The SSO token endpoint must use HTTPS")
        self._discovery = (issuer, doc, time.time())
        return doc

    def redirect_uri(self, base_url):
        return self.app.config.get("oidc_redirect_url") or (base_url.rstrip("/") + "/api/oidc/callback")

    def begin(self, base_url):
        """Returns (authorization URL, state)."""
        doc = self.discovery()
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        redirect = self.redirect_uri(base_url)
        with self._lock:
            cutoff = time.time() - PENDING_TTL
            self._pending = {k: v for k, v in self._pending.items() if v["at"] > cutoff}
            while len(self._pending) >= 1000:      # drop the oldest rather than locking everyone out
                del self._pending[next(iter(self._pending))]
            self._pending[state] = {"nonce": nonce, "verifier": verifier, "redirect": redirect, "at": time.time()}
        q = {"response_type": "code", "client_id": self.app.config.get("oidc_client_id"), "redirect_uri": redirect,
             "scope": self.app.config.get("oidc_scopes") or "openid profile email", "state": state, "nonce": nonce,
             "code_challenge": challenge, "code_challenge_method": "S256"}
        sep = "&" if "?" in doc["authorization_endpoint"] else "?"
        return doc["authorization_endpoint"] + sep + urllib.parse.urlencode(q), state

    def finish(self, state, code, cookie_state):
        """Exchange the code; returns the claims of a verified ID token."""
        if not state or not code or not cookie_state or not secrets.compare_digest(state, cookie_state):
            raise OidcError("The sign-in could not be matched to this browser. Start again.")
        with self._lock:
            pend = self._pending.pop(state, None)
        if not pend or time.time() - pend["at"] > PENDING_TTL:
            raise OidcError("The sign-in took too long. Start again.")
        doc = self.discovery()
        c = self.app.config
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": pend["redirect"],
                "client_id": c.get("oidc_client_id"), "code_verifier": pend["verifier"]}
        if c.get("oidc_client_secret"):
            form["client_secret"] = c.get("oidc_client_secret")
        try:
            status, _, body = self.app.fetch(doc["token_endpoint"], {"Content-Type": "application/x-www-form-urlencoded",
                                                                     "Accept": "application/json"},
                                             method="POST", data=urllib.parse.urlencode(form).encode())
        except SourceError as exc:
            raise OidcError(str(exc))
        if status != 200:
            raise OidcError("The SSO provider refused the sign-in (HTTP %d)" % status)
        try:
            tok = json.loads(body.decode("utf-8"))
            claims = _b64url_json(tok["id_token"].split(".")[1])
        except (ValueError, KeyError, IndexError, AttributeError, UnicodeDecodeError):
            raise OidcError("The SSO provider sent no usable ID token")
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        if claims.get("iss") != doc["issuer"]:
            raise OidcError("The ID token comes from a different issuer")
        if c.get("oidc_client_id") not in auds:
            raise OidcError("The ID token is for a different application")
        if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < time.time() - 60:
            raise OidcError("The ID token has expired")
        if not secrets.compare_digest(str(claims.get("nonce", "")), pend["nonce"]):
            raise OidcError("The ID token does not belong to this sign-in")
        if not claims.get("sub"):
            raise OidcError("The ID token has no subject")
        return claims

    def role_for(self, claims):
        groups = claims.get(self.app.config.get("oidc_groups_claim") or "groups") or []
        if isinstance(groups, str):
            groups = [groups]
        groups = {str(g) for g in groups}
        for group, role in parse_role_map(self.app.config.get("oidc_role_map")):
            if group in groups:
                return role
        default = self.app.config.get("oidc_default_role")
        return default if default in ROLES else None

    def user_for(self, claims):
        """Find or create the account for these claims; its role follows the groups at every sign-in."""
        auth = self.app.auth
        role = self.role_for(claims)
        if not role:
            raise OidcError("Your account is not allowed to use Shelf2Server. Ask an admin to add you to a group.")
        subject = "%s|%s" % (claims["iss"], claims["sub"])
        u = auth.get_user_by_subject("oidc", subject)
        name = claims.get("preferred_username") or claims.get("email") or claims["sub"]
        display = claims.get("name") or name
        if not u:
            base = re.sub(r"[\s/\\:]+", "-", str(name))[:56] or "user"
            username, n = base, 1
            while auth.get_user_by_name(username):
                n += 1
                username = "%s-%d" % (base, n)
            u = auth.create_user(username, "", role, display_name=display, source="oidc", subject=subject)
        else:
            if u["disabled"]:
                raise OidcError("This account is disabled in Shelf2Server.")
            if u["role"] != role or u["display_name"] != display:
                u = auth._update_user(u["id"], role=role, display_name=display)
        return u
