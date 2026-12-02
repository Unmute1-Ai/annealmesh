"""Characterization tests pinning AnnealedMesh.run() behavior.

The annealing core (mesh.py in full, client.py's call shape, config.py's
validation) is a frozen surface per the OD-2 spec. These tests are the
"algorithm unchanged" tripwire: they must pass identically before and after
the package rename and every later change. They mock the ChatModel seam and
never touch the network.

The import seam below keeps this file byte-identical across the rename: it
prefers the post-rename package and falls back to the pre-rename one.
"""

import asyncio
import json
from dataclasses import dataclass

try:  # post-rename layout (annealmesh), then pre-rename layout (hermes_mesh)
    from annealmesh import mesh as mesh_module
    from annealmesh.config import MeshConfig, ModelConfig
except ModuleNotFoundError:  # pre-rename package name
    from hermes_mesh import mesh as mesh_module
    from hermes_mesh.config import MeshConfig, ModelConfig

DEFAULT_JUDGE_REPLY = json.dumps(
    [
        {"index": 1, "score": 50, "critique": "meh"},
        {"index": 2, "score": 90, "critique": "strong"},
        {"index": 3, "score": 70, "critique": "decent"},
        {"index": 4, "score": 30, "critique": "weak"},
    ]
)


@dataclass
class RecordedCall:
    model: str
    system: str
    user: str
    temperature: float


class FakeChatModel:
    """Stands in for ChatModel: records every call, replies by system prompt."""

    def __init__(
        self, name: str, calls: list[RecordedCall], judge_reply: str
    ) -> None:
        self.name = name
        self._calls = calls
        self._judge_reply = judge_reply
        self._counter = 0

    async def complete(
        self, system: str, user: str, *, temperature: float = 0.2
    ) -> str:
        self._counter += 1
        self._calls.append(RecordedCall(self.name, system, user, temperature))
        if system == mesh_module.JUDGE_PROMPT:
            return self._judge_reply
        if system == mesh_module.PLAN_PROMPT:
            return "the plan"
        if system == mesh_module.FINAL_PROMPT:
            return "the final answer"
        return f"candidate-{self.name}-{self._counter}"

    async def close(self) -> None:
        pass


def build_mesh(
    *, width: int = 4, rounds: int = 3, survivors: int = 2, specialists: bool = False
) -> tuple[object, list[RecordedCall]]:
    calls: list[RecordedCall] = []
    hermes = FakeChatModel("planner", calls, DEFAULT_JUDGE_REPLY)
    config = MeshConfig(
        hermes=ModelConfig("http://planner/v1", "key", "planner"),
        nemotron=None if specialists else ModelConfig("http://worker/v1", "key", "worker"),
        width=width,
        rounds=rounds,
        survivors=survivors,
        temperature=0.85,
        min_temperature=0.20,
        timeout=1.0,
        lightning=(
            ModelConfig("http://lightning/v1", "key", "lightning")
            if specialists
            else None
        ),
        bolt=(
            ModelConfig("http://bolt/v1", "key", "bolt") if specialists else None
        ),
        super_vl=(
            ModelConfig("http://super-vl/v1", "key", "super-vl")
            if specialists
            else None
        ),
    )
    mesh = mesh_module.AnnealedMesh(config)
    mesh.hermes = hermes
    if specialists:
        mesh.lightning = FakeChatModel("lightning", calls, DEFAULT_JUDGE_REPLY)
        mesh.bolt = FakeChatModel("bolt", calls, DEFAULT_JUDGE_REPLY)
        mesh.super_vl = FakeChatModel("super-vl", calls, DEFAULT_JUDGE_REPLY)
    else:
        mesh.nemotron = FakeChatModel("worker", calls, DEFAULT_JUDGE_REPLY)
    return mesh, calls


ROLE_BY_PROMPT = {
    mesh_module.PLAN_PROMPT: "plan",
    mesh_module.WORKER_PROMPT: "worker",
    mesh_module.LIGHTNING_PROMPT: "lightning",
    mesh_module.BOLT_PROMPT: "bolt",
    mesh_module.SUPER_VL_PROMPT: "super_vl",
    mesh_module.JUDGE_PROMPT: "judge",
    mesh_module.FINAL_PROMPT: "final",
}


def roles(calls: list[RecordedCall]) -> list[str]:
    return [ROLE_BY_PROMPT[call.system] for call in calls]


def test_call_ordering_plan_rounds_judge_synthesis() -> None:
    mesh, calls = build_mesh(width=4, rounds=3)
    result = asyncio.run(mesh.run("  write a haiku  "))

    assert result.task == "write a haiku"  # run() strips the task
    expected = ["plan"]
    for _ in range(3):
        expected += ["worker"] * 4 + ["judge"]
    expected += ["final"]
    assert roles(calls) == expected
    # 1 plan + 3 rounds x (4 workers + 1 judge) + 1 synthesis = 17 calls
    assert len(calls) == 17
    # plan system prompt is exact; synthesis is the last call
    assert calls[0].system == mesh_module.PLAN_PROMPT
    assert calls[-1].system == mesh_module.FINAL_PROMPT
    # first-round worker prompts rotate the strategy list in order
    first_workers = [call.user for call in calls[1:5]]
    for index, (prompt, strategy) in enumerate(
        zip(first_workers, mesh_module.STRATEGIES)
    ):
        assert f"Round 1: {strategy}" in prompt
        assert prompt.startswith("Task:\nwrite a haiku\n\nPlan:\nthe plan")


def test_temperature_anneal_schedule() -> None:
    mesh, calls = build_mesh(width=4, rounds=3)
    asyncio.run(mesh.run("task"))

    worker_temps = [c.temperature for c in calls if ROLE_BY_PROMPT[c.system] == "worker"]
    judge_temps = [c.temperature for c in calls if ROLE_BY_PROMPT[c.system] == "judge"]
    plan_temp = calls[0].temperature
    final_temp = calls[-1].temperature

    # linear anneal from temperature down to min_temperature across rounds
    from pytest import approx

    assert worker_temps == [
        approx(temperature)
        for temperature in (
            [0.85] * 4 + [0.525] * 4 + [0.20] * 4
        )
    ]
    assert judge_temps == [0.0] * 3
    assert plan_temp == 0.2  # complete() default
    assert final_temp == 0.1

    # single-round mesh pins the temperature() boundary: rounds == 1 -> min
    single, single_calls = build_mesh(width=1, rounds=1)
    assert single.temperature(0) == 0.20
    asyncio.run(single.run("task"))
    assert [c.temperature for c in single_calls if ROLE_BY_PROMPT[c.system] == "worker"] == [0.20]


def test_survivor_selection_and_information_flow() -> None:
    # judge ranks candidates 2 (90) and 3 (70) on top; survivors=2 keeps them
    mesh, calls = build_mesh(width=4, rounds=1, survivors=2)
    result = asyncio.run(mesh.run("task"))

    assert [c.score for c in result.finalists] == [90.0, 70.0]  # sorted desc, float
    assert [c.text for c in result.finalists] == [
        "candidate-worker-2",
        "candidate-worker-3",
    ]
    assert [c.critique for c in result.finalists] == ["strong", "decent"]
    # synthesis input carries only the survivors, with scores and critiques
    final_user = calls[-1].user
    assert "Score 90.0: candidate-worker-2\nCritique: strong" in final_user
    assert "Score 70.0: candidate-worker-3\nCritique: decent" in final_user
    assert "candidate-worker-1" not in final_user
    assert "candidate-worker-4" not in final_user

    # with rounds=2, round-2 worker prompts receive round-1 survivors as context
    mesh2, calls2 = build_mesh(width=4, rounds=2, survivors=2)
    asyncio.run(mesh2.run("task"))
    round2_workers = [
        c.user
        for c in calls2
        if ROLE_BY_PROMPT[c.system] == "worker" and "Round 2:" in c.user
    ]
    assert len(round2_workers) == 4
    for prompt in round2_workers:
        assert "Previous best:\ncandidate-worker-2\n\ncandidate-worker-3" in prompt


def test_judge_strict_json_ranking_parse() -> None:
    parse = mesh_module.AnnealedMesh._parse_rankings

    # valid parse: index is 1-based, score coerced, critique optional
    assert parse(json.dumps([{"index": 2, "score": 88}]), 4) == [
        {"index": 2, "score": 88}
    ]
    # malformed JSON -> RuntimeError (not JSONDecodeError)
    for bad_json in ("", "not json", '{"index": 1}'):
        try:
            parse(bad_json, 4)
        except RuntimeError as error:
            assert "invalid JSON" in str(error) or "must be a JSON array" in str(error)
        else:
            raise AssertionError(f"expected RuntimeError for {bad_json!r}")
    # non-array JSON -> RuntimeError
    try:
        parse('{"a": 1}', 4)
    except RuntimeError as error:
        assert "must be a JSON array" in str(error)
    else:
        raise AssertionError("expected RuntimeError for non-array JSON")
    # unusable entries are dropped; nothing usable -> RuntimeError
    try:
        parse(json.dumps([{"index": 9, "score": 1}, {"index": 0, "score": 1}]), 4)
    except RuntimeError as error:
        assert "no usable scores" in str(error)
    else:
        raise AssertionError("expected RuntimeError for out-of-range indices")
    # junk mixed with valid entries: non-dict items skipped, duplicates ignored
    mixed = json.dumps(
        [
            "garbage",
            {"index": 1, "score": 80},
            {"index": 1, "score": 99},
            {"index": True, "score": 5},  # bool index rejected
            {"index": 3, "score": 60.5, "critique": "ok"},
        ]
    )
    assert parse(mixed, 4) == [
        {"index": 1, "score": 80},
        {"index": 3, "score": 60.5, "critique": "ok"},
    ]


def test_mesh_result_shape() -> None:
    mesh, _calls = build_mesh(width=4, rounds=1, survivors=2)
    result = asyncio.run(mesh.run("shape task"))

    assert isinstance(result, mesh_module.MeshResult)
    assert result.task == "shape task"
    assert result.plan == "the plan"
    assert result.answer == "the final answer"
    assert len(result.finalists) == 2
    first = result.finalists[0]
    assert (first.text, first.score, first.critique) == (
        "candidate-worker-2",
        90.0,
        "strong",
    )
    as_dict = result.to_dict()
    assert set(as_dict) == {"task", "plan", "answer", "finalists"}
    assert as_dict["finalists"][0] == {
        "text": "candidate-worker-2",
        "score": 90.0,
        "critique": "strong",
    }


def test_empty_task_rejected() -> None:
    mesh, _calls = build_mesh()
    for blank in ("", "   "):
        try:
            asyncio.run(mesh.run(blank))
        except ValueError as error:
            assert "Task cannot be empty" in str(error)
        else:
            raise AssertionError("expected ValueError for empty task")
    assert _calls == []  # nothing was sent upstream


def test_specialist_rotation_three_model_mode() -> None:
    mesh, calls = build_mesh(width=3, rounds=2, specialists=True)
    result = asyncio.run(mesh.run("task"))

    # each round hits lightning, bolt, super_vl in order, one call each
    assert roles(calls) == [
        "plan",
        "lightning",
        "bolt",
        "super_vl",
        "judge",
        "lightning",
        "bolt",
        "super_vl",
        "judge",
        "final",
    ]
    texts = sorted(c.text for c in result.finalists[:1])
    assert texts  # sanity: run completed
    # width > 3 wraps around the three specialists
    mesh5, calls5 = build_mesh(width=5, rounds=1, specialists=True)
    asyncio.run(mesh5.run("task"))
    assert roles(calls5)[1:6] == ["lightning", "bolt", "super_vl", "lightning", "bolt"]


def test_width_below_three_rejected_in_specialist_mode() -> None:
    # direct construction skips config validation, so run() must still guard
    mesh, _calls = build_mesh(width=2, specialists=True)
    try:
        asyncio.run(mesh.run("task"))
    except ValueError as error:
        assert "MESH_WIDTH must be at least 3" in str(error)
    else:
        raise AssertionError("expected ValueError for width < 3 with specialists")
    assert _calls == []
