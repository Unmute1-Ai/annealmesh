"""Compatibility forwarder: the implementation lives in annealmesh.mesh."""
from annealmesh.mesh import *  # noqa: F401,F403
import annealmesh.mesh as _impl
globals().update({name: getattr(_impl, name) for name in dir(_impl) if not name.startswith('_')})
