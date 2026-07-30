#!/usr/bin/env python3
"""Thin shim: run the flow engine CLI (engine-kit/flow/cli.py) from the
scheduling entry surface — flow-orchestration PLAN §4.1. All logic lives in
flow.cli; this file only anchors the entry path."""
import os
import sys

_ENGINE_KIT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ENGINE_KIT_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_KIT_DIR)

from flow.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
