"""The self-hosted cordis-wasm EMITTER (selfhost/emit_wasm.rvl, roadmap item 200 —
Path B slice 1 for the WASM tier): compiled by revl, emitted through the python
backend, executed, and cross-checked BYTE-FOR-BYTE against the reference emitter
(backends/wasm/emit.py's ``emit``) over a corpus of interchange-IR documents.

This is the wasm instance of the self-host emit oracle — the exact shape of
tests/test_selfhost_emit_{py,ts,rust}.py: two independent implementations of one
lowering (the reference backend and its revl port) are forced to agree, and the
agreement is the strongest an emitter can be held to: the emitted WAT
(WebAssembly text) source must be identical to the last byte. The reference is
ground truth; any divergence is a defect in the slice.

wasm is the HARDEST tier — WAT is S-expressions, ``Int`` is i64 while every
address is i32, and even a one-line function drags in the whole ~430-line
linear-memory + checked-arithmetic helper preamble (``_helper_funcs``). The
byte-reproducible corner this slice mirrors is a FUNCTION-ONLY v3 document over
the SCALAR value ABI (Int / Int32 / Bool / Float), which is the corner of the
reference's ``_V3Emitter.emit`` -> ``_emit_function`` -> ``_emit_stmts`` /
``_expr`` that needs NO data segments (``heap_start`` stays 0) and NONE of the
demand-driven helpers ($f64_to_str / $str_index_of / $str_split / $str_join):

Covered subset (what emits byte-identical):
  * the module scaffold — the 4-line banner, ``(module``, the exported memory,
    the ``$__hp`` bump-pointer global at 0, the constant helper preamble
    (embedded verbatim in the .rvl as a fixed second implementation of the same
    bytes), and the fn-block layout;
  * ``_emit_function`` — params as ``$p_<name>``, the result, the sorted
    ``$l_<name>`` locals with per-binding wasm widths, the always-present
    ``$__revl_tmp`` scratch, and the trailing stack-polymorphic ``unreachable``
    a diverging body needs;
  * ``_emit_stmts`` — let/var/assign (with the width tracking that types each
    local), return, if/else, while, the bare-expr ``(drop)``, and assert;
  * ``_expr`` — lit (Int ``i64.const`` / Bool ``i32.const``), var (the
    param/local slot), bin (the checked ``$int_add``/``$int_sub``/``$int_mul``
    and their ``$int32_*`` twins, integer remainder, native f64 true division,
    arithmetic and comparisons, the i64/i32 comparisons,
    ``&&``/``||`` as ``i32.and``/``i32.or``), un (``!`` as ``i32.eqz``, ``-`` as
    a checked subtract-from-zero).

Initially OUT (excluded from the first corpus, deferred to later Path B slices):
any value that touches linear memory (Str, List, records, tagged Opt/Result/user
variants — string literals pool into ``data`` and move ``heap_start``, and each
value threads ``$alloc``/``_str_ptr``/the nested scratch-pointer stack); every
``builtin``/``len`` node
(``.to_int()`` widening is a ``builtin``, not a bare ``widen`` marker) and the
``for`` loop (a memory walk); components/services entirely; ``match``/``adt`` over
tagged cells; arrow values; ``??``; field/index; ``@wasm`` externs; and in-file
``test``/lifecycle-test emission.

Slice 2 (``strlit.rvl``) added the Str-literal ``data``-segment pool, and slice 3
(``listmem.rvl`` / ``recmem.rvl``) the rest of the *allocation* surface: ``List``
and record VALUES in linear memory — ``$alloc``, the ``[u32 count][slot…]`` /
declared-order-field-slot layouts, ``_slot_store`` widening, the nesting-depth
scratch pointer (``_acquire_tmp`` -> ``__revl_tmp`` / ``__revl_tmp_n1`` …, with
``_tmp_extra`` reconstructed from the max allocation depth), and the
``_type_comments`` layout block. Elements/fields are scalars or ``Str``
literals.

Slice 4 adds the READ and tagged-CONSTRUCTION surface: ``reads.rvl`` the field
(``_field_expr``) and index (``_index_expr``) reads plus ``x.length`` (the
``len`` node) via ``_slot_load``; ``variants.rvl`` the ``[u32 tag][pad][slot]``
tagged cell (``_make_tagged`` / ``_tagged_layout`` / ``_tag_of``) for the
built-in ``Opt``/``Result`` and user ``variant``s, nullary and payload cases,
nested cells, and the ``@variant`` layout comments; ``forloop.rvl`` the ``for
(x of xs)`` list walk (the ``for_ptr``/``for_cnt``/``for_idx`` cursor triple in
pre-order loop-id order); and ``builtins.rvl`` the ``builtin`` method surface
whose helpers all live in the always-emitted preamble (``length``, the
``to_int``/``to_int32`` widths, the four integer divisions, ``to_str`` /
``Str.to_int``, and ``push``/``concat``/``slice``/``charAt``/``charCodeAt``/
``startsWith``/``endsWith`` over Str and List).

Issue #3425 adds native Float values (float_scalar.rvl and float_slots.rvl),
Float.to_str and interpolation with demand-pulled helpers (float_format.rvl
and wasm_true_division_port_gap.rvl), and UTF-8 literal pooling. This mirrors
the reference's formatting fence rather than implementing a new converter.

``tagged_reads.rvl`` adds READING a tagged cell: ``match`` (``_match_expr``,
the ``msc_<id>`` scrutinee locals numbered in the same pre-order as the total
forms, the sorted ``l_<bind>`` payload locals at their payload width, the
wildcard tail) and ``??`` (``_nullish_expr``, the Opt cell held in the
depth-indexed scratch).

``readers.rvl`` adds the demand-pulled reader helpers: ``indexOf`` over Str
and over ``List[Str|Int|Int32|Bool]`` (with and without a start index),
``split``, ``join``, ``to_char``, the single-character ASCII classifiers and Str
ordering (``$str_cmp``). Each helper is appended only when a body calls it, in
the reference's fixed order. ``checked_div.rvl`` adds the total division forms
(``checked_div_trunc``/``_floor``/``_euclid``/``checked_mod``): the per-call
``cdiv_<n>_a``/``_b`` operand locals and the zero-divisor and ``Int.MIN / -1``
Err cells.

Still OUT: the ``Map`` value type (a named refusal); ``indexOf`` over a List
whose element has no equality on this tier, and a total form in a record literal
field (named refusals, ``emit_wasm_refusals/``);
components/services; arrow values; ``@wasm`` externs; anonymous records reached
with no expected type (the ``_anon`` counter path); and in-file ``test``/
lifecycle-test emission."""

import importlib.util
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files, compile_source  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))

from _boundary_witness import assert_boundary_witness  # noqa: E402

CORPUS_DIR = ROOT / "tests" / "fixtures" / "emit_wasm_corpus"
CORPUS = [
    "helper_named_fns.rvl",  # issue #1756: user fns named `int_add`, `alloc`,
                             # `str_concat` beside the helpers of those names
    "scratch_names.rvl",
    "widening.rvl",
    "float_scalar.rvl",  # native f64 scalar values (issue #3425)
    "float_slots.rvl",   # lossless Float record/list slots
    "float_format.rvl",  # conversion and interpolation (including UTF-8)
    "../wasm_true_division_port_gap.rvl",  # original #3425 witness
    "../emit_py_corpus/checked_arith.rvl",  # total checked_add/sub/mul (docs/arithmetic.md)
    "residuals.rvl",
    "folding.rvl",
    "calls.rvl",
    "inference.rvl",
    "string_ops.rvl",
    "arith.rvl",    # checked int/int32 +-*, % (rem_s), i64/i32 cmp, &&/||, !, unary -
    "constfold.rvl",  # item 432(g): constant `+ - *` folded to one const, the
                      # overflowing ones declined so their checked helper (and
                      # its runtime trap) stays, and the exact-Int.MIN product
                      # that DOES fit
    "bitwise.rvl",  # Int32 bitwise & | ^ << >> and unary ~ (item 366, item 391 self-host port)
    "control.rvl",  # if/else, while, let/var/assign, bare-expr drop, assert, divergence
    "strlit.rvl",   # the Str-literal memory ABI: data-segment pooling, _wat_bytes,
                    # first-encounter dedup, 4-byte stride, 8-aligned heap_start, _str_ptr
    "listmem.rvl",  # slice 3a: the List value ABI — $alloc, [u32 count][slot…]
                    # layout, _slot_store widening, the nesting-depth scratch
                    # (_acquire_tmp / __revl_tmp_n*), flat + nested + let/return
    "recmem.rvl",   # slice 3b: the record value ABI — declared-order 8-byte-slot
                    # fields, nested record/list fields on deeper scratch, the
                    # _type_comments layout block, field-set-match let inference
    "reads.rvl",    # slice 4a: field access + index READS — slot_load, declared
                    # field offsets, constant/variable list index, `x.length`
                    # (the len node), reads composed on reads
    "variants.rvl", # slice 4b: tagged-union CONSTRUCTION — the [u32 tag][pad]
                    # [slot payload] cell, Opt/Result built-ins + user variants,
                    # nullary vs payload cases, nested cells + lists of cells,
                    # the @variant layout comments
    "forloop.rvl",  # slice 4c: the `for (x of xs)` list walk — for_ptr/cnt/idx
                    # cursor locals, pre-order loop-id numbering (siblings,
                    # nested, in-if), the element slot_load at the bind's width
    "builtins.rvl", # slice 4d: the preamble-backed builtin/len surface — length,
                    # to_int/to_int32 widths, the four int divisions, to_str /
                    # Str.to_int, push/concat/slice/charAt/charCodeAt/startsWith/
                    # endsWith over Str and List
    "shortcircuit.rvl",  # item 458 / 1041: `&&`/`||` short-circuit through the
                    # folded `(if (result i32) …)` branch when the right operand
                    # can trap, allocate or read memory (`%`, `/`, the checked
                    # `*`, an index, a `len`, a call, a `Str` compare), and keep
                    # the strict single `i32.and`/`i32.or` when it provably
                    # cannot (constants, local reads, and `!`/comparison/logical
                    # combinations of those)
    "externs.rvl",  # issue 1130: a DECLARED extern with no `@wasm` body. The
                    # reference answers one with a named
                    # `;; unsupported on this tier: externs … (no @wasm body)`
                    # comment — a refusal it states in the output — and the port
                    # reproduces it, so the byte oracle covers the sentence like
                    # any other emitted text
    "loopctrl.rvl", # item 379 / 391: break/continue via named labels
                    # ($revl_brk_N/$revl_top_N, inner $revl_cnt_N so `for`'s
                    # continue still runs idx++), nested-if/nested-loop targeting,
                    # and the break-aware while(true) terminates-check (C4)
    "recupdate.rvl", # issue #3830: functional record update `{r | f = e}`:
                    # $record_clone of the base, then source-order slot stores
                    # on the same depth-indexed scratch a record literal uses
    "tagged_reads.rvl",  # tagged-cell READS: `match` over Opt/Result/user
                    # variants (msc_<id> scrutinee locals, l_<bind> payload
                    # locals, nested and wildcard arms, eleven matches so the
                    # msc names sort as text) and `??` over Opt at depth > 0
    "readers.rvl",  # the demand-pulled reader helpers: indexOf over Str and
                    # List (Str bytes or the slot pattern, with and without a
                    # start index), split, join, to_char, the ASCII classifiers
                    # and Str ordering, each helper appended only on demand
    "checked_div.rvl",  # the total division forms: cdiv_<n>_a/_b operand
                    # locals numbered with the arithmetic forms, the zero
                    # divisor and Int.MIN / -1 Err cells, checked_mod without
                    # the overflow arm
]


def _load_reference_emit():
    """The reference emitter, loaded by path so we compare against the exact
    file this slice mirrors (not whatever `revl` re-exports)."""
    spec = importlib.util.spec_from_file_location(
        "wasmemit_reference", ROOT / "backends" / "wasm" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_emitted() -> dict:
    """Compile selfhost/emit_wasm.rvl, emit python, exec it. The file's component
    wrapper makes the emitted module `from runtime import …`; the pure emitter
    functions under test never touch it, so a lazy stub suffices (as in the
    other self-host stage tests)."""
    ir = compile_files([str(ROOT / "selfhost" / "emit_wasm.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "wasmemit_selfhost_backend", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_emit_wasm.py", "exec"), namespace)
    finally:
        if had_runtime:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def emitted():
    return _exec_emitted()


@pytest.fixture(scope="module")
def reference():
    return _load_reference_emit()


@pytest.mark.parametrize("rel", CORPUS)
def test_selfhosted_emitter_is_byte_identical(emitted, reference, rel):
    """The self-hosted emitter's WAT output == the reference's, byte-for-byte,
    for every interchange-IR document in the covered subset.

    The reference emits a `{module_name: wat}` dict; a function-only document has
    the single `functions` module, which is what this slice reproduces."""
    ir = compile_files([str(CORPUS_DIR / rel)])
    want = reference.emit(ir)["functions"]
    got = emitted["emit_wasm_src"](ir)
    assert got == want, (
        f"self-hosted emitter diverged from the reference on {rel}\n"
        f"--- lengths ref={len(want)} got={len(got)} ---"
    )


def test_selfhosted_emitter_output_scaffold(emitted):
    """A byte-identical output is trivially valid WAT source; pin the scaffold
    and a representative body detail so a regression in the banner, the helper
    preamble, or the checked-arithmetic lowering surfaces here, not only in the
    byte diff."""
    ir = compile_files([str(CORPUS_DIR / "arith.rvl")])
    src = emitted["emit_wasm_src"](ir)
    assert src.startswith(
        ";; Generated by the revl cordis-wasm backend (ir_version 3)")
    assert '(memory (export "memory") 1)' in src
    assert "(global $__hp (mut i32) (i32.const 0))" in src
    assert "(func $int_add" in src          # the checked-arithmetic preamble
    assert '(func $fn.i64ops (export "i64ops")' in src
    assert "(call $int_add)" in src         # `a + b` lowered through the helper
    assert src.endswith(")\n")


@pytest.mark.parametrize("rel", [
    "widening.rvl", "folding.rvl", "variants.rvl", "scratch_names.rvl", "residuals.rvl",
    "shortcircuit.rvl", "helper_named_fns.rvl", "float_scalar.rvl", "float_slots.rvl",
    "float_format.rvl", "../wasm_true_division_port_gap.rvl", "recupdate.rvl",
    "tagged_reads.rvl", "readers.rvl", "checked_div.rvl",
])
def test_supported_corpus_compiles_as_wasm(emitted, reference, tmp_path, rel):
    compiler = shutil.which("wat2wasm")
    if compiler is None:
        pytest.skip("wat2wasm compiler not installed")
    ir = compile_files([str(CORPUS_DIR / rel)])
    for name, source in (("reference", reference.emit(ir)["functions"]),
                         ("selfhost", emitted["emit_wasm_src"](ir))):
        path = tmp_path / f"{name}.wat"
        path.write_text(source)
        result = subprocess.run(
            [compiler, str(path), "-o", str(tmp_path / f"{name}.wasm")],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("rel", ["float_scalar.rvl", "float_slots.rvl"])
def test_native_float_executes_on_wasmtime(emitted, reference, rel):
    """Execute both byte-oracle sides, including IEEE special values."""
    import math
    import struct

    wasmtime = pytest.importorskip("wasmtime")
    ir = compile_files([str(CORPUS_DIR / rel)])
    for wat in (reference.emit(ir)["functions"], emitted["emit_wasm_src"](ir)):
        engine = wasmtime.Engine()
        store = wasmtime.Store(engine)
        instance = wasmtime.Instance(store, wasmtime.Module(engine, wat), [])
        exports = instance.exports(store)

        def call(name, *args):
            return exports[name](store, *args)

        if rel == "float_scalar.rvl":
            assert call("ratio", 7, 2) == 3.5
            assert call("ratio", -7, 2) == -3.5
            assert call("ratio", 1, 4) == 0.25
            assert call("ratio", 7, 0) == math.inf
            assert math.isnan(call("ratio", 0, 0))
            assert call("narrow_ratio", -7, 2) == -3.5
            assert call("arithmetic", 2.5, 3) == -4.3
            assert call("modulus", -7.5, 2.0) == -1.5
            assert math.isnan(call("modulus", 1.0, 0.0))
            assert call("widen_int", 9007199254740993) == 9007199254740992.0
            assert call("widen_narrow", -2147483648) == -2147483648.0
            assert call("literals", 1) == 0.1
            assert math.copysign(1.0, call("literals", 0)) == -1.0
            assert call("compare", 2.0, 1) == 1
            assert call("compare", math.nan, 1) == 0
            assert call("compare_other", -0.0, 0.0) == 1
            assert call("signed_remainder", -7, 2) == -1
        else:
            for name in ("record_roundtrip", "list_roundtrip", "push_roundtrip"):
                for value in (-0.0, 0.1, math.inf, -math.inf, 5e-324):
                    assert struct.pack(">d", call(name, value)) == struct.pack(">d", value)
            assert call("sum_samples", 1.25, 3.5) == 4.75


def test_nested_scratch_names_sort_lexically(emitted, reference, tmp_path):
    source = tmp_path / "deep.rvl"
    source.write_text(
        "fn deep(__revl_tmp: Int) -> " + "List[" * 12 + "Int" + "]" * 12
        + " { return " + "[" * 12 + "__revl_tmp" + "]" * 12 + " }\n",
        encoding="utf-8",
    )
    ir = compile_files([str(source)])
    got = emitted["emit_wasm_src"](ir)
    assert got == reference.emit(ir)["functions"]
    assert got.index("(local $__revl_tmp_1_n10 ") < got.index("(local $__revl_tmp_1_n2 ")


def test_selfhosted_emitter_in_file_tests_pass(emitted):
    """The .rvl file's own `test` blocks run under the python backend."""
    tests = emitted.get("REVL_TESTS")
    assert tests and len(tests) >= 3, "expected the file's test blocks in REVL_TESTS"
    for entry in tests:
        fn = entry[-1] if isinstance(entry, tuple) else entry
        fn()


def test_fn_type_param_refused(emitted, reference):
    """item 383 / 391 (self-host port): a `.map`/`.filter`/`.reduce` transform
    lowers (in the frontend) to a `list_*` free function with a function-value
    parameter, and a declared function type is not representable on this tier.
    The reference RAISES EmitError; a pure self-host emitter fn cannot `fail`, so
    it refuses within the subset with a loud `<<UNSUPPORTED-fn-type>>` marker instead of
    silently emitting a mis-typed signature. Both refuse the same construct, so
    tests/fixtures/emit_*_corpus/transforms.rvl stays OUT of the byte-identity
    CORPUS above (the reference would raise there) and is checked only here."""
    ir = compile_files([str(CORPUS_DIR / "transforms.rvl")])
    with pytest.raises(reference.EmitError, match="function type"):
        reference.emit(ir)
    got = emitted["emit_wasm_src"](ir)
    assert "<<UNSUPPORTED-fn-type>>" in got


def test_an_untyped_empty_list_is_named(emitted, reference):
    """issue #2911: an empty list literal no flow target or annotation pins has
    no element type, and `_list_type` raises for it (and for the nested shape
    `let xs = [[]]`, whose inner literal gets no type from a sibling item). Both
    documents are reference REFUSALS with no bytes to agree with, so they live in
    `emit_wasm_refusals/` and are pinned here. The port has no refusal channel;
    it answers with the marker instead of silently emitting a count-only cell."""
    for name in ("untyped_empty_list.rvl", "nested_empty_list.rvl"):
        ir = compile_files([str(ROOT / "tests" / "fixtures"
                                / "emit_wasm_refusals" / name)])
        with pytest.raises(reference.EmitError,
                           match="an untyped empty list literal needs an "
                                 "expected List type"):
            reference.emit(ir)
        assert "<<UNSUPPORTED-EMPTY-LIST-TYPE>>" in emitted["emit_wasm_src"](ir)


@pytest.mark.parametrize("name, reason, marker", [
    ("match_arm_width.rvl", "match arm has value type 'Int32'",
     "<<UNSUPPORTED-MATCH-ARM-WIDTH:Int32>>"),
    ("coalesce_default_width.rvl", "the `??` default is 'Int32'",
     "<<UNSUPPORTED-coalesce:Opt[Int]:Int32>>"),
    ("bind_width_conflict.rvl", "`l_v` is bound to both a i64 and a i32",
     "<<UNSUPPORTED-LOCAL-WIDTH:l_v:i64:i32>>"),
    ("total_form_inferred.rvl", "unsupported builtin method 'checked_add'",
     "<<UNSUPPORTED-BUILTIN-TYPE:checked_add>>"),
])
def test_tagged_read_width_refusals_are_named(emitted, reference, name, reason, marker):
    """A tagged read the reference REFUSES has no bytes to agree with; the port
    names it: value widths that disagree (a match arm, a `??` default, one local
    name bound at two widths) and a total-form call the reference would have to
    infer a type for."""
    ir = compile_files([str(ROOT / "tests" / "fixtures" / "emit_wasm_refusals" / name)])
    with pytest.raises(reference.EmitError, match=reason.replace("?", r"\?")):
        reference.emit(ir)
    assert marker in emitted["emit_wasm_src"](ir)


@pytest.mark.parametrize("source, reference_token, port_token", [
    pytest.param("fn f(n: Int) -> Int { let add = (x: Int) => x + 1; return add(n) }",
                 "$f", "<<UNSUPPORTED-EXPR:arrow>>", id="inline-arrow"),
    # `;; Generated` is the banner both sides write. The port-only text is at
    # the CALL: an `@wasm`-bodied extern is never registered as a function by
    # the port, so `render_direct_call` refuses the call by name while the
    # reference renders both the call and `(func $f`. Ordinary calls ARE ported
    # (calls.rvl is in CORPUS above), so this marker names the extern deferral
    # and not calls in general.
    pytest.param("extern pure fn f() -> Int = @wasm { (i64.const 7) }\nfn g() -> Int { return f() }",
                 "(func $f", "<<UNSUPPORTED-CALL:f>>", id="wasm-extern"),
    # issue #1123: the port_token here used to be `$f` — the emitted function
    # itself, present in EVERY wasm emission of this document, so the witness
    # could not tell a named refusal from silence, which is what the port
    # actually produced. It now pins the marker.
    pytest.param('fn f() -> Bool { return true }\ntest "probe" { assert f() }',
                 "$fn.revl_test_probe", "<<UNSUPPORTED-TEST:probe>>", id="in-file-tests"),
])
def test_deferred_families_remain_explicit(emitted, reference, tmp_path, source,
                                         reference_token, port_token):
    """Keep deferred witnesses separate from the byte-agreement workload."""
    path = tmp_path / "boundary.rvl"
    path.write_text(source)
    ir = compile_files([str(path)])
    want, got = reference.emit(ir)["functions"], emitted["emit_wasm_src"](ir)
    assert_boundary_witness(want, got, reference_token, port_token)


def test_a_witness_token_both_sides_emit_is_rejected(emitted, reference, tmp_path):
    """Non-vacuity for the meta-check, planting the exact token it was written for.

    Until item 1136 the `in-file-tests` case above pinned `$f` as its port
    token. Both sides emit it -- it is the document's own function -- so the case
    passed green while the port dropped the entire test section. Plant it back
    and the witness must now refuse it by name; the honest form of the same case
    (the reference's test function, absent from the port) still passes.
    """
    path = tmp_path / "planted.rvl"
    path.write_text('fn f() -> Bool { return true }\ntest "probe" { assert f() }')
    ir = compile_files([str(path)])
    want, got = reference.emit(ir)["functions"], emitted["emit_wasm_src"](ir)
    assert "$fn.f" in want and "$fn.f" in got, (
        "the plant is only a proof while it is text BOTH sides emit"
    )
    with pytest.raises(AssertionError, match="text the REFERENCE also emits"):
        assert_boundary_witness(want, got, "$fn.revl_test_probe", "$fn.f")
    assert_boundary_witness(want, got, "$fn.revl_test_probe", None)


# One body per demand-pulled helper, with the helpers the reference must NOT
# pull in beside it: the `_of` and `_from` twins, and the Str and List forms,
# are separate helpers, so a module calling one carries only that one.
_READER_HELPERS = ("str_index_of", "str_cmp", "list_index_of_str",
                   "list_index_of_slot", "str_index_from",
                   "list_index_from_str", "list_index_from_slot", "str_split",
                   "str_join", "str_of_code_point", "str_char_class")


@pytest.mark.parametrize("source, helper", [
    ('fn f(s: Str) -> Int { return s.indexOf("x") }', "str_index_of"),
    ("fn f(a: Str, b: Str) -> Bool { return a < b }", "str_cmp"),
    ("fn f(xs: List[Str], x: Str) -> Int { return xs.indexOf(x) }", "list_index_of_str"),
    ("fn f(xs: List[Int32], x: Int32) -> Int { return xs.indexOf(x) }", "list_index_of_slot"),
    ('fn f(s: Str) -> Int { return s.indexOf("x", 3) }', "str_index_from"),
    ("fn f(xs: List[Str], x: Str) -> Int { return xs.indexOf(x, 2) }", "list_index_from_str"),
    ("fn f(xs: List[Bool], x: Bool) -> Int { return xs.indexOf(x, 2) }", "list_index_from_slot"),
    ('fn f(s: Str) -> List[Str] { return s.split(",") }', "str_split"),
    ('fn f(xs: List[Str]) -> Str { return xs.join(",") }', "str_join"),
    ("fn f(n: Int) -> Str { return n.to_char() }", "str_of_code_point"),
    ("fn f(s: Str) -> Bool { return s.is_space() }", "str_char_class"),
])
def test_a_reader_helper_is_pulled_alone(emitted, reference, tmp_path, source, helper):
    """Each reader helper is demand-pulled on its own: the module that calls one
    is byte-identical to the reference and defines none of the other ten."""
    path = tmp_path / "reader.rvl"
    path.write_text(source)
    ir = compile_files([str(path)])
    got = emitted["emit_wasm_src"](ir)
    assert got == reference.emit(ir)["functions"]
    defined = [name for name in _READER_HELPERS if f"(func ${name} " in got]
    assert defined == [helper]


@pytest.mark.parametrize("name, reason, marker", [
    ("index_of_no_equality.rvl",
     "indexOf is not lowerable on this tier yet for List .* 'List\\[Float\\]'",
     "<<UNSUPPORTED-BUILTIN:indexOf>>"),
    ("index_of_no_equality_inferred.rvl",
     "indexOf is not lowerable on this tier yet for List .* 'List\\[Point\\]'",
     "<<UNSUPPORTED-BUILTIN:indexOf>>"),
    ("field_read_on_int.rvl", "field access on non-record type 'Int'",
     "<<UNSUPPORTED-FIELD:Int.x>>"),
    ("index_of_undeclared_needle.rvl", "indexOf needle is None but the List carries 'Int'",
     "<<UNSUPPORTED-BUILTIN:indexOf>>"),
    ("order_undeclared_operand.rvl", "relational operator '<' is only lowerable",
     "<<UNSUPPORTED-RELATIONAL:Int:>>"),
    ("total_form_record_field.rvl", "unsupported builtin method 'checked_div_trunc'",
     "<<UNSUPPORTED-BUILTIN-TYPE:checked_div_trunc>>"),
    ("total_form_inferred_nested.rvl", "unsupported builtin method 'checked_div_trunc'",
     "<<UNSUPPORTED-BUILTIN-TYPE:checked_div_trunc>>"),
])
def test_reader_and_total_division_refusals_are_named(emitted, reference, name, reason, marker):
    """What the reference REFUSES in the reader and total-form families has no
    bytes to agree with; the port names each one and pulls in no index helper:
    `indexOf` over a List whose element has no equality on this tier (lowered,
    and inferred at a `let`) or whose needle has no written type, a field read
    on a scalar, an order over an operand of unwritten type, and a total form
    where lowering the value around it infers a type (a record literal field,
    and the nested sites)."""
    ir = compile_files([str(ROOT / "tests" / "fixtures" / "emit_wasm_refusals" / name)])
    with pytest.raises(reference.EmitError, match=reason):
        reference.emit(ir)
    got = emitted["emit_wasm_src"](ir)
    assert marker in got
    assert "(func $list_index_" not in got and "(func $str_cmp" not in got


def _fixture_functions(name):
    path = ROOT / "tests" / "fixtures" / "emit_wasm_refusals" / name
    return path.read_text(encoding="utf-8").split("\nfn ")[1:]


def _refused_sites(emitted, name, tmp_path):
    """A refusal fixture with one refused site per function. The reference
    stops at the first function; the port lowers every one. Yields each
    function's name, the port's block for it, and the function alone in a
    document (with the fixture's types), which is what the reference is asked."""
    path = ROOT / "tests" / "fixtures" / "emit_wasm_refusals" / name
    source = path.read_text(encoding="utf-8")
    got = emitted["emit_wasm_src"](compile_files([str(path)]))
    blocks = {b.split(" ", 1)[0]: b for b in got.split("  (func $fn.")[1:]}
    head, *functions = source.split("\nfn ")
    assert sorted(blocks) == sorted(body.split("(", 1)[0] for body in functions)
    for body in functions:
        fn_name = body.split("(", 1)[0]
        alone = tmp_path / f"{fn_name}.rvl"
        alone.write_text(head + "\nfn " + body, encoding="utf-8")
        yield fn_name, blocks[fn_name], alone


@pytest.mark.parametrize("name, sites", [
    ("total_form_record_field.rvl", {
        "direct": "checked_div_trunc", "payload": "checked_div_floor",
        "nested": "checked_div_euclid", "both_arms": "checked_mod",
        "scrutinee": "checked_add", "inferred_let": "checked_mod"}),
    ("total_form_inferred_nested.rvl", {
        "negated": "checked_div_trunc", "counted": "checked_mod",
        "indexed": "checked_div_floor", "looped": "checked_div_euclid",
        "second_item": "checked_mod", "branch": "checked_div_trunc",
        "list_field": "checked_mod", "update_base": "checked_sub",
        "bare_some": "checked_mul", "first_arm": "checked_mod"}),
])
def test_every_inferred_total_form_site_is_named(emitted, reference, tmp_path, name, sites):
    """Each function is one refused site: alone in a document the reference
    refuses it by the method's name, and in the fixture the port names that
    method in that function's body."""
    seen = []
    for fn_name, block, alone in _refused_sites(emitted, name, tmp_path):
        method = sites[fn_name]
        assert f"<<UNSUPPORTED-BUILTIN-TYPE:{method}>>" in block, fn_name
        with pytest.raises(reference.EmitError,
                           match=f"unsupported builtin method '{method}'"):
            reference.emit(compile_files([str(alone)]))
        seen.append(fn_name)
    assert sorted(seen) == sorted(sites)


NOT_LOWERABLE = ".*is not lowerable"
ANY = "<<UNSUPPORTED-TYPE:Any>>"
EQUALITY = "equality on this tier is lowerable for Int, Int32, Bool, Float, and Str"
EMPTY_LIST = "an untyped empty list literal needs an expected List type"


@pytest.mark.parametrize("name, sites", [
    # `_check_type`: a parameter, a result, a `match` result, a list element, a
    # record field value and a cell payload. The first five functions need
    # nothing unusual: a local annotated `Result[Int, Str]` and bound to
    # `Ok(..)` carries the constructor's `Result[Any, Any]`.
    ("unlowerable_type_sites.rvl", {
        "assigned_match": ("match result: payload of 'Result\\[Any, Any\\]'" + NOT_LOWERABLE, ANY),
        "listed": ("list element: payload of 'Result\\[Any, Any\\]'" + NOT_LOWERABLE, ANY),
        "field_value": ("field 'q': payload of 'Result\\[Any, Any\\]'" + NOT_LOWERABLE, ANY),
        "updated_field": ("field 'q': payload of 'Result\\[Any, Any\\]'" + NOT_LOWERABLE, ANY),
        "payload": ("payload of 'Opt\\[Result\\[Any, Any\\]\\]' case 'Some'" + NOT_LOWERABLE, ANY),
        "any_param": ("parameter x: type 'Any'" + NOT_LOWERABLE, ANY),
        "any_result": ("return: payload of 'Opt\\[Any\\]'" + NOT_LOWERABLE, ANY),
        "map_element": ("parameter xs: list element: type 'Map\\[Str, Int\\]'" + NOT_LOWERABLE,
                        "<<UNSUPPORTED-TYPE:Map[Str, Int]>>"),
        "fn_field": ("parameter h: field 'run' of 'Hook': a declared function type" + NOT_LOWERABLE,
                     "<<UNSUPPORTED-fn-type>>"),
        "fn_param": ("parameter step: a declared function type" + NOT_LOWERABLE,
                     "<<UNSUPPORTED-fn-type>>"),
    }),
    # `_bin_expr`: operand types with no instruction on this tier.
    ("operand_type_sites.rvl", {
        "record_equality": (EQUALITY, "<<UNSUPPORTED-EQUALITY:Point:Point>>"),
        "list_equality": (EQUALITY, "<<UNSUPPORTED-EQUALITY:List[Int]:List[Int]>>"),
        "opt_equality": (EQUALITY, "<<UNSUPPORTED-EQUALITY:Opt[Int]:"),
        "variant_inequality": (EQUALITY, "<<UNSUPPORTED-EQUALITY:Shape:Shape>>"),
        "mixed_width_order": ("relational operator '<' is only lowerable for Int/Int32/Float/Str",
                              "<<UNSUPPORTED-RELATIONAL:Int:Int32>>"),
    }),
    # `_list_type` under `_infer_type`: a literal whose type has to be inferred.
    ("inferred_literal_sites.rvl", {
        "empty_field": (EMPTY_LIST, "<<UNSUPPORTED-BUILTIN-TYPE:empty-list>>"),
        "empty_branch": (EMPTY_LIST, "<<UNSUPPORTED-BUILTIN-TYPE:empty-list>>"),
        "mixed_items": ("all list elements must have the same type on this tier",
                        "<<UNSUPPORTED-BUILTIN-TYPE:list-elements>>"),
        "branch_types": ("if branches must have the same type on this tier",
                         "<<UNSUPPORTED-BUILTIN-TYPE:if-branches>>"),
    }),
    # A call to a function with no result, used as a value. `note` and `take`
    # are the helpers the sites call, and lower.
    ("void_value_sites.rvl", {
        "note": None, "take": None,
        "bound": ("cannot bind a void expression", "<<UNSUPPORTED-BIND-TYPE:u>>"),
        "bound_match": ("cannot bind a void expression", "<<UNSUPPORTED-BIND-TYPE:u>>"),
        "argument": ("void expression used as an argument", "<<UNSUPPORTED-VOID-ARGUMENT:take>>"),
        "field": ("record field 'x' (is void|has void type)", "<<UNSUPPORTED-VOID-FIELD:x>>"),
        "updated": ("record field 'x' is void", "<<UNSUPPORTED-VOID-FIELD:x>>"),
        "element": ("list element is void", "<<UNSUPPORTED-VOID-ELEMENT>>"),
        "negated": ("void operand in unary expression", "<<UNSUPPORTED-VOID-OPERAND>>"),
    }),
    # Issue #4165. `returned_bare` lowers: its own function has no result
    # either, so the call is kept.
    ("void_return.rvl", {
        "note": None, "returned_bare": None,
        "returned": ("void expression returned from a typed function",
                     "<<UNSUPPORTED-VOID-RETURN>>"),
    }),
    ("void_match_arm.rvl", {
        "note": None, "count": None, "label": None, "returned": None, "mixed": None,
        "valued": None,
        "typed": ("match arm is void but the match result is 'Str'",
                  "<<UNSUPPORTED-VOID-ARM>>"),
        "typed_int": ("match arm is void but the match result is 'Int'",
                      "<<UNSUPPORTED-VOID-ARM>>"),
    }),
    ("void_assign.rvl", {
        "note": None,
        **{name: ("cannot bind a void expression", "<<UNSUPPORTED-BIND-TYPE:x>>")
           for name in ("assigned", "assigned_record", "assigned_str", "assigned_list",
                        "assigned_bool", "assigned_float", "assigned_opt")},
    }),
])
def test_every_refused_site_is_named(emitted, reference, tmp_path, name, sites):
    """Programs the frontend accepts, the reference refuses, and the port
    emitted as a module with no marker. Each function is one such site: alone
    in a document the reference refuses it with the stated reason, and in the
    fixture the port names it in that function's block."""
    helpers = "".join(f"\nfn {body}" for body in _fixture_functions(name)
                      if sites[body.split("(", 1)[0]] is None)
    seen = []
    for fn_name, block, alone in _refused_sites(emitted, name, tmp_path):
        seen.append(fn_name)
        if sites[fn_name] is None:
            assert "<<UNSUPPORTED" not in block, fn_name
            continue
        reason, marker = sites[fn_name]
        assert marker in block, fn_name
        alone.write_text(alone.read_text(encoding="utf-8") + helpers, encoding="utf-8")
        with pytest.raises(reference.EmitError, match=reason):
            reference.emit(compile_files([str(alone)]))
    assert sorted(seen) == sorted(sites)


VOID_RETURN = """
fn guard(n: Int) {
  let r = 100 % n
}

fn run(n: Int) {
  return guard(n)
}

fn branch(n: Int, b: Bool) {
  if (b) { return guard(n) }
}
"""


def test_a_returned_call_with_no_result_is_kept(emitted, reference, tmp_path):
    """`return g()` in a function with no result (issue #4165): the reference
    wrote a bare `return` and left the call out, so `run(0)` returned where
    `guard(0)` traps. Both sides now emit the call, then `return`."""
    source = tmp_path / "void_return.rvl"
    source.write_text(VOID_RETURN, encoding="utf-8")
    ir = compile_files([str(source)])
    wat = reference.emit(ir)["functions"]
    assert emitted["emit_wasm_src"](ir) == wat
    block = wat.split("(func $fn.run ", 1)[1].split("\n\n", 1)[0]
    assert block.endswith("(local.get $p_n)\n      (call $fn.guard)\n    return)")


def test_a_returned_call_with_no_result_runs(reference, tmp_path):
    """The same module on wasmtime: `run(0)` traps as `guard(0)` does."""
    if shutil.which("wasmtime") is None:
        pytest.skip("wasmtime not installed")
    source = tmp_path / "void_return.rvl"
    source.write_text(VOID_RETURN, encoding="utf-8")
    module = tmp_path / "void_return.wat"
    module.write_text(reference.emit(compile_files([str(source)]))["functions"],
                      encoding="utf-8")

    def invoke(name, *args):
        return subprocess.run(
            ["wasmtime", "--invoke", name, str(module), *map(str, args)],
            capture_output=True, text=True, timeout=60)

    for name, args in (("guard", (0,)), ("run", (0,)), ("branch", (0, 1))):
        result = invoke(name, *args)
        assert result.returncode != 0 and "integer divide by zero" in result.stderr, name
    for name, args in (("guard", (7,)), ("run", (7,)), ("branch", (0, 0))):
        result = invoke(name, *args)
        assert result.returncode == 0, result.stderr


VOID_MATCH_HEAD = """
fn guard(n: Int) { let r = 100 % n }

fn other(n: Int) -> Int { return n + 1 }

fn label(n: Int) -> Str { return "a" }

fn value(n: Int) -> Int { return 100 % n }
"""
# Each body runs with `o` = Some(a) or None, and `n` = b. The third item is the
# calls that trap: a zero reaches `guard` (or `value`) only through that arm.
VOID_MATCH = {
    "returned": ("return match o { Some(v) => guard(v), None => guard(n) }",
                 {("some", 0, 1), ("none", 1, 0)}),
    "statement": ("match o { Some(v) => guard(v), None => guard(n) }",
                  {("some", 0, 1), ("none", 1, 0)}),
    "wildcard": ("return match o { Some(v) => guard(v), _ => guard(n) }",
                 {("some", 0, 1), ("none", 1, 0)}),
    "nested": ("return match o { Some(v) => match o { Some(w) => guard(w), None => guard(v) }, "
               "None => guard(n) }",
               {("some", 0, 1), ("none", 1, 0)}),
    "nested_valued": ("match o { Some(v) => match o { Some(w) => value(w), None => 1 }, "
                      "None => guard(n) }",
                      {("some", 0, 1), ("none", 1, 0)}),
    "void_first": ("return match o { Some(v) => guard(v), None => other(n) }",
                   {("some", 0, 1)}),
    "int_first": ("return match o { Some(v) => value(v), None => guard(n) }",
                  {("some", 0, 1), ("none", 1, 0)}),
    "str_first": ("match o { Some(v) => label(v), None => guard(n) }",
                  {("none", 1, 0)}),
    "deep_void": ("match o { Some(v) => other(v), None => match o { Some(w) => label(w), "
                  "None => guard(n) } }",
                  {("none", 1, 0)}),
}


def _void_match_ir(tmp_path, name):
    source = tmp_path / f"{name}.rvl"
    source.write_text(f"""{VOID_MATCH_HEAD}
fn site(n: Int, o: Opt[Int]) {{ {VOID_MATCH[name][0]} }}

fn some(a: Int, b: Int) {{ site(b, Some(a)) }}

fn none(a: Int, b: Int) {{ site(b, None) }}
""", encoding="utf-8")
    return compile_files([str(source)])


@pytest.mark.parametrize("name", sorted(VOID_MATCH))
def test_a_match_with_a_void_arm_is_byte_identical(emitted, reference, tmp_path, name):
    """A match nobody reads, with an arm that has no value: both sides emit a
    chain with no result, and the arm's call stays in the module."""
    ir = _void_match_ir(tmp_path, name)
    wat = reference.emit(ir)["functions"]
    assert emitted["emit_wasm_src"](ir) == wat
    site = wat.split("(func $fn.site ", 1)[1].split("\n\n", 1)[0]
    assert "(call $fn.guard)" in site and "(if (result" not in site


@pytest.mark.parametrize("name", sorted(VOID_MATCH))
def test_a_match_with_a_void_arm_runs(emitted, reference, tmp_path, name):
    """The modules of both sides on wasmtime: the chosen arm runs (a zero traps
    in it), the other arm does not, and the rest of the module still loads."""
    if shutil.which("wasmtime") is None:
        pytest.skip("wasmtime not installed")
    ir = _void_match_ir(tmp_path, name)
    traps = VOID_MATCH[name][1]
    for side, wat in (("reference", reference.emit(ir)["functions"]),
                      ("selfhost", emitted["emit_wasm_src"](ir))):
        module = tmp_path / f"{side}.wat"
        module.write_text(wat, encoding="utf-8")

        def invoke(fn, *args):
            return subprocess.run(
                ["wasmtime", "--invoke", fn, str(module), *map(str, args)],
                capture_output=True, text=True, timeout=60)

        result = invoke("other", 1)
        assert (result.returncode, result.stdout.strip()) == (0, "2"), result.stderr
        for call in (("some", 0, 1), ("some", 1, 0), ("none", 1, 0), ("none", 0, 1)):
            result = invoke(*call)
            if call in traps:
                assert result.returncode != 0, call
                assert "integer divide by zero" in result.stderr, call
            else:
                assert result.returncode == 0, (call, result.stderr)


def test_a_void_match_as_an_argument_is_named(emitted, reference, tmp_path):
    """Inline, not a corpus document: the self-host gate already refuses this
    program for the argument's type, and the reference frontend admits it."""
    source = tmp_path / "void_argument.rvl"
    source.write_text(VOID_MATCH_HEAD + """
fn argument(n: Int, o: Opt[Int]) -> Int {
  return other(match o { Some(v) => guard(v), None => guard(n) })
}
""", encoding="utf-8")
    ir = compile_files([str(source)])
    with pytest.raises(reference.EmitError,
                       match="match arm is void but the match result is 'Int'"):
        reference.emit(ir)
    block = emitted["emit_wasm_src"](ir).split("(func $fn.argument ", 1)[1]
    assert "<<UNSUPPORTED-VOID-ARM>>" in block


def test_a_for_over_a_call_with_no_result_is_named(emitted, reference):
    """`for (x of g())` with a result-less `g`: the reference refuses it, and
    the port walked the missing value as a list. It names the site and emits
    no loop."""
    ir = compile_files([str(ROOT / "tests" / "fixtures" / "emit_wasm_refusals"
                            / "for_over_void.rvl")])
    with pytest.raises(reference.EmitError, match="iterates a List, got None"):
        reference.emit(ir)
    got = emitted["emit_wasm_src"](ir)
    assert "<<UNSUPPORTED-FOR-ITERABLE>>" in got and "(loop" not in got


def test_a_nested_list_literal_is_inferred_once_a_level(emitted, reference, tmp_path):
    """An untyped list literal's type is inferred from its items. Inferring
    the first item twice doubled the work at every level of nesting."""
    depth = 12
    path = tmp_path / "nested.rvl"
    path.write_text("fn f(n: Int) -> Int {\n  let xs = " + "[" * depth + "n" + "]" * depth
                    + "\n  return xs.length()\n}\n", encoding="utf-8")
    ir = compile_files([str(path)])
    infer, calls = emitted["infer_val_ty"], []

    def counted(*args):
        calls.append(1)
        return infer(*args)

    emitted["infer_val_ty"] = counted
    try:
        got = emitted["emit_wasm_src"](ir)
    finally:
        emitted["infer_val_ty"] = infer
    assert got == reference.emit(ir)["functions"]
    assert len(calls) <= 3 * depth


def test_a_document_with_nothing_to_lower_is_named(emitted, reference):
    """A service declaration and no component: the reference refuses the
    document; the port answered with an empty module."""
    ir = compile_files([str(ROOT / "tests" / "fixtures" / "emit_wasm_refusals"
                            / "no_components.rvl")])
    with pytest.raises(reference.EmitError, match="IR document has no components"):
        reference.emit(ir)
    assert emitted["emit_wasm_src"](ir) == "<<UNSUPPORTED-EMPTY-DOCUMENT>>\n"


@pytest.mark.parametrize("source, param, ty, reason, marker", [
    ("type R = { n: Int }\nfn f(r: R) -> Int { return r.n }", 0, "Result[Int, Str]",
     "field access on non-record type 'Result\\[Int, Str\\]'",
     "<<UNSUPPORTED-FIELD:Result[Int, Str].n>>"),
    ("fn f(xs: List[Int], x: Int) -> Int { return xs.indexOf(x) }", 1, "Int32",
     "indexOf needle is 'Int32' but the List carries 'Int'",
     "<<UNSUPPORTED-BUILTIN:indexOf>>"),
    ("fn f(a: Str, b: Str) -> Bool { return a < b }", 1, "Int",
     "relational operator '<' is only lowerable", "<<UNSUPPORTED-RELATIONAL:Str:Int>>"),
])
def test_an_ill_typed_document_is_still_named(emitted, reference, tmp_path, source,
                                              param, ty, reason, marker):
    """The frontend refuses each of these since issue #4161, so no source
    reaches the emitters with one. The document is the well-typed program with
    one parameter retyped, and both emitters still refuse it by name."""
    path = tmp_path / "typed.rvl"
    path.write_text(source, encoding="utf-8")
    ir = compile_files([str(path)])
    ir["functions"][0]["params"][param]["type"] = ty
    with pytest.raises(reference.EmitError, match=reason):
        reference.emit(ir)
    assert marker in emitted["emit_wasm_src"](ir)


def test_an_inferred_total_division_is_named(emitted, reference, tmp_path):
    """A total division form at a site where the reference would have to infer
    its type is refused there, as the arithmetic forms are; the port names it."""
    path = tmp_path / "inferred.rvl"
    path.write_text("fn f(a: Int, b: Int) -> Int { let r = a.checked_div_trunc(b); return 1 }")
    ir = compile_files([str(path)])
    with pytest.raises(reference.EmitError,
                       match="unsupported builtin method 'checked_div_trunc'"):
        reference.emit(ir)
    assert "<<UNSUPPORTED-BUILTIN-TYPE:checked_div_trunc>>" in emitted["emit_wasm_src"](ir)


FN_NAMED_MEMORY = ROOT / "tests" / "fixtures" / "emit_wasm_refusals" / "fn_named_memory.rvl"


def test_a_fn_named_memory_is_refused_by_name_on_both_sides(emitted, reference):
    """Issue #1756: a `fn` is exported under its own name and the functions
    module exports its `memory`, so a `fn memory` would export one name twice.
    The reference refuses it by name; the port must not answer it with a module
    that does not validate, so it names the refusal too."""
    ir = compile_files([str(FN_NAMED_MEMORY)])
    with pytest.raises(reference.EmitError, match="fn `memory` would export wasm name 'memory'"):
        reference.emit(ir)
    assert emitted["emit_wasm_src"](ir) == "<<UNSUPPORTED-EXPORT:memory>>\n"


STREAM_130 = ROOT / "backends" / "go" / "testdata" / "stream_130.rvl"


def test_a_stream_document_the_reference_refuses_is_refused_by_name_here_too(
    emitted, reference,
):
    """item 130 §4.6 / issue #81: the port must not answer where the reference refuses.

    `backends/go/testdata/stream_130.rvl` is six stream components. This tier
    REFUSES it BY NAME -- a subscription suspends a fiber and this tier awaits
    only `Job.run(name)` -- and the refusal names the component it stopped on.
    The port answered the same document with a 376-byte module: a valid, empty
    WAT module for a program this tier does not accept.

    That is the sharpest form of the defect, because what the port dropped was
    ITSELF A REFUSAL. A wrong lowering is visible; a tier limit the reference
    states and its port does not is silence, and silence is the one direction
    this design is meant to make impossible. Each component is now named.
    """
    ir = compile_files([str(STREAM_130)])
    names = [component["name"] for component in ir["components"]]
    assert names == ["Consumer", "Parked", "Fanin", "Windowed", "Iterate", "Chain"]
    with pytest.raises(reference.EmitError) as exc:
        reference.emit(ir)
    assert "Consumer" in str(exc.value), (
        "the reference names what it refuses: this case no longer exercises it"
    )
    got = emitted["emit_wasm_src"](ir)
    assert [line.strip() for line in got.splitlines() if "<<" in line] == [
        f";; <<UNSUPPORTED-COMPONENT:{name}>>" for name in names
    ], "one marker per components entry, in document order"


def test_the_component_marker_is_text_only_the_port_emits(emitted, reference,
                                                          tmp_path):
    """The boundary witness for the marker, on a document the reference EMITS.

    `emit_wasm_src` is this port's whole answer for a document -- it is what
    `compile_to(source, "wasm")` returns -- while the reference answers with a
    `{module: wat}` map that carries a SEPARATE module per component. Here the
    reference emits both `functions` and `C`; the port emits the functions
    module and has nothing of `C`, so the marker is the only place the absence
    is stated. `<<UNSUPPORTED-COMPONENT:C>>` appears nowhere in the reference's
    answer, which is what makes this a witness rather than a coincidence
    (item 1136).
    """
    path = tmp_path / "mixed.rvl"
    path.write_text("fn f() -> Int { return 1 }\n"
                    "service S { fn g() -> Int }\n"
                    "component C provides s: S { provide s { fn g() = 1 } }\n")
    ir = compile_files([str(path)])
    modules = reference.emit(ir)
    assert set(modules) == {"functions", "C"}
    want, got = "\n".join(modules.values()), emitted["emit_wasm_src"](ir)
    assert_boundary_witness(want, got, ';; component C',
                            "<<UNSUPPORTED-COMPONENT:C>>")


UI_TRANSACTION_UNIT = (
    ROOT / "tests" / "fixtures" / "emit_wasm_refusals" / "ui_transaction_unit.rvl")


def test_a_ui_transaction_unit_is_refused_by_name_on_both_sides(emitted, reference):
    """issue #1979 / #1369 item 3: a UI transaction unit has no representation
    on this tier, and BOTH sides have to say so.

    The frontend groups a computer-use provider's crossings into per-method
    transaction units (item 522), so `desk.act` is one. This tier has no
    per-transaction scope: the only thing it can drain at a boundary is
    component-instance state, and it drains that at SESSION granularity through
    `deactivate`, never at the unit the frontend computed. The reference states
    that by name and points at a hosted backend; the port answers the same
    document with its `functions` module and a named unsupported-component
    marker, so neither side drops it silently.

    Why the case lives in `emit_wasm_refusals/` rather than `CORPUS`: a document
    the reference REFUSES has no bytes for the byte-agreement oracle to agree
    with, so no corpus entry can reach this path at all.
    """
    ir = compile_files([str(UI_TRANSACTION_UNIT)])
    with pytest.raises(reference.EmitError) as exc:
        reference.emit(ir)
    assert "desk.act" in str(exc.value), (
        "the reference names the unit: this case no longer exercises it"
    )
    assert "UI transaction unit" in str(exc.value)
    assert "#1369 item 3" in str(exc.value) and "#1979" in str(exc.value)
    got = emitted["emit_wasm_src"](ir)
    assert [line.strip() for line in got.splitlines() if "<<" in line] == [
        ";; <<UNSUPPORTED-COMPONENT:Agent>>",
    ], "the port names what it cannot lower rather than answering with a module"


TRUE_DIVISION = ROOT / "tests" / "fixtures" / "wasm_true_division_port_gap.rvl"


def test_true_division_and_float_interpolation_are_byte_identical(emitted, reference):
    """The original #3425 witness now belongs to the byte oracle."""
    ir = compile_files([str(TRUE_DIVISION)])
    want = reference.emit(ir)["functions"]
    got = emitted["emit_wasm_src"](ir)
    assert got == want
    assert "(f64.div)" in got
    assert "(i64.div_s" not in got
    assert "(call $f64_to_str)" in got
    assert "<<" not in got
    remainder = compile_source("fn rem(a: Int, b: Int) -> Int { return a % b }")
    assert "(i64.rem_s)" in emitted["emit_wasm_src"](remainder)


def test_int_only_template_does_not_pull_float_helpers(emitted, reference):
    ir = compile_source('fn f(x: Int) -> Str { return `n=${x}!` }')
    got = emitted["emit_wasm_src"](ir)
    assert got == reference.emit(ir)["functions"]
    assert "(func $str_concat3" in got
    assert "$f64_to_str" not in got
    assert "$f64_mod" not in got


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_float_literal_is_named(emitted, reference, value):
    # The source checker excludes these values, but callers can hand IR
    # directly to either emitter. Keep the reference's rejection explicit.
    ir = compile_source("fn f() -> Float { return 1.0 }")
    ir["functions"][0]["body"][0]["expr"]["value"] = value
    with pytest.raises(reference.EmitError, match="non-finite Float literal"):
        reference.emit(ir)
    assert "<<UNSUPPORTED-FLOAT-LITERAL>>" in emitted["emit_wasm_src"](ir)


def test_bool_interpolation_remains_a_named_refusal(emitted, reference):
    ir = compile_files([str(ROOT / "tests" / "fixtures" / "emit_wasm_refusals" / "bool_interpolation.rvl")])
    with pytest.raises(reference.EmitError, match="template interpolates"):
        reference.emit(ir)
    assert "<<UNSUPPORTED-INTERP:Bool>>" in emitted["emit_wasm_src"](ir)


def test_empty_template_without_a_pooled_empty_string_is_named(emitted, reference):
    ir = compile_files([str(ROOT / "tests" / "fixtures" / "emit_wasm_refusals" / "empty_template.rvl")])
    with pytest.raises(reference.EmitError, match="was not pooled"):
        reference.emit(ir)
    assert "<<UNSUPPORTED-INTERP:unpooled-empty>>" in emitted["emit_wasm_src"](ir)


@pytest.mark.parametrize("rel", ["float_format.rvl", "../wasm_true_division_port_gap.rvl"])
def test_float_formatting_executes_on_wasmtime(emitted, reference, rel):
    """Check actual string bytes and the reference's documented trap fence."""
    import math

    wasmtime = pytest.importorskip("wasmtime")
    ir = compile_files([str(CORPUS_DIR / rel)])
    for wat in (reference.emit(ir)["functions"], emitted["emit_wasm_src"](ir)):
        engine = wasmtime.Engine()
        store = wasmtime.Store(engine)
        instance = wasmtime.Instance(store, wasmtime.Module(engine, wat), [])
        exports = instance.exports(store)
        memory = exports["memory"]

        def call(name, *args):
            ptr = exports[name](store, *args)
            size = int.from_bytes(memory.read(store, ptr, ptr + 4), "little")
            return memory.read(store, ptr + 4, ptr + 4 + size).decode("utf-8")

        if rel == "float_format.rvl":
            for value, expected in [
                (0.0, "0"), (-0.0, "0"), (42.0, "42"), (-42.0, "-42"),
                (float(2**62), str(2**62)), (math.nan, "NaN"),
                (math.inf, "Infinity"), (-math.inf, "-Infinity"),
            ]:
                assert call("render", value) == expected
                assert call("single", value) == expected
                assert call("prefixed", value) == "x=" + expected
            assert call("mixed", 3.0, -4) == "sample:3/-4"
            assert call("long", 2.0) == "a2b2c2d2e2f"
            assert call("utf8", 42.0) == "θ=42 µs 🌡"
            assert call("nested", 8.0) == "v=8"
            assert call("mod_format", 7.0, 2.0) == "r=1!"
            assert call("same_arity", 5.0) == "[5]"
            assert call("blank") == call("empty_template") == ""
            assert call("text_only") == "sample"
            assert call("unicode_literal") == "é"
            for value in (3.5, -0.125, float(2**63), -float(2**63)):
                for name in ("render", "single", "prefixed"):
                    with pytest.raises(wasmtime.Trap):
                        call(name, value)
        else:
            assert call("half", 8, 2) == "4"
            assert call("half", 7, 0) == "Infinity"
            assert call("half", 0, 0) == "NaN"
            with pytest.raises(wasmtime.Trap):
                call("half", 7, 2)


@pytest.mark.parametrize("source, reason", [
    ("fn f(x: Map[Str, Int]) -> Map[Str, Int] { return x }", "Map"),
])
def test_reference_abi_refusals(reference, tmp_path, source, reason):
    path = tmp_path / "abi.rvl"
    path.write_text(source)
    with pytest.raises(reference.EmitError, match=reason):
        reference.emit(compile_files([str(path)]))


@pytest.mark.parametrize("body, where", [
    ("fn g(s: Str) -> Str { return peek(s) }", "g: "),
    ("fn g(s: Str) -> Str { let x = peek(s); return x }", ""),
], ids=["call-position", "let-initializer"])
def test_reference_refuses_a_bodyless_extern_by_name(reference, tmp_path, body, where):
    """A DECLARED extern with no `@wasm` body is refused by NAME, stating the
    tiers that do carry one.

    This tier used to answer `callee 'peek' is not a lowerable function`, which
    is the sentence it also gives for a MISSPELLED callee, so a portability limit
    and a typo were indistinguishable. The other five emitters have always said
    "extern `X` has no @<tier> body - not portable to this backend (available:
    ...)"; wasm says it too (item 459 F6).

    Both entry points are driven because they refuse independently: a call in
    expression position goes through `_call_expr` (which prefixes the function it
    is in), a call inferring a `let`'s type goes through `_call_type` (which has
    no such context). Fixing only one leaves the misleading message on the other.

    This is a REFERENCE refusal, the same shape as `test_reference_abi_refusals`
    above, and it cannot be a CORPUS document: the corpus is documents the
    reference EMITS and holds byte-identical against the port, while every input
    reaching this arm raises. That is why the arm is carried in
    tests/fixtures/selfhost_uncovered_lines/, and this test is what keeps it
    honest in the meantime."""
    path = tmp_path / "bodyless.rvl"
    path.write_text("extern pure fn peek(p: Str) -> Str = @py { return p }\n" + body)
    ir = compile_files([str(path)])
    with pytest.raises(reference.EmitError) as exc:
        reference.emit(ir)
    message = str(exc.value)
    assert message.startswith(f"{where}extern `peek` has no @wasm body"), message
    assert "not portable to this backend" in message
    assert "(available: py)" in message
    assert "not a lowerable function" not in message


def test_an_uncalled_bodyless_extern_still_emits(reference, tmp_path):
    """The boundary of the refusal above, so it is not read as wider than it is.

    rust, go and java refuse a bodyless extern at the DECLARATION loop, whether
    or not it is called. wasm refuses at the CALL, and this change did not move
    that: a document that merely declares a py-only extern and never calls it
    still emits, and names the extern in the `unsupported on this tier` comment.
    Widening wasm to the declaration-loop shape would refuse documents that
    emit today, which is a separate decision from stating the message better."""
    path = tmp_path / "uncalled.rvl"
    path.write_text("extern pure fn peek(p: Str) -> Str = @py { return p }\n"
                    "fn g(s: Str) -> Str { return s }\n")
    wat = reference.emit(compile_files([str(path)]))["functions"]
    assert "unsupported on this tier: externs peek (no @wasm body)" in wat
