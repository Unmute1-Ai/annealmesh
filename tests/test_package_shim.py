"""Package rename checks: annealmesh is canonical, hermes_mesh is a shim."""

import importlib


def test_annealmesh_exposes_public_surface() -> None:
    import annealmesh

    assert annealmesh.AnnealedMesh is not None
    assert annealmesh.MeshResult is not None
    assert annealmesh.MeshConfig is not None


def test_config_only_import_does_not_pull_openai() -> None:
    # deferred openai import: a fresh interpreter that only touches MeshConfig
    # must not load the OpenAI client stack (subprocess for module isolation).
    import subprocess
    import sys

    code = (
        "import annealmesh; annealmesh.MeshConfig; "
        "import sys; assert 'openai' not in sys.modules, 'openai imported eagerly'"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_hermes_mesh_shim_reexports() -> None:
    hermes_mesh = importlib.import_module("hermes_mesh")
    annealmesh_mesh = importlib.import_module("annealmesh.mesh")

    assert hermes_mesh.AnnealedMesh is annealmesh_mesh.AnnealedMesh
    assert hermes_mesh.MeshResult is annealmesh_mesh.MeshResult
    assert hermes_mesh.MeshConfig is importlib.import_module(
        "annealmesh.config"
    ).MeshConfig


def test_shim_submodule_import() -> None:
    # existing code importing submodules under the old name keeps working
    from hermes_mesh.config import MeshConfig

    assert MeshConfig is importlib.import_module("annealmesh.config").MeshConfig
