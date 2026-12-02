"""AnnealMesh: multi-model candidate ranking with web and speech interfaces.

The mesh entry points are exported lazily so config-only imports
(``annealmesh.MeshConfig``) do not pull in the OpenAI client stack.
"""

from .config import MeshConfig

__all__ = ["AnnealedMesh", "MeshConfig", "MeshResult"]


def __getattr__(name: str):
    if name in ("AnnealedMesh", "MeshResult"):
        from . import mesh

        return getattr(mesh, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
