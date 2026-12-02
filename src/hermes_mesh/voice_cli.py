"""Compatibility forwarder: the implementation lives in annealmesh.voice_cli."""
from annealmesh.voice_cli import *  # noqa: F401,F403
import annealmesh.voice_cli as _impl
globals().update({name: getattr(_impl, name) for name in dir(_impl) if not name.startswith('_')})
