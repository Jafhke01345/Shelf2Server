"""Command line: python -m shelf2server [serve|set-password|create-user|list-users|reset-mfa]"""
import argparse
import getpass
import json
import logging
import os
import secrets
import signal
import sys
import threading
import webbrowser
from logging.handlers import RotatingFileHandler

from . import __version__
from .app import App
from .auth import ROLES, AuthError
from .web import make_server


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for log shippers (Loki, Elasticsearch, CloudWatch, Datadog)."""

    def format(self, record):
        out = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"), "level": record.levelname.lower(),
               "logger": record.name, "msg": record.getMessage()}
        http = getattr(record, "http", None)
        if http:
            out.update(http)
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False)


def setup_logging(data_dir, verbose, fmt_name=None):
    fmt_name = (fmt_name or os.environ.get("UPC_LOG_FORMAT") or "text").lower()
    fmt = JsonFormatter() if fmt_name == "json" else logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    fh = RotatingFileHandler(os.path.join(data_dir, "logs", "app.log"), maxBytes=1_000_000, backupCount=5)
    fh.setFormatter(fmt)
    root.addHandler(fh)


def _ask_password(prompt):
    pw = getpass.getpass(prompt)
    if pw and len(pw) < 8:
        print("Use at least 8 characters.", file=sys.stderr)
        return None
    return pw


def main(argv=None):
    p = argparse.ArgumentParser(prog="shelf2server", description="Turn DVD barcodes into Jellyfin-ready metadata.")
    p.add_argument("command", nargs="?", default="serve", choices=["serve", "set-password", "create-user", "list-users", "reset-mfa"])
    p.add_argument("--host", default=os.environ.get("UPC_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("UPC_PORT", "8000")))
    p.add_argument("--data-dir", default=os.environ.get("UPC_DATA_DIR", "data"))
    p.add_argument("--user", default="admin", help="account for set-password, create-user and reset-mfa (default: admin)")
    p.add_argument("--role", default="admin", choices=list(ROLES), help="role for create-user")
    p.add_argument("--open", action="store_true", help="open the app in your browser")
    p.add_argument("--no-auth", action="store_true", help="allow a network-visible server without a password")
    p.add_argument("--log-format", choices=["text", "json"], default=None, help="log format (default: UPC_LOG_FORMAT or text)")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=__version__)
    args = p.parse_args(argv)

    app = App(args.data_dir, start_workers=args.command == "serve")
    setup_logging(app.data_dir, args.verbose, args.log_format)
    auth = app.auth

    if args.command == "list-users":
        for u in auth.list_users():
            print("%-24s %-9s %-6s %s%s" % (u["username"], u["role"], u["source"], "disabled " if u["disabled"] else "", "mfa" if u["mfa"] else ""))
        return 0
    if args.command == "reset-mfa":
        u = auth.get_user_by_name(args.user)
        if not u:
            print("No account named %s." % args.user, file=sys.stderr)
            return 2
        auth._update_user(u["id"], totp_secret="")
        auth.revoke_sessions(u["id"])
        auth.audit({"username": "cli"}, "", "cli.reset_mfa", args.user)
        print("Two-step sign-in removed for %s." % args.user)
        return 0
    if args.command in ("set-password", "create-user"):
        pw = _ask_password("Password for %s%s: " % (args.user, " (blank removes the account)" if args.command == "set-password" else ""))
        if pw is None:
            return 2
        u = auth.get_user_by_name(args.user)
        try:
            if args.command == "create-user":
                if u:
                    print("That account already exists; use set-password.", file=sys.stderr)
                    return 2
                auth.create_user(args.user, pw, args.role)
                print("Account %s created with role %s." % (args.user, args.role))
            elif not pw:
                if u:
                    if u["role"] == "admin" and auth.count_users() > 1 and auth._active_admins(exclude=u["id"]) == 0:
                        print("Keep at least one active admin.", file=sys.stderr)
                        return 2
                    auth.db._run("DELETE FROM users WHERE id=?", (u["id"],))
                print("Account %s removed." % args.user)
            elif u:
                auth.update_user(u["id"], None, password=pw, disabled=False)
                print("Password set for %s." % args.user)
            else:
                auth.create_user(args.user, pw, "admin")
                print("Account %s created (admin)." % args.user)
        except AuthError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        auth.audit({"username": "cli"}, "", "cli." + args.command.replace("-", "_"), args.user)
        return 0

    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if not loopback and not auth.enabled and not args.no_auth:
        print("Refusing to listen on %s without a password. Run `python -m shelf2server set-password`, set "
              "UPC_PASSWORD, or pass --no-auth if your network is trusted." % args.host, file=sys.stderr)
        return 2
    if not loopback and not auth.enabled:
        # --no-auth on the network: whoever sets the first password must prove they can see this console.
        app.setup_token = os.environ.get("UPC_SETUP_TOKEN") or secrets.token_hex(4)
        print("\nNo password is set. To set one from another device, use this setup code: %s\n" % app.setup_token)
        logging.getLogger("shelf2server").warning("No accounts yet; setup code for the first password: %s", app.setup_token)

    server = make_server(app, args.host, args.port)
    url = "http://%s:%d/" % ("localhost" if loopback else "[%s]" % args.host if ":" in args.host else args.host, args.port)
    logging.getLogger("shelf2server").info("Shelf2Server %s ready at %s (data in %s)", __version__, url, app.data_dir)
    print("\nShelf2Server is running. Open %s\nPress Ctrl+C to stop.\n" % url)
    if args.open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    def on_term(signum, frame):
        raise KeyboardInterrupt      # `docker stop` gets the same clean shutdown as Ctrl+C

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, on_term)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stopping.set()
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
