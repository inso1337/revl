"""Issue #4494: the `Retained[T, P]` parameter qualifier survives the IR.

`extract_and_normalize` strips `Retained[T, P]` off a service-operation
signature before lowering, so the IR recorded `go(row: Retained[Str, P])` as
`go(row: Str)`. A unit compiled against that IR as a manifest (a per-turn
source, `revl_load`/`revl_swap` against a running composition) reaches the
operation only through it, so it could not see the parameter's retention
qualifier at all — `taint.fold_ambient_composition` had nothing to read back.

The IR now keeps what the strip removed, beside the bare type:
- `retained` on a parameter, carrying the retention origin (`retained:<policy>`).

`taint.fold_ambient_composition` reads it back for every unit compiled against
the manifest. This mirrors the #1937 `trusted`/`untrusted`/`returns_qualifier`
stamps (tests/test_taint_ir_qualifiers_1937.py).

On the base commit the IR carries no `retained` marker and the fold reads
nothing, so the marker and fold tests fail (RED); with the fix they pass
(GREEN). The no-qualifier byte-identity control passes on both.
"""

import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.admission import _service_from_ir  # noqa: E402
from revl.compiler import compile_source  # noqa: E402
from revl.taint import TaintModel, _fold_declared_qualifiers  # noqa: E402

POLICY = (
    'retention customer_pii {\n'
    '  until: "2099-01-01T00:00:00Z"\n'
    '  residence: "eu"\n'
    '  deleters: dpo, subject\n'
    '  derivatives: summary, index\n'
    '}\n'
)

BASE = (POLICY
        + 'service Ops { emission fn go(row: Retained[Str, customer_pii]) -> Int }\n'
        + 'component Store provides ops: Ops {\n'
        + '  provide ops { fn go(row) { return 0 } }\n'
        + '}\n')

ORIGIN = "retained:customer_pii"


def _manifest() -> dict:
    return compile_source(BASE, "base.rvl")


# ------------------------------------------------ the IR keeps the qualifier


def test_the_ir_records_the_retained_origin_beside_the_bare_type():
    method = _manifest()["services"]["Ops"]["methods"]["go"]
    (row,) = method["params"]
    assert row["type"] == "Str"              # the qualifier is stripped
    assert row["retained"] == ORIGIN         # the origin rides beside it


def test_a_signature_with_no_retained_qualifier_is_byte_identical():
    plain = ("service S { fn f(a: Str) -> Str }\n"
             "component C provides s: S { provide s { fn f(a) = a } }\n")
    method = compile_source(plain, "plain.rvl")["services"]["S"]["methods"]["f"]
    assert method == {"params": [{"name": "a", "type": "Str"}],
                      "returns": "Str", "emission": False}


# ------------------------------------------------ across the manifest boundary


def test_the_ambient_fold_reads_the_retained_origin_back():
    """A cross-unit consumer reconstructs the operation from the IR manifest;
    the fold must restore the retention origin the declaring unit stamped."""
    ir = _manifest()
    service = _service_from_ir("Ops", copy.deepcopy(ir["services"]["Ops"]))
    method = service.methods["go"]
    assert getattr(method, "retained_params", None) == {0: ORIGIN}
    model = TaintModel()
    _fold_declared_qualifiers(model, {"Ops": service})
    assert model.retained_params.get("go") == {0: ORIGIN}


def test_the_fold_leaves_a_method_with_no_retained_param_untouched():
    plain = compile_source(
        "service S { fn f(a: Str) -> Str }\n"
        "component C provides s: S { provide s { fn f(a) = a } }\n",
        "plain.rvl")
    service = _service_from_ir("S", copy.deepcopy(plain["services"]["S"]))
    model = TaintModel()
    _fold_declared_qualifiers(model, {"S": service})
    assert model.retained_params == {}
