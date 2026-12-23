#!/usr/bin/env python3
"""Launcher entry point for Dropframe."""

import sys

from dropframe.app import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
