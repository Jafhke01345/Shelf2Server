"""Command line: python -m shelf2server [serve|set-password]"""
import argparse
import getpass
import logging
import os
import sys
import threading
import webbrowser
from logging.handlers import RotatingFileHandler

from . import __version__
from .app import App
from .auth import hash_password
from .web import make_server


def setup_logging(data_dir, verbose):
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    fh = RotatingFileHandler(os.path.join(data_dir, "logs", "app.log"), maxBytes=1_000_000, backupCount=5)
    fh.setFormatter(fmt)
    root.addHandler(fh)


def main(argv=None):
    p = argparse.ArgumentParser(prog="shelf2server", description="Turn DVD barcodes into Jellyfin-ready metadata.")
    p.add_argument("command", nargs="?", default="serve", choices=["serve", "set-password"])
    p.add_argument("--host", default=os.environ.get("UPC_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("UPC_PORT", "8000")))
    p.add_argument("--data-dir", default=os.environ.get("UPC_DATA_DIR", "data"))
    p.add_argument("--open", action="store_true", help="open the app in your browser")
    p.add_argument("--no-auth", action="store_true", help="allow a network-visible server without a password")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=__version__)
    args = p.parse_args(argv)

    app = App(args.data_dir, start_workers=args.command == "serve")
    setup_logging(app.data_dir, args.verbose)

    if args.command == "set-password":
        pw = getpass.getpass("New password (blank removes it): ")
        if pw and len(pw) < 8:
            print("Use at least 8 characters.", file=sys.stderr)
            return 2
        app.config.update({"password_hash": ""})
        app.config._data["password_hash"] = hash_password(pw) if pw else ""
        app.config.update({})
        print("Password %s." % ("set" if pw else "removed"))
        return 0

    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if not loopback and not app.auth.enabled and not args.no_auth:
        print("Refusing to listen on %s without a password. Run `python -m shelf2server set-password`, set "
              "UPC_PASSWORD, or pass --no-auth if your network is trusted." % args.host, file=sys.stderr)
        return 2

    server = make_server(app, args.host, args.port)
    url = "http://%s:%d/" % ("localhost" if loopback else args.host, args.port)
    logging.getLogger("shelf2server").info("Shelf2Server %s ready at %s (data in %s)", __version__, url, app.data_dir)
    print("\nShelf2Server is running. Open %s\nPress Ctrl+C to stop.\n" % url)
    if args.open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
