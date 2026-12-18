#!/usr/bin/env python
"""avm 入口。用法: python avm.py --help"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from avm.cli import main

if __name__ == "__main__":
    raise SystemExit(main())