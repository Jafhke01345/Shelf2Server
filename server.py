#!/usr/bin/env python3
"""Convenience launcher: `python3 server.py` is the same as `python3 -m shelf2server --open`."""
import sys

from shelf2server.__main__ import main

if __name__ == "__main__":
    sys.exit(main(["--open"] + sys.argv[1:]))
