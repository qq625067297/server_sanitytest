# -*- coding: utf-8 -*-
"""Make fully qualified stress imports available to standalone unit tests."""
import sys
from pathlib import Path


def ensure_project_root():
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
