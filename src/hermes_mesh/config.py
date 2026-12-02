"""Compatibility forwarder: the implementation lives in annealmesh.config."""
from annealmesh.config import *  # noqa: F401,F403
import annealmesh.config as _impl
globals().update({name: getattr(_impl, name) for name in dir(_impl) if not name.startswith('_')})
