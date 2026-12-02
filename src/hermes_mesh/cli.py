"""Compatibility forwarder: the implementation lives in annealmesh.cli."""
from annealmesh.cli import *  # noqa: F401,F403
import annealmesh.cli as _impl
globals().update({name: getattr(_impl, name) for name in dir(_impl) if not name.startswith('_')})
