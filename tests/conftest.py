"""Make the repo-root ``hosted`` package importable from tests.

``hosted`` is a service directory, not part of the pip package; tests import
it from the checkout root. CI runs ``python -m pytest`` / ``python -m
unittest discover`` from the repo root (which puts the cwd on sys.path);
this keeps bare ``pytest`` working too.
"""
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
