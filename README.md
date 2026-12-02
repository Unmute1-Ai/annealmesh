# AnnealMesh

**Multi-model candidate generation, ranking, and synthesis.**

[Portfolio](https://github.com/Unmute1-Ai/Unmute1ai#readme) · [Engineering](https://github.com/Unmute1-Ai/U1Ai#readme) · [Security evidence](https://github.com/Unmute1-Ai/glass-box#readme)

AnnealMesh coordinates a planner, parallel candidate generators, a model-based judge, and a final synthesis step. The checked-in Python package includes command-line, web, and speech interfaces.

**Status: development implementation.** Model-based scores are advisory evaluations, not formal proof or authorization to execute actions.

## How it works

1. Generate a short plan with constraints and success criteria.
2. Produce candidates using several reasoning strategies.
3. Rank candidates using structured judge responses.
4. Carry selected candidates into later rounds while lowering sampling temperature.
5. Synthesize a final response from the plan and finalists.

The implementation uses an annealing-inspired temperature schedule. It does not implement a physical thermodynamic system or a general mathematical proof verifier.

## Setup

Requires Python 3.11+ and configured model endpoints.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[web,voice,dev]"
cp .env.example .env
```

On Windows, activate with `.venv\Scripts\activate`. Configure the providers described in [.env.example](.env.example). Keep credentials local.

## Three-model Nemotron MoA

AnnealMesh supports an optional three-specialist mode while preserving the legacy single-worker configuration:

- **Nemotron 3.5 Lightning** — fast intent and structured-output candidate.
- **Nemotron 3.5 Bolt** — multistep planning candidate.
- **Nemotron 3.5 Super VL** — deeper reasoning and ambiguity-check candidate.

Set all three `NEMOTRON_LIGHTNING_*`, `NEMOTRON_BOLT_*`, and `NEMOTRON_SUPER_VL_*` variable groups together. Each endpoint must speak the OpenAI-compatible chat-completions API, and its configured model ID must match the ID served by that endpoint. The existing `HERMES_*` endpoint remains the planner, advisory judge, and final synthesizer. Set `MESH_WIDTH` to at least 3 so every specialist contributes a candidate each round. If all specialist variables are unset, the previous `NEMOTRON_*` single-worker mode remains available.

**Live smoke test:** After setting the real endpoint URLs, API keys, and exact model IDs in `.env`, run the following on a host that can reach all three model servers:\n\n\`\`\`bash\nset -a\n. ./.env\nset +a\npython scripts/smoke_test_specialists.py\n\`\`\`\n\nThe runner checks each endpoint's `/v1/models` response when available, verifies the configured ID is listed, sends a real chat-completions request, measures request latency, and emits JSON without printing API keys or response text. A zero exit status means all three endpoints returned non-empty text; it is a connectivity smoke test, not a quality or safety benchmark.\n\n**Current scope:** Super VL currently receives text prompts through the shared chat client. This change does not yet pass image/video payloads into the model; native multimodal request support is a separate integration task. Model scores are advisory and never grant tool permissions. External actions still require a separately enforced authorization boundary such as U1Si-Q/Sentinel.


## Voice benchmark protocol

The paired U1 Voice vs. ELAV8 Voice protocol and 24-case test set are in [benchmarks/voice-comparison-protocol.md](benchmarks/voice-comparison-protocol.md) and [benchmarks/voice_tasks.jsonl](benchmarks/voice_tasks.jsonl). They define repeatable scoring for intent/slot accuracy, task success, latency, accessibility, privacy evidence, and authorization failures. These are test fixtures only; no comparative results are claimed until both products are tested under matched conditions.

## Interfaces

| Interface | Command |
| --- | --- |
| Web application | `annealmesh-web` |
| Text CLI | `annealmesh "Compare two approaches to accessible onboarding"` |
| Speech CLI | `annealmesh-voice ./question.wav -o ./answer.wav` |

The previous `hermes-web`, `hermes-mesh`, and `hermes-voice` command names remain installed as aliases. Speech requires its configured providers as well as model endpoints.

## Development

```bash
python -m compileall -q src
```

The `dev` extra installs pytest for the test suite. Installation and compilation checks do not validate live provider behavior or response quality.

## Repository map

- [src/annealmesh/mesh.py](src/annealmesh/mesh.py) — candidate generation, temperature schedule, ranking, and synthesis.
- [src/annealmesh/config.py](src/annealmesh/config.py) — runtime configuration.
- [src/annealmesh/api.py](src/annealmesh/api.py) — web service.
- [docs/](docs/) — supporting documentation.
- [PRODUCTION_READINESS.md](PRODUCTION_READINESS.md) — deployment requirements.
- [SECURITY.md](SECURITY.md) — security guidance.

## Authority boundary

A candidate's score does not grant permission. Any integration that performs external actions needs a separately enforced authorization boundary. The intended Sentinel relationship is an architecture boundary, not evidence of an integrated enforcement service in this package.

---

**Unmute1AI · Intelligence recommends. Authority decides.**
