"""Compatibility shim: this package moved to ``annealmesh``.

Re-exports the public surface under the previous import name. The mesh
classes import eagerly here to match the old ``hermes_mesh`` behavior.
"""

from annealmesh.config import MeshConfig
from annealmesh.mesh import AnnealedMesh, MeshResult

__all__ = ["AnnealedMesh", "MeshConfig", "MeshResult"]
