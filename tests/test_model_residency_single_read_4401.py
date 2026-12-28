"""Issue #4401 (PERF-52), the double-computation half: the plan-time residency
read computes its candidates once.

`_plan_time_residency` gated the server read on `residency_wanted` — which is
`bool(residency_candidates(...))` — and then called `residency_candidates`
again for the read itself. Each call re-parses the whole composition
(`composition_program`) and re-runs the scheduling walk, so a placement whose
arm wrote `prefer resident` paid that twice back-to-back before `compile_files`
parsed the files yet again. The gate and the read now share one computation:
the candidates are computed once, the gate is `not wanted`, and the same dict
goes to the read.

These tests hold the fix to its contract: the candidates are computed exactly
once per plan-time read (where the pre-fix code computed them twice), the
gate still returns early for a composition that did not opt in without touching
the configuration, and the refusal path still surfaces the binding error.

The issue's other two halves are deliberately out of scope here and named in
the PR: memoizing `composition_program` itself (an in-process memo must
re-validate every file the parse read — roots AND the `use` closure AND the
directory listings a resolution searches — or it can serve a stale program;
the loader records its reads, so the discipline exists, but it is its own
change) and the child-boot re-derivation in `verify_handoff` (once per child
process, so an in-process memo cannot help it; it needs a disk cache or a
re-derivation from the IR the boot already compiled).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from revl import model_schedule as ms  # noqa: E402
from revl import placement as _placement  # noqa: E402
from revl import providers as _providers  # noqa: E402

# The opted-in composition from tests/test_model_residency_plan_515.py: one
# arm wrote `prefer resident` over the candidate set {fast, small}.
TWO_ARMS = """
model role fast on_device device gpu memory 6144 quant q4_k_m
model role small on_device device cpu memory 512 quant int8
model role cloud off_device

service Answer {
  fn classify(text: Str) -> Str
  fn label(text: Str) -> Str
  fn other(text: Str) -> Str
}

component Classifier provides out: Answer {
  route model on classify {
    confidential -> fast | small prefer resident
  }
  route model on label {
    * -> fast | small
  }
  route model on other {
    * -> cloud
  }
  provide out {
    fn classify(text) = text
    fn label(text) = text
    fn other(text) = text
  }
}
"""

#: The same composition with the clause removed, byte for byte otherwise.
WRITTEN_ORDER = TWO_ARMS.replace(" prefer resident", "")

DEVICES = [{"name": "gpu0", "device": "gpu", "memory_mib": 8192,
            "quantisation": ["q4_k_m"]},
           {"name": "cpu0", "device": "cpu", "memory_mib": 16384,
            "quantisation": ["int8"]}]


def _program(tmp_path, source: str = TWO_ARMS, host: str = "edge") -> tuple:
    """Write the composition and return `(files, processes)`."""
    app = tmp_path / "app.rvl"
    app.write_text(source, encoding="utf-8")
    return ([str(app)],
            {host: {"components": ["Classifier"],
                    "devices": [dict(d) for d in DEVICES]}})


def _providers_path(tmp_path) -> str:
    path = tmp_path / "providers.json"
    path.write_text(json.dumps({"roles": {}}), encoding="utf-8")
    return str(path)


def test_the_plan_time_read_computes_the_candidates_once(tmp_path, monkeypatch):
    """The gate and the read share one computation: `residency_candidates` runs
    exactly once per plan-time read, where the pre-fix code ran it twice (once
    inside `residency_wanted`, once for the read itself)."""
    files, processes = _program(tmp_path)
    providers = _providers_path(tmp_path)
    calls = {"n": 0}
    real = ms.residency_candidates

    def counting(files, processes):
        calls["n"] += 1
        return real(files, processes)

    monkeypatch.setattr(ms, "residency_candidates", counting)
    # stop after the candidates, before any server is asked: the binding check
    # refuses, and the refusal is what the caller sees either way.
    def refuse_bind(*args, **kwargs):
        raise _providers.ProviderError("stop here")

    monkeypatch.setattr(_providers, "bind_for_run", refuse_bind)

    result, problem = _placement._plan_time_residency(files, processes, providers)
    assert result == {}
    assert problem == "stop here"
    assert calls["n"] == 1, f"residency_candidates ran {calls['n']} times"


def test_the_gate_still_returns_early_without_the_clause(tmp_path, monkeypatch):
    """A composition that did not opt in still returns before the configuration
    is read — and the candidates are still computed only once."""
    files, processes = _program(tmp_path, WRITTEN_ORDER)
    providers = _providers_path(tmp_path)
    calls = {"n": 0, "bind": 0}
    real = ms.residency_candidates

    def counting(files, processes):
        calls["n"] += 1
        return real(files, processes)

    def counting_bind(*args, **kwargs):
        calls["bind"] += 1
        raise _providers.ProviderError("stop here")

    monkeypatch.setattr(ms, "residency_candidates", counting)
    monkeypatch.setattr(_providers, "bind_for_run", counting_bind)

    assert _placement._plan_time_residency(files, processes, providers) == ({}, None)
    assert calls == {"n": 1, "bind": 0}


def test_the_refusal_path_is_unchanged(tmp_path, monkeypatch):
    """With the clause opted in and a binding that refuses, the caller still
    gets the binding's diagnostic — the single computation changed nothing
    about what the read answers."""
    files, processes = _program(tmp_path)
    providers = _providers_path(tmp_path)

    def refuse_bind(*args, **kwargs):
        raise _providers.ProviderError("credential unset for role `fast`")

    monkeypatch.setattr(_providers, "bind_for_run", refuse_bind)
    result, problem = _placement._plan_time_residency(files, processes, providers)
    assert result == {}
    assert problem == "credential unset for role `fast`"
