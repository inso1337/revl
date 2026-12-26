"""The self-hosted ADMISSION GATE slice (selfhost/lower.rvl), compiled by revl,
emitted through the python backend, executed, and cross-checked against the
reference lowering gate (src/revl/lower.py's `check_and_lower` / `_link`, driven
through `compile_source`) on the admission VERDICT.

This is the fourth self-host differential oracle, in the exact shape of
tests/test_selfhost_{lexer,parser,checker}.py: two independent implementations
of one admission algebra — lower a checked program to the IR and enforce the
cordis guarantees over it — are forced to agree on every input. Neither is the
spec; a disagreement is a real defect in one of them.

The gate answers one question: admit, or refuse and name the guarantee. So the
oracle compares the VERDICT:
  * accepted input -> both admit (reference raises nothing; selfhost returns "");
  * refused input  -> both refuse with the SAME guarantee tag
    (G1 | G2 | G3 | G4 | A1 | PRELUDE) AND, where the tag is one this slice
    spells fully, the SAME message text.

Slice 3 extends the check-parity for the non-spawn program surface with three
more surfaces from lower.py, cross-checked here alongside slices 1+2:
  * G1 bare-value resolution — an undeclared bare `Var` used as a value inside a
    provide-method body (not only call/access heads), matching lower.py's
    `_lower_component_pure_expr`/`ExprVar` `_plain_body` refusal.
  * A1 first-class async value (`passed_async`) — an async extern/colored fn
    referenced as a VALUE in a provide method (any method, sync or async).
  * A1 setup/activation async-reach — a setup body that reaches an async
    callable (by call or value), matching `_async_reached_outside_provide`.
  * the realm PRELUDE rule — an `isolate`/`intercept` placed after an effect/
    emit/await/provide is refused (lower.py `_lower_component`'s `action_seen`).

Slice 5b adds the spawn/instance dimension (lower.py's `_check_spawn_*`),
cross-checked here alongside every earlier slice. All three surfaces reduce to
the same emission-capability machinery G4 runs, so they classify G4:
  * capability attenuation (item 66) — an activation-body spawn may only grant a
    child capabilities its spawner holds (`_check_spawn_attenuation`).
  * G4/G6 spawn-emission bounds (decision 8) — a provide-method spawn may not
    exceed the method's declared emission bound (`_check_spawn_emission_bounds`).
  * an unmarked emission reached through a spawn handle (`_instance_get_call`).
Spawn targets are runtime TEMPLATES, excluded from the static G2/G3 composition
(decision 5/6) — so two workers providing one key compose when both are spawned.

The slice mirrors three guarantees, in the reference's own checking order
(per-component G4 then A1 during lowering, then G2 at link):
  * G4 (capability containment) — a plain-declared provider that reaches an
    emission; an `emission[caps]` provider that emits outside its scope; an
    unmarked required-service emission call.
  * A1 (item 117) — a sync provide method that reaches an async callable (an
    async extern or a transitively-colored fn) or an async service operation.
  * G2 (provision disjointness) — two components providing one key (shared
    realm).

Item 186 (bounded pieces) adds the last two single-source surfaces:
  * multi-realm routing VALIDATION (item 162) — `isolate <key> in realms(...)
    [strategy(...)]` was parsed-but-unvalidated. Its component-level refusals
    (prelude placement, a routed provision, an undeclared target, a key both
    pinned and routed, a key routed twice, an unknown strategy) and the
    link-time per-realm provider check now cross-check; the four
    routing-specific ones carry the "ROUTE" tag, its prelude case is PRELUDE and
    its undeclared target is the shared G1 diagnostic.
  * the async-coloring approximation — callee collection and leak-reach now stop
    at a nested COERCED arrow (`stop_async_arrows`). Reaching it needs an
    async-typed but UNCALLED parameter (else rule 2 colors the callee and masks
    the difference), which no fixture had; the corpus and
    `test_nested_coerced_arrows_agree` now cover both sides of every switch.

Corpus discipline (as in the checker oracle): every rejected program is one
whose ONLY reference refusal is inside this slice — a T1/G1/G3/parse refusal
would be out of slice on the selfhost side, so those are excluded and the test
asserts, per case, that the reference's refusal classifies into {G2, G4, A1}.
"""

import contextlib
import importlib.util
import random
import re
import signal
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_APPEND2640 = (ROOT / "tests" / "fixtures" / "g4_method_append_inverse.rvl").read_text(
    encoding="utf-8")


def _append2640_assignment_presence() -> str:
    return _APPEND2640.replace(
        "let known = store.get(id) != None",
        "var known = false\n      known = store.get(id) != None")


def _append2640_reassigned_key() -> str:
    source = _APPEND2640.replace(
        "let known = store.get(id) != None",
        "var key = id\n"
        "      let known = store.get(key) != None\n"
        "      key = \"other\"")
    source = source.replace("store.insert(id, (store.get(id) ?? []).push(msg))",
                            "store.insert(key, (store.get(key) ?? []).push(msg))")
    source = source.replace("store.insert(id, drop_last(store.get(id) ?? []))",
                            "store.insert(key, drop_last(store.get(key) ?? []))")
    return source.replace("store.remove(id)", "store.remove(key)")


def _cfg_owner_summary(ns, source: str) -> list[tuple[str, list[str]]]:
    tokens = ns["lex_src"](source)
    owners = ns["cfg_owners_walk"](tokens, 0,
                                    {"comps": [], "exts": []})
    return [(owner["owner"], [field["fname"] for field in owner["flds"]])
            for owner in owners["comps"]]


def test_cfg_scan_keeps_a_component_after_a_service_header_without_a_body(ns):
    # This malformed header is rejected before config checks in the full
    # pipeline. Exercise the scanner directly: p_service's recovery cursor is
    # i + 2, where this same-line component begins.
    source = ("service Broken component Later { "
              "config { handler: (Str) -> Str } }")
    assert _cfg_owner_summary(ns, source) == [
        ("component `Later`", ["handler"])]


def test_cfg_scan_uses_the_expected_body_cursor_for_a_multiline_fn(ns):
    source = ("fn identity(\n  value: Int\n) -> Int =\n  value\n"
              "component Later { config { handler: (Str) -> Str } }")
    tokens = ns["lex_src"](source)
    equals = next(i for i, token in enumerate(tokens) if token["text"] == "=")
    assert ns["cfg_fn_end"](tokens, 0) == equals
    assert _cfg_owner_summary(ns, source) == [
        ("component `Later`", ["handler"])]


sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from _compiled_ir import compiled_ir  # noqa: E402
from revl.errors import RevlError, RevlErrors  # noqa: E402


# ---------------------------------------------------------------- harness

def _exec_emitted() -> dict:
    ir = compiled_ir(ROOT / "selfhost" / "lower.rvl")
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_lower", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_lower.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def ns():
    return _exec_emitted()


@pytest.fixture(scope="module")
def admit(ns):
    """The gate's verdict: "" to admit, else "<tag>|<message>"."""
    return ns["admit_src"]


@pytest.fixture(scope="module")
def admit_tag(ns):
    """The coarse verdict: "" | "G1" | "G2" | "G3" | "G4" | "A1" | "PRELUDE"
    | "BAD"."""
    return ns["admit_tag"]


@pytest.fixture(scope="module")
def admit_all(ns):
    """Item 419c: the WHOLE collected sink, newline-joined "<line>|<tag>|<msg>"
    in pipeline order — the test-only twin of the reference's `RevlErrors`
    carrier. `admit_src` returns only its minimum by `(line, seq)`."""
    return ns["admit_all"]


def test_selfhosted_lower_in_file_tests_pass(ns):
    """The .rvl file's own `test` blocks run under the python backend."""
    tests = ns.get("REVL_TESTS")
    assert tests and len(tests) >= 12, \
        "expected the file's test blocks in REVL_TESTS"
    for entry in tests:
        fn = entry[-1] if isinstance(entry, tuple) else entry
        fn()


# ------------------------------------------------- reference classifier

def _classify(e: RevlError) -> str:
    """The reference refusal rendered in the gate's guarantee vocabulary. A
    RevlError.code is authoritative for A1/G4 (the checks that set one); G2 in
    `_link` sets no code, so its message marker is used. The TYPE-LAYER tail
    (docs/design/457 §4.3, item 429) names the type checker's refusals
    (T1/T2/G1/G6/A6/HOST-METHOD and the code-less `TYPE` remainder) so the
    census can see the measured false-admit gap; see the block at the end of
    this function. Anything still unrecognised is OUT-OF-SLICE."""
    if e.code in ("G4", "A1"):
        return e.code
    # issue #3439: a type written on an acquisition binding that does not name
    # what the acquisition makes. The gate spells every sentence byte for byte
    # (`ea_verdict` in selfhost/lower.rvl), so the code is a claim of agreement.
    if e.code == "EFFECT_ANNOTATION":
        return e.code
    m = e.message
    # ---- issues #2224, #2275, #2309, #2334: folded names ------------------
    # Two component names, or two service names, that differ only in letter
    # case or underscores, in one program or against a running one. The gate
    # spells every one of these sentences byte for byte (issue #2351,
    # selfhost/lower.rvl's name-fold section), so the marker is a claim of
    # agreement.
    if (" differ only in letter case or underscores, and both reduce to `"
            in m and (m.startswith("component `") or m.startswith("service `"))):
        return "FOLD"
    # ---- item 512 slice 3: model placement, the DECLARATION half ------------
    # `selfhost/lower.rvl`'s model-placement section decides `model role` and
    # `route model` and tags every refusal "MODEL". First in this function, and
    # not because it is important: two of its messages are substrings of the
    # ROUTE family's ("`<x>` is routed twice in <C>"), so a later arm would
    # answer ROUTE for a refusal the gate spells MODEL and turn an agreement
    # into a tag-mismatch.
    #
    # The markers are POSITIVE, the extern-declaration discipline further down:
    # each is a substring the gate now spells byte for byte. That is what keeps
    # the item-514 VALUE side OUT — its messages all open "a `<origin>` value
    # reaches the model crossing", the gate has no flow walk to decide one
    # with, and two of them end in the same "may not leave the device
    # (G-MODEL-PLACE)" tail the declaration refusal ends in. Naming those here
    # would claim an agreement that does not exist, and would report a
    # no-objection the gate is entitled to as a bypass.
    if " value reaches the model crossing " not in m and (
            m.startswith("unknown residence `")
            # item 516 slice 4 wrote a SECOND "unknown origin class `"
            # sentence, for a council member's `reads` clause, and the marker
            # here was an opening with nothing after it. The council one names
            # the council, which is the phrase that fixes the rule; this is
            # the same shaping the block below applies to every marker it
            # shares an opening with.
            or (m.startswith("unknown origin class `")
                and " of model council `" not in m)
            or (m.startswith("model role `")
                and " is declared twice (first on line " in m)
            or (m.startswith("action `") and " is routed twice in " in m)
            or " is routed twice in `route model on " in m
            or " origin to model role `" in m
            # item 516 slice 2: the same arm naming a `model council`. It is a
            # MODEL refusal and not a COUNCIL one because what it refuses is a
            # `route model` arm, which is item 512's surface; the council is
            # only what the arm names. The gate spells both sentences - the
            # `secret` one and the one naming the off-device MEMBER - byte for
            # byte in its model-placement section. The item-514 value side
            # spells "model council" too, and the guard at the head of this
            # condition is what keeps it out.
            or " origin to model council `" in m
            or m.endswith(") names no declared model role")
            or (m.startswith("`route model on ")
                and (m.endswith(" names no role")
                     or " names no action of " in m))
            # ---- item 515: the device profile and the candidate set --------
            # Seven more sentences the gate now spells byte for byte, added on
            # the same terms as every marker above: a marker here is a CLAIM
            # of byte agreement, so only a ported refusal gets one.
            or m.startswith("unknown device class `")
            or (m.startswith("model role `") and " declares `memory " in m)
            or m.endswith(") places the origin on any available role")
            or " appears twice among the candidates for `" in m
            or (m.startswith("model council `") and " is one of " in m
                and " candidates for `" in m)
            or (m.startswith("the candidates for `")
                and " do not agree on residence: " in m)
            or m.endswith(" declare no device profile, so the candidate set "
                          "cannot be ordered")
            # ---- item 519: the reach fold ----------------------------------
            # Both edge kinds (a role the `route model` block names, and the
            # role a crossing is placed on, issue #1193 slice 2) end in this
            # one sentence. The gate folds the role's reach against the held
            # set its spawn attenuation already builds, and spells the refusal
            # byte for byte, the unscoped-emission rendering of issue #1451
            # included.
            or m.endswith(" a model may not reach past the component that "
                          "consults it (G-MODEL-PLACE)")):
        return "MODEL"
    # ---- item 516: the model COUNCIL declaration ---------------------------
    # `selfhost/lower.rvl`'s model-council section decides `model council` and
    # tags every refusal "COUNCIL", a separate family from MODEL above: two
    # constructs, two reference modules (`revl.model_route` and
    # `revl.model_council`), so a consumer reading the wire learns which one was
    # refused. The two tags do NOT stand for one code: issue #1190 split the
    # council's refusals across `G-COUNCIL-SPLIT` and `G-MODEL-PLACE` without
    # moving the tag, so `SELFHOST_TAG_CODES` maps `COUNCIL` to both and the
    # SENTENCE is what says which of them a refusal is evidence for
    # (`docs/design/557-council-disagreement.md` section 3). This function does
    # not care: it answers the FAMILY, and every marker below is a substring the
    # gate spells byte for byte either way.
    #
    # Beside MODEL and not merged into it because two of these sentences share a
    # marker with it if either is written loosely: "model role `" opens MODEL's
    # declared-twice refusal and appears mid-sentence in two council ones, and
    # both families end a sentence in "model role `<name>`". Each marker below
    # is therefore SHAPED — an opening plus the phrase that fixes the rule — and
    # POSITIVE, a substring the gate spells byte for byte.
    #
    # That is what keeps the slices this gate does NOT decide out. Slice 2's
    # BINDING is decided, but under MODEL above, because what it refuses is a
    # `route model` arm; nothing about it belongs in this block. What is left
    # out is item 514's ceiling on a council-placed VALUE and item 517's record
    # of what the members answered, both of which read a flow position the gate
    # has no walk for; naming their sentences here would claim an agreement
    # that does not exist and would report a no-objection the gate is entitled
    # to as a bypass.
    if ((m.startswith("model council `")
         and (" is declared twice (first on line " in m
              or " has the name of the model role declared on line " in m
              or m.endswith(" declares no `proposer`")
              or m.endswith(" declares no `aggregate` rule")
              or " declares two `aggregate` rules (`" in m
              or m.endswith(" member") or m.endswith(" members")))
            or (" in model council `" in m
                and (m.startswith("unknown council function `")
                     or m.startswith("unknown aggregation rule `")
                     or m.startswith("unknown quorum basis `")
                     or m.startswith("unknown tie outcome `")
                     or (m.startswith("`aggregate ")
                         and (m.endswith(
                                  " resolves disagreement toward one member's"
                                  " answer")
                              or m.endswith(", which declares no `adversary`")))
                     or (m.startswith("`quorum ") and m.endswith(
                         " counts the rule's floor over the members that"
                         " answered"))
                     or (m.startswith("`on_tie ") and m.endswith(
                         " admits when the members disagree"))))
            or (m.startswith("council function `")
                and " is declared twice in model council `" in m)
            or (m.startswith("member `") and " of model council `" in m
                and m.endswith("`, which is not declared"))
            or (m.startswith("members `") and " of model council `" in m
                and " are both placed on model role `" in m)
            # ---- item 516 slice 4: the per-member input ---------------------
            # A member's `reads <origin>` clause. Four of the five sentences
            # open "member `" and name the council, and the phrase that fixes
            # the rule is the clause itself; the fifth is the origin
            # vocabulary, whose opening the MODEL block above shares and whose
            # marker is shaped there for exactly that reason.
            #
            # The off-device one is in here rather than in MODEL although the
            # reference files it under item 512's code: this function answers
            # the FAMILY, and what it refuses is a clause inside the council
            # braces, decided by `revl.model_council`. `SELFHOST_TAG_CODES`
            # already maps `COUNCIL` to both codes.
            or (m.startswith("member `") and " of model council `" in m
                and " is declared `reads " in m)
            or (m.startswith("member `") and " of model council `" in m
                and "` reads `" in m and m.endswith("` twice"))
            or (m.startswith("unknown origin class `")
                and " in member `" in m and " of model council `" in m)):
        return "COUNCIL"
    if "provision conflict" in m and "(G2)" in m:
        return "G2"
    # item 186, the replacement wave: the unmet-consumer refusal of
    # `admission._admit_provision_withdrawal`. It DOES set `code="G2"`, but the
    # code arm above is deliberately limited to G4/A1, so the marker classifies
    # it like every other G2 in this file.
    if "withdraws the running provider of" in m:
        return "G2"
    # item 186, the replacement wave part 2: the state hand-off drift of
    # `admission._admit_handoff_replacement` (item 53). Code-less, and the
    # phrase "differs from the running manifest" is what routes it through
    # `diagnostics.classify` to the same (G2, "admission") bucket every other
    # admission rejection carries, so it classifies G2 here too. The marker is
    # the hand-off HALF of that phrase and not the phrase itself: the §5 SERVICE
    # drift of `_admit_service_replacement` spells it as well and the gate has
    # no phase for that one, so naming it here would claim an agreement that
    # does not exist.
    if "state hand-off on `" in m:
        return "G2"
    # issue #1728: an unbound realm placeholder, refused before lowering by
    # `realm_placeholders.bind` with code G2, and spelled byte for byte by the
    # gate's `realm_placeholder_scan`.
    if m.startswith("realm placeholder `?") and " is not bound: the operator binds it" in m:
        return "G2"
    # G3 (dependency-cycle / self-provision) and G1 (undeclared access) set no
    # code, so their message markers classify them. G3's two shapes both end
    # "(G3)"; G1 is the reference's postfix/var head-resolution refusal.
    if "(G3)" in m:
        return "G3"
    # The realm PRELUDE rule (an `isolate`/`intercept` after an effect/emit/
    # await/provide) sets no code either; its message is unambiguous. Slice 3
    # mirrors it, so it is an in-slice tag rather than OUT.
    if "must precede every effect, emit, await, and provide statement" in m:
        return "PRELUDE"
    # ---- slice 4 -----------------------------------------------------------
    # `intercept` metadata validation (target must be a required key, no double
    # interception): the undeclared case reuses the "is not a declared
    # requirement of" G1 diagnostic below; the provision and double-intercept
    # cases carry their own text but are the same declared-wiring (G1) family.
    if "applies to required keys only" in m or "is intercepted twice in" in m:
        return "G1"
    # `await` outside a component body, and the services-2.0 async signature
    # parity mismatch — both async-color (A1) surfaces, neither carrying an
    # explicit `(A1)` marker or `code`.
    if "`await` is only allowed in a component body" in m:
        return "A1"
    if "declares it async" in m or "declares it not async" in m:
        return "A1"
    if "is not a declared requirement of" in m:
        return "G1"
    # ---- slice 6 (final): code-less spawn-form + handoff + isolate refusals ---
    # None of these carry an `e.code`; the gate tags them so the oracle compares
    # tag AND message. Spawn-form (bind-to-a-handle, unknown target) -> "SPAWN";
    # handoff target/uniqueness -> "HANDOFF"; isolate target/uniqueness -> "G1"
    # (the declared-wiring family, as `intercept` is). The handoff/isolate PRELUDE
    # cases reuse the "must precede …" wording already classified PRELUDE above.
    if "names an unknown component" in m or "must be bound to a handle" in m:
        return "SPAWN"
    if ("is not a declared provision of" in m
            or "declares more than one `handoff`" in m):
        return "HANDOFF"
    if ("is not a declared requirement or provision of" in m
            or "is isolated twice in" in m):
        return "G1"
    # ---- item 186: multi-realm routing validation (item 162) ---------------
    # `isolate … in realms(...)` — the four routing-specific component refusals
    # (lower.py's `RouteStmt` branch) plus the link-time per-realm provider
    # check. All code-less; the gate tags them "ROUTE" so the oracle compares
    # tag AND message. Two of the branch's refusals are NOT here on purpose:
    # its prelude case reuses the "must precede …" wording (PRELUDE above) and
    # its undeclared-target case IS the shared "is not a declared requirement
    # of" G1 diagnostic (above).
    if ("routes a *required* key" in m
            or "is already isolated to a single realm in" in m
            or "is routed twice in" in m
            or "unknown routing strategy" in m
            or "multi-realm bind of" in m):
        return "ROUTE"
    # ---- item 350: the environment contract -------------------------------
    # `_link`'s at-most-one-`boot`-component refusal. Code-less; the gate tags it
    # "BOOT" so the oracle compares tag AND message.
    if "at most one `boot` component" in m:
        return "BOOT"
    if ("declared plain, but this implementation reaches" in m
            or "must be marked `emit`" in m
            or "emits through" in m):
        return "G4"
    if "(A1)" in m:
        return "A1"
    # ---- item 391 / issue #106: extern declarations and inverse slots -------
    # `_lower_externs`'s declaration-line class rules plus `_check_extern_undo`'s
    # slot judgment (`undo`/`compensate`). Both surfaces are code-less in the
    # reference, so before this slice every one of them fell through to "OUT:"
    # and parked in `no-objection-out-of-slice` — the bucket `--check` cannot
    # see. The gate now mirrors them itself (selfhost/lower.rvl's explicit
    # extern section), so naming them here is what turns a parked divergence
    # into a measured agreement.
    #
    # The markers are POSITIVE: each is a substring the gate now spells
    # byte-for-byte. That deliberately excludes the shapes still left out of the
    # gate — `_check_witnessed_inverse`'s "witnessed extern … must declare
    # `undo`" (code G5/G4, a real refusal the gate is silent on) and
    # `_check_deferred_not_in_teardown`'s "calls deferred emission …" (G5), and
    # `_check_inverse_args`' T1 arm — all of which stay "OUT:" so a future
    # no-objection case stays visible in the census rather than being mislabelled
    # as an agreement.
    if "unclassified extern" in m:
        return "G8"
    # issue #1963: the parser's undo-less effect over a dotted acquisition
    # (`missing_undo_refusal`). Code-less there; `revl.diagnostics.classify`
    # files it under G4, and the gate spells it byte for byte. The lowering's
    # bare-name twin carries the G4 code and is named by the code arm above.
    if m.startswith("effect has no `undo` and ") and m.endswith(" is not pure"):
        return "G4"
    if ("slot of extern" in m
            or "declares no return type, so there is no acquired value to bind" in m
            or "cannot call the extern itself" in m
            or ("acquire extern `" in m and "must declare `undo`" in m)
            or "cannot declare `undo`" in m):
        return "G4"
    # issue #2971 / #3613: a `reaches [...]` claim may not omit the extern's own
    # declared `emission[X]`/`witnessed[X]` scope — the one fact the compiler
    # holds about an opaque host body. Code-less in the reference
    # (`_lower_externs`); the gate now spells the sentence byte for byte
    # (selfhost/lower.rvl's `ext_reach_scope_verdict`), so naming it here turns
    # a parked divergence into a measured agreement.
    if "declares a `reaches [...]` that omits" in m:
        return "G4"
    # ---- the self-host TYPE LAYER (docs/design/457, slice T0; item 429) -----
    # The reference's type layer refuses a program the gate has no phase for, so
    # `admit_src` waves it through. Every such refusal used to fall here to
    # "OUT:", which parks it in the census bucket `no-objection-out-of-slice`
    # that the baseline tolerates. Naming it instead moves the measured
    # false-admits (section 1 of the design) into `false-admit/<tag>`, where
    # `tests/test_gate_reference_census.py`'s KNOWN_BYPASSES caps them by name
    # and the `TYPE_LAYER_GAP` pin below records the divergence per family. No
    # gate behaviour changes: the gate still admits these, they are just no
    # longer invisible. Each later type-layer slice deletes lines from both
    # lists as the gate starts refusing its family for real.
    #
    # The vocabulary is design §4.3: `e.code` for the checks that set T1/T2,
    # `HOST-METHOD` straight through (it is already a reference code), and the
    # message-shape families for the code-less remainder. It is append-only and
    # deliberately narrow: it must not name a refusal outside the type layer.
    # The extern-slot G4 family has since landed for real (item 391, above) and
    # was struck from this list, as has the component header's service-existence
    # rule (docs/design/457 §2.4, the `in `requires`/`provides` of` arm below);
    # `a2`/`a9`, `use`, the parser-form fixtures and the extern G5s (`deferred`
    # in teardown, a witnessed inverse that reaches an emission) stay "OUT:"
    # until their own slice lands and can refuse them natively.
    # `HOST-ARITY` joins the pass-through set with the call-and-signature slice
    # (docs/design/457 T2b): the gate now counts a host stub verb's arguments
    # itself, and the code is the reference's own.
    if e.code in ("T1", "T2", "HOST-METHOD", "HOST-ARITY"):
        return e.code
    if "is not declared in this function" in m:
        return "G1"
    # the component header's service-existence rule (`Env.__init__` over
    # `comp.requires`, `_lower_component`'s `comp.provides` loop). The GATE now
    # spells both byte for byte, so naming them here is what turns a parked
    # divergence into a measured agreement. The marker carries the clause on
    # purpose: lower.py's third `unknown service `S`` — the one a `provide`
    # STATEMENT draws for a service the component never declared — is a
    # different site the gate does not decide, and stays "OUT:".
    if ("unknown service `" in m
            and ("in `requires` of" in m or "in `provides` of" in m)):
        return "G1"
    # issue #1847: a requirement key spelling a builtin type or a host root
    # (`Env.__init__`, `_refuse_builtin_requirement_key`). The gate spells it
    # byte for byte in the same header verdict as the unknown service above.
    if m.startswith("requirement key `") and (
            " shadows the builtin type `" in m or " shadows the host root `" in m):
        return "G1"
    if ("cannot reassign" in m
            or "is already declared in this function" in m
            # issue #1813: a module fn and an extern fn of one name
            or ("is already declared as an extern on line " in m)
            or ("is already declared as a function on line " in m)
            or "is bound here and called in this body" in m
            or "is already bound in" in m
            or "(G6)" in m):
        return "G6"
    if "is not a method of service" in m:
        return "A6"
    if ("no builtin method" in m
            or "non-exhaustive match" in m
            or "type argument(s), got" in m
            # the unknown-field read, structural (item 71) and nominal alike.
            # Code-less in the reference, but `revl.diagnostics.classify`
            # already files it as a type mismatch, so it carries the T1 the
            # design's §4.3 vocabulary gives it (slice T2a).
            or "has no field" in m
            # issue #1897: `verified` in a provide method on anything but a
            # witnessed effect, and the parser's `verified` head before
            # anything but `effect`. Both code-less; the gate spells each byte
            # for byte (selfhost/lower.rvl's `verified` section).
            or ("`verified effect` in a provide-method body is only allowed "
                "on a witnessed effect") in m
            or "expected `effect` after `verified`, found " in m
            # issue #1963: a teardown-registering step inside a provide-method
            # `if`/`while`/`for` body. Code-less; the gate spells it byte for
            # byte (selfhost/lower.rvl's effect-statement section).
            or ("a teardown-registering step (`effect`/`let-effect`/`await`) "
                "is not allowed inside a provide-method ") in m
            # issue #3339: the `verified effect` half of the same rule.
            or ("a `verified effect` is not allowed inside a provide-method "
                "`if`/`while`/`for` body") in m):
        return "T1"
    if ("is not a case of" in m
            or "record update names" in m
            or "record destructuring requires a record" in m
            # issue #3592: the unknown-field arm, now that the gate ports it
            # for structural, nominal and applied-generic records alike.
            or "record destructuring names" in m
            or "type alias cycle" in m
            # all four of `_DIVIDES_BY`, not only `mod`: `div_trunc`,
            # `div_floor` and `div_euclid` draw the identical sentence and were
            # filed "OUT:" while their sibling was named.
            or " by a literal zero is undefined" in m
            or "Float literal is infinite" in m
            # docs/design/457 T2b: `builtin_check`'s code-less receiver-family
            # refusals and the lowering-time builtin arity count, plus the
            # `Map.empty()` arity. Their CODED siblings (the `has no form for`
            # row miss, the `join` element constraint and every `argument
            # expects` mismatch) carry T1 and are named by the code arm above;
            # these three shapes carry none, and the gate spells each one byte
            # for byte, so leaving them "OUT:" would file an agreement as a tag
            # mismatch.
            or ("builtin `" in m and "` needs a " in m
                and " receiver, got " in m)
            or ("builtin `" in m and "` takes " in m
                and " argument(s), " in m)
            or "takes no arguments, " in m
            # slice T2a's three remaining code-less expression refusals, named
            # in the design's §4.3 TYPE list. Each is a zero-hit marker over the
            # whole census corpus today (no program in the tree draws one), so
            # naming them moves no document between buckets; they exist so the
            # checker oracle can compare a TAG as well as a message when the
            # statement layer (T3a) starts carrying these to `admit_src`.
            or "cannot order" in m
            or "ternary branches disagree" in m
            or "record update requires" in m
            or "record literal for `" in m
            or "but the record has " in m):
        return "TYPE"
    # issue #3107: `verified fn` totality (`lower.py::_check_verified_totality`),
    # which `revl.diagnostics.classify` names G7. The gate spells the reference's
    # sentence byte for byte, so this is a claim of agreement.
    if m.startswith("verified fn `") and " is not total: it participates in " in m:
        return "G7"
    return "OUT:" + m


def _ref(src: str) -> tuple[str, str]:
    """(tag, message): ("", "") if the reference admits, else its guarantee tag
    and diagnostic message."""
    try:
        compile_source(src, "diff.rvl")
        return ("", "")
    except RevlError as e:
        return (_classify(e), e.message)


def _ref_all(src: str) -> list[tuple[int, str]]:
    """The reference's full ORDERED refusal list as (line, tag) pairs (item
    419c). The `RevlErrors` carrier already dedups on `(code, filename, line,
    message)` and sorts by `(file rank, line)` with a stable tie-break; a lone
    refusal arrives as a plain `RevlError`. `[]` when the reference admits."""
    try:
        compile_source(src, "diff.rvl")
        return []
    except RevlErrors as e:
        return [(x.line, _classify(x)) for x in e.errors]
    except RevlError as e:
        return [(e.line, _classify(e))]


def _fixture(name: str) -> str:
    return (ROOT / "examples" / "rejections" / f"{name}.rvl").read_text(encoding="utf-8")


def _oneline(src: str) -> str:
    """Collapse a program onto a SINGLE source line (item 168): every run of
    whitespace — newlines included — becomes one space. The reference lexer and
    the gate both accept whitespace-separated statements, so this preserves the
    program's meaning while removing the newline the gate's statement reader used
    to lean on. Before the item-168 fix the gate's line-based reader swallowed a
    single-line body's trailing statements/declarations; the single-line fuzzer
    variants below exercise exactly that path for every mirrored check. (None of
    the generators emit comments or space-bearing string literals, so the naive
    whitespace collapse is safe.)"""
    return " ".join(src.split())


def _agree(admit, src: str) -> None:
    """Full agreement: both admit, or both refuse with the same tag AND (for a
    tag this slice spells fully) the same message."""
    ref_tag, ref_msg = _ref(src)
    got = admit(src)
    got_tag = got.split("|", 1)[0] if "|" in got else ("" if got == "" else got)
    got_msg = got.split("|", 1)[1] if "|" in got else ""
    if ref_tag == "":
        assert got == "", f"reference admits, selfhost refused: {got!r}"
    else:
        assert got_tag == ref_tag, \
            f"tag: selfhost {got_tag!r} != reference {ref_tag!r} ({got_msg!r})"
        assert got_msg == ref_msg, \
            f"msg: selfhost {got_msg!r} != reference {ref_msg!r}"


# ---------------------------------------------------------------- corpus

# Two providers of one key, isolated into realms `r1` and `r2` — the backend
# realms every multi-realm routing case below binds against (item 162). Per-realm
# G2 keeps them non-conflicting, so the routing verdict is the only one in play.
# That keeps every `_agree` case SINGLE-refusal, so the message check is exact
# regardless of ordering. Multi-refusal ordering itself (item 419c) is exercised
# separately by `test_multi_refusal_programs_agree` at the end of this file.
_ROUTE_PROVIDERS = """service Kv { fn get(k: Str) -> Str }
service Api { fn go(k: Str) -> Str }
component StoreA provides kv: Kv {
  isolate kv in realm("r1")
  provide kv { fn get(k) { return k } }
}
component StoreB provides kv: Kv {
  isolate kv in realm("r2")
  provide kv { fn get(k) { return k } }
}
"""

# The qualified-test fixtures below share a shape: a declaration the gate reads
# (`_QT_HEAD`), then the test block under test, then a declaration whose verdict
# the gate must still reach (`_QT_TAIL` — it emits through a required key, so a
# tail the walk never parsed is silently admitted and the pairing in
# REJECTED_PROGRAMS catches it).
_QT_HEAD = """service Database {
  fn query(sql: Str) -> List[Row]
  emission fn execute(sql: Str) -> Int
}
service Cache {
  fn get(key: Str) -> Opt[Str]
  emission fn put(key: Str, value: Str)
}
component PgDatabase provides db: Database {
  config { url: Str, pool_size: Int = 10 }
  let pool = effect Pool.open(config.url, config.pool_size) undo pool.close()
  provide db {
    fn query(sql)   = pool.query(sql)
    fn execute(sql) = pool.execute(sql)
  }
}
"""

_QT_TAIL = """component UserCache requires db: Database provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn get(key) = store.get(key)
    fn put(key, value) {
      effect store.insert(key, value)
      undo   store.remove(key)
      emit db.execute("INSERT INTO cache_log VALUES (1)")
    }
  }
}
"""


# Programs the reference admits — the gate must admit them too. Kept
# reference-clean (no out-of-slice defect), so "" is the only agreement.
# ---- item 391 / issue #106: the service-OPERATION head ----------------------
#
# `p_methods` read only `emission` / `async` / `idempotent`, so a declaration
# carrying any other part of the reference's modifier slot (`parser.py::service`)
# failed the WHOLE document with `BAD|bad method signature in service <S>` — and
# a parse-stage refusal is the worst kind, because a verdict-direction comparison
# reads it as agreement while no guarantee was reached at all.
#
# Every fixture below shares one shape, the pairing PR #1085 established. The
# clause under test sits on the FIRST operation of `Cache`; a SECOND operation
# (`put`) follows it, and the program's verdict depends on how `put` was
# declared. So a step that overshoots and swallows `put` cannot pass: the
# accepted half declares `put` an `emission` and must stay silent, the refused
# half declares it plain and must still draw the reference's own G4
# (`examples/rejections/g4_emission_not_declared.rvl`, verbatim).
_SOP_HEAD = """service Database {
  emission fn execute(sql: Str) -> Int
}
service Cache {
"""


def _sop(clause: str, put: str, impl: str) -> str:
    """A `Cache` whose first operation carries `clause` and whose second is
    declared `put`. `impl` is the provide method for the first operation."""
    return _SOP_HEAD + "  " + clause + """
  fn get(key: Str) -> Opt[Str]
  """ + put + """
}
component LyingCache requires db: Database provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
""" + impl + """
    fn get(key) = store.get(key)
    fn put(key, value) {
      effect store.insert(key, value)
      undo   store.remove(key)
      emit db.execute("INSERT INTO log VALUES (1)")
    }
  }
}
"""


_SOP_EMISSION_PUT = "emission fn put(key: Str, value: Str)"
_SOP_PLAIN_PUT = "fn put(key: Str, value: Str)"

# (label, the declaration carrying the clause, the provide method for it).
_SOP_CLAUSES = [
    # item 457: the `route <verb> "<path>"` clause HEADS the operation. This is
    # the one the census corpus actually holds — `examples/app/notes.rvl`.
    ("a route clause heading the operation",
     'route get "/cache/{key}"\n  fn find(key: Str) -> Str',
     '    fn find(key) = "x"'),
    # Def. 39: order-independence, declared per operation.
    ("a commutative operation",
     "commutative fn touch(key: Str) -> Int",
     "    fn touch(key) = 1"),
    # item 343 + the endorsement slot: an origin set on an emission.
    ("an endorse slot on an emission",
     "emission endorse[trusted] fn audit(key: Str) -> Int",
     '    fn audit(key) { emit db.execute("a")   return 1 }'),
    # item 257: `validated`, and its `retry N` sibling.
    ("a validated emission",
     "emission validated fn audit(key: Str) -> Int",
     '    fn audit(key) { emit db.execute("a")   return 1 }'),
    ("a validated emission with a retry budget",
     "emission validated retry 3 fn audit(key: Str) -> Int",
     '    fn audit(key) { emit db.execute("a")   return 1 }'),
    # item 310: the `cache` trailing clause, AFTER the return type.
    ("a cache pure trailing clause",
     "fn touch(key: Str) -> Int cache pure",
     "    fn touch(key) = 1"),
    ("a cache external clause with a ttl bound",
     "emission fn audit(key: Str) -> Int cache external ttl 5m",
     '    fn audit(key) { emit db.execute("a")   return 1 }'),
    # the CONTROL: `emission[caps]` was already read, so this pair passes
    # against the unported gate too. That is what it is for — it pins that the
    # one bracket this slice reads rather than steps is still read.
    ("an emission capability bound (control)",
     "emission[db] fn audit(key: Str) -> Int",
     '    fn audit(key) { emit db.execute("a")   return 1 }'),
]


# item 309: one emission extern whose modifier slot is `{mods}`, crossed once.
_IDEM = """extern emission {mods} fn deliver(id: Str, body: Str, n: Int, xs: List[Str], s: Secret[Str]) = @py {{ return }}
service Ops {{ fn ping() -> Int }}
component Mailer provides ops: Ops {{
  emit deliver("k1", "hi", 1, [], "x")
  provide ops {{ fn ping() = 1 }}
}}
"""

# issue #1897: a witnessed extern a provide method may mark `verified`.
_VERIFIED_WIT = """type E = { code: Str }
extern pure fn unput(k: Str) -> Unit = @py {
    return
}
extern witnessed[store] fn put_w(k: Str) -> Result[Str, E]
  undo unput(result) = @py {
    return Ok(k)
}
"""

# issue #1980: a provide-method `insert` undone by the value the body read.
# `store.get(k)` is `Opt`, so `match prev { Some(x) => insert(k, x), None =>
# remove(k) }` restores an existing key's old value AND removes the key an
# insert created — EXACT, hence PROVEN `table`, not the author's word. The
# restored name has to be bound by a read of the SAME table at the SAME key,
# earlier in the same body, with no write to that table at that key in
# between; a defaulted read (`??`) erases the `Opt` and keeps the refusal,
# which then names the `match` form. `p` is a third parameter so a program
# restoring a name no read bound still names something in scope.
_RESTORE_SERVICE = """service Kv {
  fn get(k: Str) -> Str
  fn set(k: Str, v: Str, p: Str) -> Str
}
"""


def _restoring(read: str | None = "let prev = store.get(k)",
               effect: str = "store.insert(k, v)",
               undo: str = ("match prev { Some(x) => store.insert(k, x), "
                            "None => store.remove(k) }"),
               between: str = "",
               after: str = "") -> str:
    lines = [f"      {read}"] if read is not None else []
    lines += [f"      {extra}" for extra in between.splitlines()]
    lines += [f"      effect {effect}", f"      undo   {undo}"]
    if after:
        lines.append(f"      {after}")
    lines.append("      return v")
    return (_RESTORE_SERVICE
            + "component Store provides kv: Kv {\n"
            "  let store = effect Map.new() undo store.drop()\n"
            "  let other = effect Map.new() undo other.drop()\n"
            "  provide kv {\n"
            "    fn get(k) = store.get(k)\n"
            "    fn set(k, v, p) {\n"
            + "\n".join(lines) + "\n"
            "    }\n"
            "  }\n"
            "}\n")


_BOX2403 = "type Box[T] = { v: T }\n"
_G2403 = "fn g(b: Box[Int]) -> Int { return b.v }\n"


# Issue #3985: a provide method whose body binds a name inside a block and
# reads it where that binding is out of scope.
_SCOPE_3985 = """service S {{ fn get(ok: Bool) -> Int }}
component C provides s: S {{
  let ledger = effect Map.new() undo ledger.drop()
  provide s {{
    fn get(ok) {{
{body}
    }}
  }}
}}
"""

_SPAWN_3985 = """service Kv {{ emission fn write(row: Str) -> Int }}
service Task {{ emission[net] fn go() -> Int }}
service Sup {{ emission[net] fn run(ok: Bool) -> Int }}
component Worker requires net: Kv provides task: Task {{
  provide task {{ fn go() {{ emit net.write("x")  return 0 }} }}
}}
component Supervisor requires net: Kv provides sup: Sup {{
  provide sup {{
    fn run(ok) {{
{body}
    }}
  }}
}}
"""


# Issue #4010: a component that requires two streams and subscribes to them.
_SUB_4010 = """event Ord(key: id) {{ id: Str, n: Int }}
service Sink {{ emission fn write(v: Str) -> Int }}
component C requires feed: Stream[Ord], other: Stream[Ord], third: Stream[Ord], sink: Sink {{
  let sub = subscribe {head} undo sub.close()
  every o in sub {{ emit sink.write(o.id) }}
}}
"""


# Issue #4010: the same header over a whole activation body, and under a user
# service that happens to be named `Stream`.
_SUB_4010_BODY = """event Ord(key: id) {{ id: Str, n: Int }}
event Pay(key: id) {{ id: Str }}
service Sink {{ emission fn write(v: Str) -> Int }}
component C requires feed: Stream[Ord], other: Stream[Ord], pays: Stream[Pay], sink: Sink {{
{body}
}}
"""

_SUB_4010_SVC = """event Ord(key: id) {{ id: Str, n: Int }}
service Stream {{ emission fn write(v: Str) -> Int }}
component C requires {reqs} {{
  let sub = subscribe {head} undo sub.close()
  every o in sub {{ emit feed.write(o.id) }}
}}
"""


# Issue #4000: an `acquire` extern with a declared `undo`, and the fn it names.
_ACQ_4000 = """type H = { fd: Int }
extern acquire fn open_h(p: Str) -> H undo close_h(result) = @py { return { "fd": 1 } }
fn close_h(r: H) { return }
"""


ACCEPTED_PROGRAMS = [
    # issue #3485: `emission[fs.ingest]` names the one crossing `emit fs.ingest`
    ("issue 3485: key dot verb narrows the emission scope",
     (ROOT / "examples" / "g4_required_verb_token.rvl").read_text(encoding="utf-8")),
    # Issue #2834: a local that shadows an emission extern's name is the local,
    # not the extern, in both compilers.
    # Each method shadows an emission name its own way; the program is admitted
    # only if every one of them is, so one row witnesses all three.
    ("issue 2834: a local, a block let or a for element shadowing an emission name stays admitted", """
extern emission[net(calls=1)] fn call(x: Str) -> Int = @py { return 1 }
extern emission[net(calls=1)] fn send(x: Str) -> Int = @py { return 1 }
fn apply(f: (Str) -> Int, x: Str) -> Int { return f(x) }
service Ops { emission fn a(send: Int) -> Int
  emission fn b() -> Int
  emission fn c() -> Int
  emission fn d() -> Int }
component C provides ops: Ops {
  provide ops {
    fn a(send) { return send }
    fn b() { if (true) { let send = 1 let g = send } return 0 }
    fn c() { for (send of [1]) { let g = send } return 0 }
    fn d() { let call = 1 let g = call return 0 }
  }
}
"""),
    # Issue #1897: a provide method may mark a WITNESSED effect `verified`.
    ("a verified witnessed effect in a provide method", _VERIFIED_WIT + """service W { emission fn put(k: Str) }
component C provides w: W {
  provide w { fn put(k) {
      verified effect put_w(k)
  } }
}"""),
    # Issue #1508: a spawn-handle crossing is read by the provider bound at the
    # op's declared scope, a fact the spawned provider is held to by its own
    # bound. `Task.go` is `emission[net]` and `Sup.run` declares
    # `emission[net]`, so it fits (it was refused as an unnameable host
    # boundary before).
    ("a spawn-handle emit under a bound covering the op's scope", """
service Kv { emission fn write(row: Str) -> Int }
service Task { emission[net] fn go() -> Int }
service Sup { emission[net] fn run() -> Int }
component Worker requires net: Kv provides task: Task {
  provide task { fn go() { emit net.write("x")  return 0 } }
}
component Supervisor requires net: Kv provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()
                           emit w.task.go()
                           return 0 } }
}
"""),
    # ---- the qualified test heads (item 391) -------------------------------
    # `lifecycle` (syntax-2.0 §7.1), `fault` (docs/fault-tests.md) and `prop`
    # (roadmap item 37) are CONTEXTUAL keywords qualifying `test`. They lex as
    # plain identifiers, and `p_top` refused every non-keyword head, so a
    # document holding one failed WHOLE with `BAD|unexpected token at top
    # level`: 20 of them in the census corpus, every `examples/lifecycle_*.rvl`
    # among them. The refusal also took the declarations AFTER the block with
    # it, which is what the `_QT_TAIL` pairing pins.
    ("lifecycle test between two components",
     _QT_HEAD + '''
lifecycle test "cache reverts cleanly" {
  load PgDatabase with { url: "postgres://primary:5432/app" }
  unload PgDatabase
  assert no_residue
}
''' + _QT_TAIL),
    ("prop test between two components",
     _QT_HEAD + '''
prop test "addition commutes" (a: Int, b: Int) {
  assert a + b == b + a
}
''' + _QT_TAIL),
    ("fault test between two components",
     _QT_HEAD + '''
fault test "the pool closes" for PgDatabase {
  fail at step 1
  assert no residue
}
''' + _QT_TAIL),
    # the `with { ... }` config slot is the one arm whose body brace is NOT the
    # first `{` after the header, so an end-scan that took the first brace would
    # stop inside the config block and resume mid-test
    ("fault test with a with-block between two components",
     _QT_HEAD + '''
fault test "the pool closes" for PgDatabase with { url: "postgres://p:1/a" } {
  fail at step 1
  assert no residue
}
''' + _QT_TAIL),
    # the contextual-keyword control: none of the three words is a lexer
    # keyword, so all three stay usable as ordinary module-fn names. This one
    # passes against the unported gate too — that is what it is for.
    ("lifecycle, prop and fault stay ordinary identifiers", '''
fn lifecycle(x: Int) -> Int { return x }
fn prop(x: Int) -> Int { return x }
fn fault(x: Int) -> Int { return x }
service Kv { fn get(k: Str) -> Str }
component Store provides kv: Kv {
  let m = effect Map.new() undo m.drop()
  provide kv { fn get(k) = m.get(lifecycle(prop(fault(1)))) }
}
'''),
    # ---- the timer body's own in-flight window (item 170) ------------------
    # A timer body reaching an async op is ADMITTED and coloured async: the
    # firing opens an `Async[T]` window the runtime awaits on the tick and
    # cancels on unload. The reference expresses that by keeping the body in a
    # `timer` step and pruning that step from both A1 surfaces; this gate reads
    # a timer body out INLINE, so without the `inTimer` mark it applied rule 1
    # and refused `examples/async_timer.rvl`, which the reference admits.
    ("timer body reaching an async operation", '''
service Counter {
  fn count() -> Int
  emission async fn tick()
}
component AsyncCounter provides counter: Counter {
  let store = effect Map.new() undo store.drop()
  provide counter {
    fn count() = store.size()
    async fn tick() {
      let key = "tick"
      effect store.insert(key, "fired")
      undo   store.remove(key)
    }
  }
}
component Heartbeat requires counter: Counter {
  every 10s { emit counter.tick() }
}
'''),
    # ---- the provide-method return annotation (item 391) -------------------
    # A provide method may RESTATE the return type its service already declares.
    # The reference parses it and leaves any mismatch to the type layer
    # (`t7_provide_param_annotation_mismatch.rvl` is the parameter twin, a T1).
    # `p_prov_methods` read the `{`/`=` straight off the end of the parameter
    # list, so an annotated method failed the whole component with `BAD|bad
    # provide block in component <C>` — a false rejection of legal programs AND,
    # on a program the reference refuses, a parse-stage BAD standing where the
    # real verdict should be (the census filed three documents as
    # `tag-mismatch/G4->BAD` for exactly this reason). The step is conditional,
    # so both unannotated forms are pinned beside the annotated ones: an
    # unconditional step would eat the `{` or `=` of a bare method instead.
    ("provide method restates its return type", """service Counter {
  fn size() -> Int
  fn bump(n: Int) -> Int
  fn label(n: Int) -> Str
  fn flag() -> Bool
}
component Tally provides counter: Counter {
  provide counter {
    fn size() -> Int { return 0 }
    fn bump(n) { return n + 1 }
    fn label(n) -> Str = n.to_str()
    fn flag() = true
  }
}
"""),
    ("async provide method restates its return type", """service Feed {
  async fn head() -> Int
}
component Reader provides feed: Feed {
  provide feed {
    async fn head() -> Int { return 1 }
  }
}
"""),
    # The accepting twin of the single-case-alias G1 rejections: a MULTI-case
    # variant registers each case name as a constructor, builtin-spelled names
    # included (`type T = Foo | Str(Str)` makes `Str(...)` a real case), so
    # both implementations admit the call. Pinned so the `type_ctors`
    # alias/variant split cannot regress into refusing a genuine constructor.
    # The case carries a payload: a nullary `Str` called with an argument is
    # refused for its count (issue #2447).
    ("bare call of a builtin-named case in a multi-case variant", """type T = Foo | Str(Str)
service S { fn go() -> Int }
component C provides s: S {
  provide s { fn go() { let x = Str("a")   return 0 } }
}
"""),
    # ---- item 391: the accepting twins of the fn-body binding refusals -----
    # A `var` is exactly what the reassignment guard lets through.
    ("var reassignment", """fn bump() -> Int {
  var n = 1
  n = 2
  n += 1
  return n
}
"""),
    # Two DISJOINT sibling blocks may reuse a name: only one arm is ever live,
    # so neither `let` is redeclaring something already bound (item 155).
    ("disjoint sibling blocks reuse a name", """fn pick(c: Bool) -> Int {
  if (c) { let y = 1  return y } else { let y = 2  return y }
}
"""),
    # A loop binding lives in the body's scope only, so a second loop over the
    # same spelling is not a redeclaration.
    ("two for loops binding one name", """fn total(xs: List[Int]) -> Int {
  var t = 0
  for (x of xs) { t += x }
  for (x of xs) { t += x }
  return t
}
"""),
    # THE HOST PROVENANCE. A non-`var` `let` bound to a host acquisition is
    # recorded `"host"`, and the reference's reassign guard tests falsiness — so
    # this IS admitted, and a gate that refused it would be a false rejection.
    ("reassigning a host-provenance let", """fn f() -> Int {
  let m = Map.new()
  m = m
  return 1
}
"""),
    # A statement-block MATCH arm spells `Pat => { … }` with the same two tokens
    # an arrow does, and revl does allow a `let` there — so the arrow-body write
    # scan must not fire on it.
    ("a let inside a statement-block match arm", """type S = A(Str) | B(Str)
fn f(s: S) -> Int {
  return match s {
    A(x) => { let y = 1  y },
    B(x) => 2,
  }
}
"""),
    # item 350: a `boot` component — the environment contract. `boot` is a
    # contextual keyword the admission gate carries no verdict for (the contract
    # is an admission-time CONFIG concern, checked by `run.py`'s `--env`
    # preflight, not a composition-guarantee one), so both implementations must
    # step over it and admit the composition exactly as if it were plain.
    ("boot component with a bounded environment contract", """
service Env { fn data_root() -> Str }
boot component HarnessBoot provides env: Env {
  config {
    data_dir: Str under "./.harness-data",
    model: Str in ["mock", "real"] = "mock",
  }
  provide env { fn data_root() = config.data_dir }
}
"""),
    # A `compensate` reversing an emission, and a timer body doing the same.
    # Both are statement forms whose operand the gate reads; both must stay
    # ADMITTED, because reading a statement is only an improvement if it does
    # not also start refusing the ordinary shape. A compensation that undoes a
    # write is the ordinary shape — walking it as an UNMARKED emission refused
    # eighty-five programs in this repo's own bench corpus.
    ("emit with a compensation that emits", """
service Outbox { emission fn add(row: Str) }
service Db { emission fn execute(q: Str) }
component Writer requires db: Db provides outbox: Outbox {
  provide outbox {
    fn add(row) {
      emit       db.execute(row)
      compensate db.execute(row)
    }
  }
}
"""),
    ("timer body emitting through a declared key", """
service Log { emission fn write(msg: Str) -> Int }
component Beat requires log: Log {
  every 5s { emit log.write("beat") }
  after 2m { emit log.write("late") }
}
"""),
    ("honest provider", """
service Cache { fn put(key: Str, value: Str) }
component HonestCache provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn put(key, value) {
      effect store.insert(key, value)
      undo   store.remove(key)
    }
  }
}
"""),
    ("declared emission covers the body", """
service Database { emission fn execute(sql: Str) -> Int }
service Cache { emission fn put(key: Str, value: Str) }
component C requires db: Database provides cache: Cache {
  provide cache {
    fn put(key, value) { emit db.execute(key) }
  }
}
"""),
    ("scoped declaration honored", """
service Database { emission fn execute(sql: Str) -> Int }
service Cache { emission[db] fn put(key: Str, value: Str) }
component C requires db: Database provides cache: Cache {
  provide cache {
    fn put(key, value) { emit db.execute(key) }
  }
}
"""),
    ("two disjoint keys compose", """
service D { fn q(s: Str) -> Int }
service E { fn g(s: Str) -> Int }
component A provides db: D { provide db { fn q(s) { return 1 } } }
component B provides ev: E { provide ev { fn g(s) { return 1 } } }
"""),
    ("async op admits an async body", """
extern emission async fn http_post(url: Str, body: Str) -> Str
  = @py { return url }
service Http { emission async fn post(url: Str, body: Str) -> Str }
component Poster provides http: Http {
  provide http { async fn post(url, body) = emit http_post(url, body) }
}
"""),
    # per-realm G2: the same key provided in two DIFFERENT realms composes —
    # this is the multi-tenancy feature, not a conflict.
    ("same key in different realms composes", """
service Kv { fn get(k: Str) -> Opt[Str] }
component StoreOne provides kv: Kv {
  isolate kv in realm("tenant_a")
  let m = effect Map.new() undo m.drop()
  provide kv { fn get(k) = m.get(k) }
}
component StoreTwo provides kv: Kv {
  isolate kv in realm("tenant_b")
  let m = effect Map.new() undo m.drop()
  provide kv { fn get(k) = m.get(k) }
}
"""),
    # a dependency edge that is broken by realm separation: Beta requires `a`
    # in realm r2, but Alpha provides it in the shared realm — no edge, so the
    # would-be Alpha<->Beta cycle never forms and the composition admits.
    ("realm separation breaks a would-be cycle", """
service A { fn ping(tag: Str) -> Str }
service B { fn pong(tag: Str) -> Str }
component Alpha requires b: B provides a: A {
  provide a { fn ping(tag) = b.pong(tag) }
}
component Beta requires a: A provides b: B {
  isolate a in realm("r2")
  provide b { fn pong(tag) = a.ping(tag) }
}
"""),
    ("pure helper chain stays clean", """
fn normalize(k: Str) -> Str { return k }
service Cache { fn put(key: Str, value: Str) }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn put(key, value) {
      let k = normalize(key)
      effect store.insert(k, value)
      undo   store.remove(k)
    }
  }
}
"""),
    # Int32 bitwise operators (item 366) are pure expressions with no bearing on
    # the cordis guarantees: a helper full of `& | ^ << >> ~` must admit exactly
    # as any other pure arithmetic does. This pins that the self-host gate walks
    # the bitwise `bin`/`un` nodes without choking (the same generic-walk path
    # the emitters' IR flows through).
    ("bitwise pure helper stays clean", """
fn mix(a: Int32, b: Int32, c: Int32) -> Int32 {
  let band = a & b
  let bor = a | b
  let bxor = a ^ c
  let shifted = a << b >> c
  let inv = ~a
  return band | bor & bxor ^ shifted | inv
}
service Cache { fn put(key: Str, value: Str) }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn put(key, value) {
      effect store.insert(key, value)
      undo   store.remove(key)
    }
  }
}
"""),
    # G1 bare-value: a `config.<field>` read is a config access, not a bare
    # undeclared `config`, so the method admits.
    ("config field read is not a bare-value access", """
service S { fn go() -> Int }
component C provides s: S {
  config { timeout: Int }
  provide s { fn go() { let x = config.timeout   return x } }
}
"""),
    # G1 bare-value: a module fn named as a first-class VALUE resolves as a
    # callable (it is not an undeclared access).
    ("a callable named as a value resolves", """
fn helper(x: Int) -> Int { return x }
service S { fn go() -> Int }
component C provides s: S {
  provide s { fn go() { let f = helper   return 0 } }
}
"""),
    # G1 bare-value: an arrow's own parameter is a declared name in its body —
    # the bare-value check must see it, not refuse the arrow's `x`.
    ("an arrow parameter is in scope in its body", """
fn apply(f: (Int) -> Int, x: Int) -> Int { return f(x) }
service S { fn go(n: Int) -> Int }
component C provides s: S {
  provide s { fn go(n) { let r = apply(x => x, n)   return r } }
}
"""),
    # G1 bare-value: a match arm's payload binding is a declared name in the arm.
    ("a match-arm binding is in scope in the arm", """
service S { fn go(o: Opt[Str]) -> Str }
component C provides s: S {
  provide s { fn go(o) { return match o { Some(v) => v, None => "x" } } }
}
"""),
    # the PRELUDE rule admits an `isolate` that PRECEDES every action; `config`
    # is a component-level declaration, not an action, so it may sit before it.
    ("isolate before every action composes (prelude ok)", """
service Kv { fn get(k: Str) -> Opt[Str] }
component C requires kv: Kv {
  config { tenant: Str }
  isolate kv in realm("r1")
  let probe = effect kv.get("boot") undo probe.drop()
}
"""),
    # slice 4: `intercept` on a REQUIRED key is valid metadata wiring — admitted.
    ("intercept on a required key composes", """
service Kv { fn get(k: Str) -> Opt[Str] }
component C requires kv: Kv {
  intercept kv with { quota: 5 }
  let probe = effect kv.get("boot") undo probe.drop()
}
"""),
    # slice 4: `await` inside an ASYNC provide method is legal (the async op has
    # an in-flight window) — admitted, the twin of the sync-method refusal.
    ("await in an async provide method composes", """
service Cache { async fn get(key: Str) -> Opt[Str] }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    async fn get(key) {
      await Job.run("lookup")
      return store.get(key)
    }
  }
}
"""),
    # ---- slice 5a: the arrow-color LEAK trio + Async[T] coercion ----------
    # The ADMITTED twin of the checked-in `a1_async_arrow_sync_type` rejection:
    # the callback param is declared `(Str) -> Async[Str]`, so the arrow lands in
    # an `Async[T]` slot and is coerced async (`_coerce_async_args`) — the caller
    # awaits the suspension through the colored type, so it is NOT a leak. This
    # is the whole point of the coercion model: the same arrow, sync slot vs
    # async slot, refuses vs admits.
    ("arrow coerced into an Async[T] parameter admits", """
service Model { emission async fn complete(msgs: Str) -> Str }
service Runner { emission async fn run(prompt: Str) -> Str }
fn agent_loop(current: Str, complete: (Str) -> Async[Str]) -> Str {
  let resp = complete(current)
  return resp
}
component Agent requires model: Model provides runner: Runner {
  provide runner {
    async fn run(prompt) = agent_loop(prompt, msgs => emit model.complete(msgs))
  }
}
"""),
    # The module-fn twin of the coercion admit: an arrow passed into a pure fn's
    # `Async[T]` parameter is coerced, so `_refuse_leaky_pure_arrow` skips it.
    ("module-fn arrow into an Async[T] slot admits", """
extern emission async fn tick() -> Int = @py { return 1 }
fn apply_cb(cb: () -> Async[Int]) -> Int { return cb() }
fn holder() -> Int { return apply_cb(() => tick()) }
service S { fn go() -> Int }
component C provides s: S { provide s { fn go() { return 0 } } }
"""),
    # ---- slice 5b: the spawn/instance dimension ---------------------------
    # Capability attenuation NARROWING: the canonical multi-tenant router — each
    # per-tenant worker reaches only its own store (kv_a ⊆ {kv_a,kv_b}), so every
    # spawn narrows. Both workers provide `worker`, but as spawn templates neither
    # enters the static G2 table, so there is no provision conflict.
    ("per-tenant spawn narrowing composes",
     (ROOT / "examples" / "tenant_attenuation.rvl").read_text(encoding="utf-8")),
    # G4/G6 spawn-emission bounds ADMIT: an `emission[kv]` method spawning a
    # target that emits only `kv` is within bound.
    ("scoped method whose spawn target stays in bound admits", """
service Store { emission[kv] fn write(row: Str) -> Int }
service Task { emission[kv] fn go() -> Int }
service Sup { emission[kv] fn run() -> Int }
component Worker requires kv: Store provides task: Task {
  provide task { fn go() { emit kv.write("x")  return 0 } }
}
component Supervisor requires kv: Store provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()  return 0 } }
}
"""),
    # The marked twin of the unmarked-handle rejection: an emission through a
    # spawn handle, correctly `emit`-marked from an `emission`-declared method —
    # the boundary is marked one level up, so it is admitted.
    ("marked emission through a spawn handle admits", """
service Net { emission[net] fn send(msg: Str) -> Int }
service Task { emission[net] fn run(prompt: Str) -> Int  fn status() -> Int }
component Worker requires net: Net provides task: Task {
  provide task { fn run(prompt: Str) { emit net.send(prompt)  return 1 }  fn status() = 0 }
}
service Sup { emission fn go(prompt: Str) -> Int }
component Supervisor provides sup: Sup {
  provide sup { fn go(prompt: Str) { let w = effect spawn Worker with { } undo w.dispose()  emit w.task.run(prompt)  return 0 } }
}
"""),
    # ---- slice 6 (final) --------------------------------------------------
    # rule-2 param coloring: a fn that calls its async-typed parameter is
    # colored, but reaching it from an ASYNC method is legal (an async op has an
    # in-flight window) — the admitted twin of the sync-method rejection below.
    ("async method reaching a rule-2-colored fn admits", """
extern emission async fn tick() -> Int = @py { return 1 }
fn caller(cb: () -> Async[Int]) -> Int { return cb() }
service S { emission async fn go() -> Int }
component C provides s: S {
  provide s { async fn go() { let r = caller(() => emit tick())   return 0 } }
}
"""),
    # item 53: a `handoff` on a PROVIDED key is valid state-handoff wiring —
    # admitted (the twin of the not-a-provision / twice / prelude rejections).
    ("handoff on a provided key composes", """
service Kv { fn get(k: Str) -> Str }
component C provides kv: Kv {
  handoff kv: Str
  provide kv { fn get(k) { return k } }
}
"""),
    # a valid bound spawn to a KNOWN component with an in-bound emission handle
    # admits — the twin of the unknown-target / bind-to-a-handle rejections.
    ("a bound spawn of a known component admits", """
service Task { emission[net] fn run(prompt: Str) -> Int  fn status() -> Int }
service Net { emission[net] fn send(msg: Str) -> Int }
component Worker requires net: Net provides task: Task {
  provide task { fn run(prompt: Str) { emit net.send(prompt)  return 1 }  fn status() = 0 }
}
service Sup { emission fn go(prompt: Str) -> Int }
component Supervisor provides sup: Sup {
  provide sup { fn go(prompt: Str) { let w = effect spawn Worker with { } undo w.dispose()  emit w.task.run(prompt)  return 0 } }
}
"""),
    # ---- item 186: multi-realm routing (item 162) --------------------------
    # A route whose every named realm has its own provider composes, with and
    # without a strategy; pinning a key AFTER routing it is NOT a refusal (the
    # reference's IsolateStmt branch does not consult `routes`, and the routed
    # key resolves per-realm at link, shadowing the single-realm table).
    ("a multi-realm bind with a provider per realm admits",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  isolate kv in realms("r1", "r2") strategy(round_robin)
  provide api { fn go(k) { return kv.get(k) } }
}
"""),
    ("a multi-realm bind without a strategy admits",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  isolate kv in realms("r1", "r2")
  provide api { fn go(k) { return kv.get(k) } }
}
"""),
    ("a routed key pinned afterwards still admits",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  isolate kv in realms("r1", "r2")
  isolate kv in realm("r1")
  provide api { fn go(k) { return kv.get(k) } }
}
"""),
    # ---- item 186: the closed coloring approximation -----------------------
    # Callee collection and leak-reach STOP at a nested COERCED arrow, exactly
    # as `stop_async_arrows` does. `wrap`'s async-typed parameter is never
    # CALLED, so rule 2 does not color `wrap` and mask the difference — these
    # are the inputs that reach the approximation the gate used to carry.
    ("a coerced arrow nested in a sync arrow does not leak", """
extern emission async fn tick(n: Str) -> Str = @py { return n }
fn wrap(cb: (Str) -> Async[Str], y: Str) -> Str { return y }
fn plain(f: (Str) -> Str) -> Str { return f("a") }
service S { emission async fn go(y: Str) -> Str }
component C provides s: S {
  provide s { async fn go(y) { let r = plain(w => wrap(z => emit tick(z), w))   return r } }
}
"""),
    ("a fn whose only async reach is a coerced arrow stays sync", """
extern emission async fn tick(n: Str) -> Str = @py { return n }
fn wrap(cb: (Str) -> Async[Str], y: Str) -> Str { return y }
fn h(y: Str) -> Str { return wrap(z => tick(z), y) }
service S { emission fn go(y: Str) -> Str }
component C provides s: S {
  provide s { fn go(y) { let r = emit h(y)   return r } }
}
"""),
    # The other side of the bare-Upper-cased-call-head fix below: the call heads
    # that legitimately ARE Upper-cased must still resolve, or the fix would buy
    # its bypass back with a false rejection.
    ("a declared ADT case is a callable head", """
type Found = Hit(Str) | Missing
service Kv { fn get(k: Str) -> Found }
component Store provides kv: Kv {
  provide kv { fn get(k) { return Hit(k) } }
}
"""),
    ("a built-in Result constructor is a callable head", """
service Kv { fn get(k: Str) -> Result[Str, Str] }
component Store provides kv: Kv {
  provide kv { fn get(k) { return Ok(k) } }
}
"""),
    ("an Upper-cased host acquisition is a callable head", """
service Kv { fn get(k: Str) -> Str }
component Store provides kv: Kv {
  let store = effect Map.new() undo store.drop()
  provide kv { fn get(k) { return k } }
}
"""),

    # The ACCEPTING TWINS of the G4 cluster below. Refusing more is trivially
    # "correct" and is the failure mode a bypass test cannot see, so each new
    # refusal ships with the legitimate near-twin it must not touch.
    ("an aliased spawn-handle provision, correctly marked `emit`", """
service Task { emission[net] fn run(p: Str) -> Int }
component Worker provides task: Task {
  provide task { fn run(p) { return 1 } }
}
service Sup { emission fn go(p: Str) -> Int }
component Supervisor provides sup: Sup {
  provide sup {
    fn go(p: Str) {
      let w = effect spawn Worker with { } undo w.dispose()
      let t = w.task
      let r = emit t.run(p)
      return r
    }
  }
}
"""),
    ("a provision through a service-typed arrow parameter, correctly marked", """
service Task { emission[net] fn run(p: Str) -> Int }
component Worker provides task: Task {
  provide task { fn run(p) { return 1 } }
}
service Sup { emission fn go(p: Str) -> Int }
component Supervisor provides sup: Sup {
  provide sup {
    fn go(p: Str) {
      let w = effect spawn Worker with { } undo w.dispose()
      let f = (t: Task, s: Str) => emit t.run(s)
      let r = f(w.task, p)
      return r
    }
  }
}
"""),
    ("a service-typed arrow parameter not applied to a provision", """
service Task { emission[net] fn run(p: Str) -> Int }
component Worker provides task: Task {
  provide task { fn run(p) { return 1 } }
}
service Sup { emission fn go(p: Str) -> Int }
component Supervisor provides sup: Sup {
  provide sup {
    fn go(p: Str) {
      let w = effect spawn Worker with { } undo w.dispose()
      let f = (t: Task, s: Str) => t.run(s)
      return 0
    }
  }
}
"""),
    ("a host acquisition in its bracket, the whole point of the rule", """
service S { fn go(u: Str) -> Int }
component C provides s: S {
  let m = effect Map.new() undo m.drop()
  provide s { fn go(u) = 1 }
}
"""),
    ("a host acquisition in a fn no component reaches", """
fn helper(u: Str) -> Int { let p = Map.new()   return 1 }
service S { fn go(u: Str) -> Int }
component C provides s: S { provide s { fn go(u) = 1 } }
"""),

    # ---- item 391 / issue #106: extern declarations and inverse slots ------
    # The accepting twins of the extern refusals pinned in REJECTED_PROGRAMS.
    # Each is a legal extern whose inverse slot must keep admitting: an
    # `emission` may declare `compensate`, an `acquire` must declare `undo`
    # (and that `undo` may name a declared `pure` extern or a builtin
    # constructor). `extern` declarations do not need a calling component, so
    # these are declaration-only programs — the narrowest input that reaches the
    # rule and nothing else.
    ("an emission extern declaring its optional compensate slot", """
extern pure fn log_unsent(n: Int) = @py { return None }
extern emission fn send(data: Str) -> Int compensate log_unsent(1) = @py { return 1 }
"""),
    ("an acquire extern whose undo is a declared pure extern", """
extern pure fn close_it(s: Socket) = @py { return None }
extern acquire fn listen(port: Int) -> Socket undo close_it(result) = @py { return port }
"""),
    ("an acquire extern whose undo is a builtin constructor", """
extern acquire fn listen(port: Int) -> Socket undo Ok(result) = @py { return port }
"""),
    ("an acquire extern with no return type and a legal inverse", """
extern pure fn g(h: Int) = @py { return None }
extern acquire fn f() undo g(1) = @py { return 1 }
"""),
    # ---- item 391 / issue #106: the service-operation head -----------------
    # The accepting half of each `_SOP_CLAUSES` pair: the clause in front of a
    # `Cache` whose `put` is declared `emission`, which the reference admits.
    # Every one of these drew `BAD|bad method signature in service Cache` from
    # the gate before this slice.
    *[(f"{label} is read", _sop(clause, _SOP_EMISSION_PUT, impl))
      for label, clause, impl in _SOP_CLAUSES],

    # ---- item 391 / issue #106: the shadowed module callable ---------------
    # The ACCEPTING twins of the callable-shadowing refusals below, and the
    # whole reason that scan is scoped to the CALL position. Every one of these
    # would be refused by a reader that fired on the mere coincidence of a name,
    # which is the false-rejection direction the gate may not err in.
    ("a binding sharing a callable's name that never calls it", """
fn make_row(id: Int, name: Str) -> Str { return name }
fn f(row: Str) -> Str {
  let name = row
  return make_row(1, name)
}
"""),
    ("a parameter sharing a callable's name that never calls it", """
fn name(row: Str) -> Str { return row }
fn f(name: Str) -> Str { return name }
"""),
    ("a bound name called only as a METHOD of a receiver", """
fn get(k: Str) -> Str { return k }
fn f(k: Str) -> Str {
  let m = Map.new()
  let get = k
  return m.get(get)
}
"""),
    ("a callable called in a fn that binds nothing of that name", """
fn helper(xs: List[Int]) -> Int { return xs.length() }
fn f() -> Int { return helper([1, 2, 3]) }
"""),
    ("a bound name called only as an OPTIONAL method of a receiver", """
fn length(s: Str) -> Int { return 1 }
fn f(m: Opt[Str]) -> Int {
  let length = 2
  let n = m?.length()
  return length
}
"""),
    # the component and `test` halves of the same scan, same precision.
    ("a method local sharing a callable's name that nothing calls", """
service Labeler { fn label() -> Str }
fn pick(fallback: Str) -> Str { return fallback }
component Picker provides labeler: Labeler {
  provide labeler {
    fn label() -> Str {
      let pick = "a"
      return pick
    }
  }
}
"""),
    ("a provide method named like a module fn beside a local of that name", """
service Labeler {
  fn pick() -> Str
  fn other() -> Str
}
fn pick(fallback: Str) -> Str { return fallback }
component Picker provides labeler: Labeler {
  provide labeler {
    fn pick() -> Str { return "a" }
    fn other() -> Str {
      let pick = "a"
      return pick
    }
  }
}
"""),
    ("a method parameter sharing a callable's name another method calls", """
service Labeler {
  fn label(pick: Str) -> Str
  fn other() -> Str
}
fn pick(fallback: Str) -> Str { return fallback }
component Picker provides labeler: Labeler {
  provide labeler {
    fn label(pick: Str) -> Str {
      let first = pick
      return first
    }
    fn other() -> Str { return pick("a") }
  }
}
"""),
    ("a test local sharing a callable's name that the test never calls", """
fn pick(fallback: Str) -> Str { return fallback }
test "pick" {
  let pick = "b"
  assert pick == "b"
}
"""),
    ("a callable bound in one test and called in another", """
extern pure fn parse_port(raw: Str) -> Int = @py { return int(raw) }
test "port" {
  let parse_port = 1
  assert parse_port == 1
}
test "port call" {
  assert parse_port("1") == 1
}
"""),
    ("a record field named like a callable the test calls", """
type Row = { pick: Str }
fn pick(fallback: Str) -> Str { return fallback }
test "pick" {
  let r = { pick: pick("b") }
  assert r.pick == "b"
}
"""),
    # the `=>` fence: a match ARM head is an identifier followed by `(` and must
    # not read as a call, or a bound name colliding with a constructor-shaped
    # module fn would be refused here and admitted by the reference.
    ("a match arm head that shares a module callable's name", """
fn Wrap(n: Int) -> Int { return n }
fn f(o: Opt[Int]) -> Int {
  let Wrap = 1
  return match o { Some(v) => v, None => Wrap }
}
"""),
    # ---- item 391 / issue #106: the provide-method rebind ------------------
    # The accepting twins of the method-local collision: a fresh method-local
    # name, a method PARAMETER that only coincides with another method's local,
    # and a component local read (never rebound) by the method that closes over
    # it. Refusing any of these would break the ordinary component shape.
    ("a provide method binding a name the component does not hold", """
service Cache { fn set(key: Str) }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn set(key) {
      let slot = key
      effect store.insert(slot, "v")
      undo   store.remove(slot)
    }
  }
}
"""),
    ("two provide methods binding the same fresh local", """
service Cache { fn set(key: Str)  fn put(key: Str) }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn set(key) {
      let slot = key
      effect store.insert(slot, "v")
      undo   store.remove(slot)
    }
    fn put(key) {
      let slot = key
      effect store.insert(slot, "w")
      undo   store.remove(slot)
    }
  }
}
"""),
    # ---- the transparent alias, across every declaration site the
    # provide-method type layer reads (docs/design/457) ----------------------
    # The corpus had no document that spelled `type X = <scalar>` and then used
    # X in a signature, so nothing held the gate to ERASING it. The reference
    # does erase it, which makes every position below an ordinary `Int`/`Str`
    # and the whole component legal; a gate that reads the alias as a type of
    # its own refuses all of them at once. This is an ACCEPTED program for that
    # reason — it is the false rejection, written down.
    ("a transparent alias through a service, a config field and a body", """
type Slot = Int
type Label = Str

service Shelf {
  fn at(i: Slot) -> Label
  fn width() -> Slot
}

component Rack provides shelf: Shelf {
  config { size: Slot = 3 }

  let rows = effect Map.new() undo rows.drop()

  provide shelf {
    fn at(i: Slot) -> Label {
      let names: List[Str] = ["a", "b", "c"]
      return names[i]
    }
    fn width() -> Slot { return 3 }
  }
}
"""),
    # ---- docs/design/457 T3b: returns on every path, the ADMITTING side ----
    # The direction this rule may not err in is the false alarm, so each shape
    # the reference ACCEPTS is here beside the refusal it neighbours. The
    # termination rule is conservative (JLS 14.21 / rust E0308), and each of
    # these is a body it must judge terminating.
    ("a fn with no declared return type need not return",
     "fn f(n: Int) {\n  let doubled = n * 2\n}\n"),
    ("an if/else whose arms both return", """
fn f(c: Bool) -> Int {
  if (c) { return 1 } else { return 2 }
}
"""),
    # `while (true)` with no `break` targeting it diverges, so the path never
    # reaches the end of the body (item 379).
    ("a while(true) with no targeting break", """
fn f() -> Int {
  while (true) {
    return 1
  }
}
"""),
    # a `break` in a NESTED loop belongs to that loop, so the outer
    # `while (true)` still diverges.
    ("a while(true) whose only break targets a nested loop", """
fn f() -> Int {
  while (true) {
    while (true) { break }
    return 1
  }
}
"""),
    ("a loop that may run zero times, followed by a return", """
fn f(xs: List[Int]) -> Int {
  for (x of xs) {
    if (x > 0) { return x }
  }
  return 0
}
"""),
    # an `else if` chain: `fb_scan` cannot model one, so the whole `fn` is
    # withheld rather than judged on a truncated body. The reference admits it,
    # and this is the case that proves the withholding is real.
    ("an else-if chain whose every arm returns", """
fn f(c: Bool) -> Int {
  if (c) { return 1 } else if (!c) { return 2 } else { return 3 }
}
"""),
    # a destructuring binder is the other `fb_scan` bail, and it sits BEFORE
    # the return here so a reader that dropped the tail would refuse.
    ("a destructuring binder ahead of the return", """
type R = { a: Int, b: Int }
fn f(r: R) -> Int {
  let { a, b } = r
  return a + b
}
"""),
    # ---- docs/design/457: what the name-RESOLUTION rule must NOT refuse -----
    # The accepting twins of the G1 read rows in REJECTED_PROGRAMS. Each names
    # one member of `callables` or one binder, and a rule that missed any of
    # them would refuse a program the reference admits.
    # issue #3657 accepting twin: per-scope G1 admits each provide method's OWN
    # binding, so the same name bound in both methods is admitted on both
    # engines.
    ("a name bound in both provide methods", """service Pair { fn first() -> Int
               fn second() -> Int }
component Holder provides pair: Pair {
  provide pair {
    fn first() {
      let tmp = 1
      return tmp
    }
    fn second() {
      let tmp = 2
      return tmp
    }
  }
}
"""),
    ("every callable universe member read by name", """
type Shape = Circle | Square
extern pure fn ext(n: Int) -> Int = @py { return n }
fn helper(n: Int) -> Int { return n }
fn f(p: Int) -> Int {
  let m = Map.new()
  let s = Some(p)
  let o = Ok(p)
  let e = Err("x")
  let n = None
  let sh = Circle
  let q = Square
  let h = helper(p)
  let x = ext(p)
  var t = 0
  for (v of [1, 2]) { t += v }
  return h + x + t
}
"""),
    # the reference writes `scope[name]` BEFORE it lowers the initialiser, so a
    # `let` may mention its own name and still resolve.
    ("a let whose initialiser mentions its own name", """
fn f(n: Int) -> Int {
  let n2 = n
  return n2
}
"""),
    # the host constructor roots, read through their own verbs.
    ("a host root used as a constructor receiver", """
fn f() -> Int {
  let p = Pool.open("u", 2)
  let j = Job.new()
  return 1
}
"""),
    # The iteration HEAD binds its item; it does not TYPE it. `every o in sub`
    # reads the head as a statement whose expression is a placeholder, and a
    # placeholder that IS a value (`IntLit("0")`) infers `Int`: the type walker
    # binds an untyped statement's name to its expression's type, so the item
    # became `Int` and `emit sink.write(o)` was refused T1 (`argument `v`
    # expects `Str`, got `Int`) — a refusal the reference does not draw, since
    # it leaves a plain `every`'s item deliberately untyped (lower.py
    # `_lower_stream_iter_step`). Nothing else in this program refuses, so the
    # pair is the pin; the item's type is the only thing in question.
    ("a plain every iteration's item stays untyped", """
service Sink { emission fn write(v: Str) -> Int }
component C requires sink: Sink {
  let src = effect Stream.source() undo src.close()
  let sub = subscribe src undo sub.close()
  every o in sub { emit sink.write(o) }
}
"""),
    # ---- docs/design/457 slice T3b: what the totality rules must NOT refuse -
    # The accepting twins of the match, alias and destructuring rows in
    # REJECTED_PROGRAMS. Each is one token away from a refusing neighbour
    # there, so a rule that over-reached would show up here as a false
    # rejection rather than as a silent admission nobody measures.
    ("a match that covers every case", """
type Status = Active | Retired

fn code(s: Status) -> Int {
  return match s {
    Active => 1,
    Retired => 2,
  }
}
"""),
    ("a catch-all arm covers the cases nothing names", """
type Status = Active | Retired | Pending

fn code(s: Status) -> Int {
  return match s {
    Active => 1,
    _ => 0,
  }
}
"""),
    # `Opt`/`Result` carry no `types` entry under their APPLIED spelling, so
    # the reference asks the exhaustiveness question of neither and nor does
    # the gate. A partial match over one must stay admitted.
    ("a partial match over an Opt draws no exhaustiveness verdict", """
fn f(o: Opt[Int]) -> Int {
  return match o {
    Some(v) => v,
    None => 0,
  }
}
"""),
    # an alias CHAIN that terminates is the whole point of the erasure; only a
    # cycle has no expansion.
    ("a terminating chain of transparent aliases", """
type Count = Int
type Tally = Count

fn f(t: Tally) -> Int {
  return t
}
"""),
    # `type Status = Pending` over an UNDECLARED head is a one-case nominal,
    # not an alias, so it is no cycle even though it names only itself-shaped
    # text.
    ("a one-case nominal is not an alias", """
type Status = Pending

fn f(s: Status) -> Int {
  return 1
}
"""),
    # destructuring a real record, nominal and structural alike.
    ("record destructuring of a nominal record", """
type Row = { id: Int, name: Str }

fn f(r: Row) -> Int {
  let { id, name } = r
  return id
}
"""),
    ("record destructuring of a structural record", """
fn f() -> Int {
  let pt = { x: 1, y: 2 }
  let { x, y } = pt
  return x
}
"""),
    # issue #3592: the applied generic instantiates (`Box[Int]` is `{v: Int}`),
    # so its real field binds and the field type flows.
    ("record destructuring of a generic record, real field", """
type Box[T] = { v: T }

fn f(b: Box[Int]) -> Int {
  let { v } = b
  return v + 1
}
"""),
    # ---- a scoped extern crossing a provide-method boundary (issue #1240) --
    # The documents this corpus did NOT have. `emit_caps_reach` seeded a
    # boundary-crossing extern with its own NAME, so `emission[db]` implemented
    # through `extern emission[db] fn pg_write` measured a crossing called
    # `pg_write` against a bound spelled `db` and refused a provider that was
    # exactly in bounds. Nothing here reached the path: every scoped extern in
    # the tree was either never provided through, or provided through a bound
    # that happened to name it, so both trees agreed vacuously while the seed
    # rules disagreed. These are the four shapes that make the agreement a
    # measurement — a scope REPLACES the name (docs/capabilities.md §2), so all
    # four admit on the reference and must admit here.
    ("a provider inside a scoped emission extern's own bound", """
extern emission[db] fn pg_write(t: Str) = @py { return }
service Worker { emission[db] fn go(t: Str) }
component W provides worker: Worker {
  provide worker { fn go(t) { emit pg_write(t) } }
}
"""),
    # the same crossing one `fn` hop away: the scope is what propagates through
    # the fixed point, so refactoring a body into a helper cannot move the
    # verdict.
    ("a scoped emission extern reached through a helper fn", """
extern emission[db] fn pg_write(t: Str) = @py { return }
fn wrapped(t: Str) { pg_write(t) }
service Worker { emission[db] fn go(t: Str) }
component W provides worker: Worker {
  provide worker { fn go(t) { emit wrapped(t) } }
}
"""),
    # a realm-style DOTTED token (item 343) is ONE capability, so the bound and
    # the crossing compare whole. Scraping idents out of the bracket would have
    # made this `net` and `edge` and left the bound unmet.
    ("a dotted capability token on an emission extern", """
extern emission[net.edge] fn ship(t: Str) -> Int = @py { return 1 }
service Sink { emission[net.edge] fn send(m: Str) }
component S provides sink: Sink {
  provide sink { fn send(m) { emit ship(m) } }
}
"""),
    # the `witnessed` half, which predates the emission one: a witnessed extern
    # crosses the same boundary (item 243) and seeds the same way, so
    # `witnessed[fs]` is the capability `fs` and not the capability `stash`,
    # which no service bound can name.
    ("a witnessed extern's declared scope meets a provide-method bound", """
type Stash = { id: Str }
extern witnessed[fs] fn stash(p: Str) -> Result[Stash, Str]
  undo unstash(result) = @py { return Ok({}) }
extern pure fn unstash(w: Stash) -> Bool = @py { return True }
service Worker { emission[fs] fn go(t: Str) }
component W provides worker: Worker {
  provide worker { fn go(t) { emit stash(t) } }
}
"""),
    # Control for the spawn-handle reach label (issue #1261): a bare
    # `emission` bound names no capability list at all, so the unnameable
    # crossing the label stands for is within it and both engines admit. The
    # accepting twin of the `emission[...]` documents in REJECTED_PROGRAMS —
    # a fix that refused every handle emit would land here.
    ("a bare emission bound covers a spawn-handle emit", """
service Kv { emission fn write(row: Str) -> Int }
service Task { emission fn go() -> Int }
service Sup { emission fn run() -> Int }
component Worker requires net: Kv provides task: Task {
  provide task { fn go() { emit net.write("x")  return 0 } }
}
component Supervisor requires net: Kv provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()
                           emit w.task.go()
                           return 0 } }
}
"""),
    # ---- item 309: `idempotent` in the extern modifier slot -----------------
    # The gate's extern reader had no case for the keyword, so every one of
    # these drew `BAD|expected fn after extern` on a program the reference
    # admits. Bare and keyed, with and without `deferred`, in either order, on
    # a scoped emission, and with a key whose type is an alias of `Str` (the
    # reference resolves aliases before the scalar check).
    ("item 309: the checked-in deferred idempotent fixture",
     (ROOT / "tests" / "fixtures" /
      "extern_idempotent_deferred.rvl").read_text(encoding="utf-8")),
    # issue #4010: a required stream read through a stage is admitted. The
    # bare heads the gate still refuses are in `_SUB_4010_BARE_CASES`.
    ("issue 4010: subscribe on a required stream through a stage",
     _SUB_4010.format(head="feed.take(5)")),
    ("issue 4010: subscribe on a required stream through a filter",
     _SUB_4010.format(head="feed.filter(o => o.n > 1)")),
    # issue #3985: what the block-scope rule must NOT refuse. A name read
    # inside the block that binds it, the same name bound in both arms, a
    # rebinding after the block, an arrow parameter and a match payload named
    # like a later block-local, and a bind used inside its own block.
    ("issue 3985: a let read inside its own if", _SCOPE_3985.format(body="""\
      if (ok) {
        let n = 1
        return n
      }
      return 0""")),
    ("issue 3985: the same name bound in both arms", _SCOPE_3985.format(body="""\
      if (ok) {
        let n = 1
        return n
      } else {
        let n = 2
        return n
      }""")),
    ("issue 3985: a name bound again after its if", _SCOPE_3985.format(body="""\
      if (ok) {
        let n = 1
      }
      let n = 2
      return n""")),
    ("issue 3985: an arrow parameter named like a later block-local",
     _SCOPE_3985.format(body="""\
      let f = (n: Int) => n + 1
      if (ok) {
        let n = f(1)
        return n
      }
      return f(2)""")),
    ("issue 3985: a loop element and a loop-local read inside the loop",
     _SCOPE_3985.format(body="""\
      var t = 0
      for (x of [1, 2]) {
        let n = x
        t = t + n
      }
      return t""")),
    ("issue 3985: a compare-and-set bind used inside its own if",
     _SCOPE_3985.format(body="""\
      if (ok) {
        let fresh = effect ledger.insert_if_absent("k", 2) undo ledger.remove("k")
        return fresh ? 1 : 0
      }
      return 0""")),
    ("issue 3985: a spawn handle used inside its own if",
     _SPAWN_3985.format(body="""\
      if (ok) {
        let w = effect spawn Worker with { } undo w.dispose()
        emit w.task.go()
      }
      return 0""")),
    # issue #4002: scripts the lifecycle model must NOT refuse. A defaulted
    # config field left out, a reload after `unload` and after `abort`, and a
    # key called while its provider is loaded, across two tests.
    ("issue 4002: a lifecycle script that reloads a component", """
service Counter { emission[mem] fn bump(by: Int) -> Int }
component Box provides counter: Counter {
  config { start: Int = 3, label: Str = "a" }
  provide counter { fn bump(by) { return by } }
}
lifecycle test "t" {
  load Box
  unload Box
  load Box with { label: "b" }
  let x = call counter.bump(1)
  assert x == 1
  abort
  load Box with { start: 2, label: "c" }
  call counter.bump(2)
  unload Box
  assert no_residue
}
"""),
    ("issue 4002: two lifecycle scripts over two components", """
service Kv { fn get(k: Str) -> Str }
service Front { fn ask(k: Str) -> Str }
component Store provides kv: Kv {
  provide kv { fn get(k) { return k } }
}
component Face requires kv: Kv provides front: Front {
  provide front { fn ask(k) { return kv.get(k) } }
}
lifecycle test "a" {
  load Store
  load Face
  let r = call front.ask("x")
  let s = call kv.get("y")
  assert r == "x" && s == "y"
  unload Face
  unload Store
}
lifecycle test "b" {
  load Store
  advance 5s
  call kv.get("z")
}
"""),
    # issue #4000: what the acquire-call rule must NOT refuse. The value read
    # in a test body (tests keep no value rule), and a parameter that shadows
    # the extern in a fn body.
    ("issue 4000: an acquire extern read as a value in a test body",
     _ACQ_4000 + """
test "t" {
  let f = open_h
  assert 1 == 1
}
"""),
    ("issue 4000: a parameter named like an acquire extern shadows it",
     _ACQ_4000 + """
fn user(open_h: Int) -> Int {
  return open_h
}
"""),
    # issue #3479: a parameter / `let` / arrow parameter named like a `deferred`
    # extern is that binding, not a read of the extern — admitted on both
    # engines (the reference's `bound` test, now ported to the gate's dfr walk).
    ("a parameter named like a deferred extern shadows it", """
extern emission deferred fn deliver(sink: Str, msg: Str) = @py { return }

fn f(deliver: Int) -> Int { return deliver }
"""),
    ("a let binding named like a deferred extern shadows it", """
extern emission deferred fn deliver(sink: Str, msg: Str) = @py { return }

fn f() -> Int {
  let deliver = 2
  return deliver
}
"""),
    ("item 309: a bare idempotent emission", _IDEM.format(mods="idempotent")),
    ("item 309: a keyed idempotent emission",
     _IDEM.format(mods="idempotent(key: id)")),
    ("item 309: keyed idempotent after deferred",
     _IDEM.format(mods="deferred idempotent(key: id)")),
    ("item 309: keyed idempotent before deferred",
     _IDEM.format(mods="idempotent(key: id) deferred")),
    ("item 309: an Int key", _IDEM.format(mods="idempotent(key: n)")),
    ("item 309: a Secret[Str] key, past the qualifier",
     _IDEM.format(mods="idempotent(key: s)")),
    ("item 309: a keyed idempotent scoped emission",
     _IDEM.replace("extern emission", "extern emission[net]")
     .format(mods="idempotent(key: id)")),
    ("item 309: a key typed by an alias of Str", "type Id = Str\n"
     + _IDEM.replace("id: Str", "id: Id").format(mods="idempotent(key: id)")),
    # ---- issue #1980: the undo restores the value the body read ------------
    # These are the ACCEPTING twins of the `g4 1980:` rows in REJECTED_PROGRAMS.
    # Before the gate learned the read-before-the-effect walk it refused every
    # one of them (the #1945 "must be its inverse" message), so the reference's
    # `inverse: table` and the gate's provenance had to be brought together.
    ("issue 1980: a match restoring the value the body read", _restoring()),
    ("issue 1980: a literal key read restored the same way",
     _restoring(read='let prev = store.get("a")',
                effect='store.insert("a", v)',
                undo=('match prev { Some(x) => store.insert("a", x), '
                      'None => store.remove("a") }'))),
    ("issue 1980: a write at another key between the read and the effect",
     _restoring(between='effect store.insert("j", "mid")\n'
                        'undo   store.remove("j")')),
    # issue #2640: the scalar presence flag plus a proven drop-last helper
    # keeps the inverse bounded; it does not retain the overwritten list.
    ("issue 2640: a computed inverse removes the appended list item",
     _APPEND2640),
    ("issue 2640: assignment binds the presence check",
     _append2640_assignment_presence()),
    # ---- issue #2403: the matching twins of the rows in REJECTED_PROGRAMS ----
    ("issue 2403: a generic record argument with the same type argument",
     _BOX2403 + _G2403 + "fn f(s: Box[Int]) -> Int { return g(s) }\n"),
    ("issue 2403: a nested generic record argument with the same type argument",
     _BOX2403 + "fn g(b: Box[Box[Int]]) -> Int { return 1 }\n"
     "fn f(s: Box[Box[Int]]) -> Int { return g(s) }\n"),
    ("issue 2403: a generic record compared with a record literal",
     _BOX2403 + "fn f(b: Box[Int]) -> Bool { return b == { v: 1 } }\n"),
]


# (name, source, expected tag). The message is compared too, via _agree; the
# reference's own text is the ground truth. Several are the documented
# `expected error` of a checked-in rejection fixture.
REJECTED_PROGRAMS = [
    # issue #3479: a bare deferred-extern value read in a fn body is still G4 —
    # the shadowing fix only excuses a name the body BINDS at the read.
    ("a bare deferred value read in a fn body", """
extern emission deferred fn deliver(sink: Str, msg: Str) = @py { return }

fn k() -> Int {
  let g = deliver
  return 0
}
""", "G4"),
    # ---- issue #4000: an `acquire` extern called in a fn or test body -------
    # The declared `undo` is registered by a teardown accumulator that a fn or
    # test body does not have, so the reference refuses the call (G4). The gate
    # ported only the `deferred` arm of that walk and admitted every one of
    # these. The last three pin what the same walk did not read: an `assert`
    # condition, and a `test` written right after another one.
    ("issue 4000: an acquire extern called in a test body", _ACQ_4000 + """
test "t" {
  let h = open_h("x")
  assert h.fd == 1
}
""", "G4"),
    ("issue 4000: an acquire extern called under an if in a test body",
     _ACQ_4000 + """
test "t" {
  if (1 == 1) {
    let h = open_h("x")
    assert h.fd == 1
  }
}
""", "G4"),
    ("issue 4000: an acquire extern called inside an arrow in a test body",
     _ACQ_4000 + """
test "t" {
  let f = (p: Str) => open_h(p)
  assert 1 == 1
}
""", "G4"),
    ("issue 4000: an acquire extern called in a fn body", _ACQ_4000 + """
fn user() -> Int {
  let h = open_h("x")
  return h.fd
}
""", "G4"),
    ("issue 4000: an acquire extern called in an assert condition",
     _ACQ_4000 + """
test "t" {
  assert open_h("x").fd == 1
}
""", "G4"),
    ("issue 4000: an acquire extern called in the second of two tests",
     _ACQ_4000 + """
test "one" { assert 1 == 1 }
test "two" {
  let h = open_h("x")
  assert h.fd == 1
}
""", "G4"),
    ("issue 4000: a deferred extern called in the second of two tests", """
extern emission deferred fn deliver(sink: Str, msg: Str) = @py { return }
test "one" { assert 1 == 1 }
test "two" { deliver("a", "b") }
""", "G4"),
    # ---- issue #4010: a subscribe head that names no stream ------------------
    ("issue 4010: subscribe on an undeclared name",
     _SUB_4010.format(head="nope"), "G1"),
    # ---- issue #3985: block scope in a provide method -----------------------
    # The gate resolved a bare name against every binding of the method body,
    # so a name bound inside an `if` arm stayed visible after the arm. The
    # reference resolves against the bindings in scope at the read (G1). One
    # row per binding form the issue names, then the neighbouring shapes.
    ("issue 3985: a plain let read after its if", _SCOPE_3985.format(body="""\
      if (ok) {
        let n = 1
      }
      return n"""), "G1"),
    ("issue 3985: a compare-and-set bind read after its if",
     _SCOPE_3985.format(body="""\
      if (ok) {
        let n = effect ledger.insert_if_absent("k", 2) undo ledger.remove("k")
      }
      return n ? 1 : 0"""), "G1"),
    ("issue 3985: a spawn handle used after its if",
     _SPAWN_3985.format(body="""\
      if (ok) {
        let w = effect spawn Worker with { } undo w.dispose()
      }
      emit w.task.go()
      return 0"""), "G1"),
    ("issue 3985: a let in the then arm read in the else arm",
     _SCOPE_3985.format(body="""\
      if (ok) {
        let n = 1
      } else {
        return n
      }
      return 0"""), "G1"),
    ("issue 3985: a let in a while body read after the loop",
     _SCOPE_3985.format(body="""\
      var i = 0
      while (i < 1) {
        let n = 1
        i += 1
      }
      return n"""), "G1"),
    ("issue 3985: a let in a nested if read in the outer arm",
     _SCOPE_3985.format(body="""\
      if (ok) {
        if (ok) {
          let n = 1
        }
        return n
      }
      return 0"""), "G1"),
    ("issue 3985: a name read ahead of its own let", _SCOPE_3985.format(body="""\
      let m = n
      let n = 1
      return m"""), "G1"),
    ("issue 3985: a let read as a call argument after its if",
     _SCOPE_3985.format(body="""\
      if (ok) {
        let n = 1
      }
      return [n].length"""), "G1"),
    # ---- issue #4002: the type of a lifecycle `load` config value ------------
    ("issue 4002: a config value of the wrong type in a lifecycle load", """
service Counter { emission[mem] fn bump(by: Int) -> Int }
component Box provides counter: Counter {
  config { start: Int }
  provide counter { fn bump(by) { return by } }
}
lifecycle test "t" {
  load Box with { start: "s" }
}
""", "T1"),
    # ---- issue #1728: an unbound realm placeholder ---------------------------
    # The reference binds `realm(?<name>)` before lowering and refuses an
    # unbound one by name; the gate takes no bindings, so it refuses every one,
    # with the same sentence. The second case puts a lowering refusal (G4) on a
    # LATER component: the placeholder refusal still wins on both sides, since
    # the binding runs before any of lowering does.
    ("an unbound realm placeholder", """service KV { fn get(k: Str) -> Str }
component Store provides kv: KV {
  isolate kv in realm(?tenant)
  provide kv { fn get(k) = k }
}
""", "G2"),
    ("an unbound realm placeholder ahead of a lowering refusal", """service KV { fn get(k: Str) -> Str }
service Bus { emission fn publish(topic: Str) }
component Store provides kv: KV {
  isolate kv in realm(?tenant)
  provide kv { fn get(k) = k }
}
component Z requires bus: Bus { effect bus.publish("x") undo bus.publish("y") }
""", "G2"),
    # The `realms(...)` route takes placeholders too (#1728, routes): the first
    # unbound leg is refused in list order, after any literal before it.
    ("an unbound realm placeholder in a route", """service KV { fn get(k: Str) -> Str }
service Api { fn read(k: Str) -> Str }
component Front requires kv: KV provides api: Api {
  isolate kv in realms("w1", ?b) strategy(round_robin)
  provide api { fn read(k) = kv.get(k) }
}
""", "G2"),
    ("an unbound route placeholder ahead of a route refusal", """service KV { fn get(k: Str) -> Str }
service Api { fn read(k: Str) -> Str }
component Front requires kv: KV provides api: Api {
  isolate kv in realms(?a, ?b) strategy(no_such_strategy)
  provide api { fn read(k) = kv.get(k) }
}
""", "G2"),
    # ---- issue #1897: `verified` in a provide method ------------------------
    # Only a witnessed effect may be verified there. The gate used to skip a
    # `verified` line whole and admit every one of these; the corpus documents
    # are tests/fixtures/verified_method_effect/, these are the edge controls.
    ("a verified method effect whose undo is on the next line", '''service W { fn put(k: Str) }
component C provides w: W {
  let store = effect Map.new() undo store.drop()
  provide w { fn put(k) {
      verified effect store.insert(k, "1")
        undo store.remove(k)
  } }
}''', "T1"),
    ("a let-bound verified method effect on a witnessed extern", _VERIFIED_WIT + '''service W { emission fn put(k: Str) }
component C provides w: W {
  provide w { fn put(k) {
      let r = verified effect put_w(k)
  } }
}''', "T1"),
    ("a let-bound verified call that is not an effect", '''service W { fn put(k: Str) }
component C provides w: W {
  let store = effect Map.new() undo store.drop()
  provide w { fn put(k) {
      let r = verified store.insert(k, "1")
  } }
}''', "T1"),
    ("verified emit in an activation body", '''service Bus { emission fn send(k: Str) }
component C requires bus: Bus {
  verified emit bus.send("a")
}''', "T1"),
    # ---- issue #1813: a module fn and an extern fn of one name --------------
    # The reference checks it once the program is otherwise admitted, so the
    # second case's G1 is what both sides report; the third puts the extern
    # second, and the refusal moves to the extern's line.
    ("a fn that reuses an extern's name", """extern pure fn f(x: Int) -> Int = @py { return x }
fn f(x: Int) -> Int { return x + 1 }
fn g() -> Int { return f(1) }
""", "G6"),
    ("any other refusal outranks a fn reusing an extern's name", """service S { fn g() -> Int }
component C provides s: S {
  provide s { fn g() = db.get() }
}
extern pure fn f(x: Int) -> Int = @py { return x }
fn f(x: Int) -> Int { return x + 1 }
""", "G1"),
    ("an extern that reuses a fn's name", """fn f(x: Int) -> Int { return x + 1 }
pub extern pure fn f(x: Int) -> Int = @py { return x }
""", "G6"),
    # ---- the qualified test heads, negative controls (item 391) ------------
    # Stepping over a test block must land on the NEXT declaration, not past
    # it: each of these puts a real refusal in the tail, so a step that
    # overshoots turns the program silently clean.
    ("an undeclared requirement after a lifecycle test", _QT_HEAD + '''
lifecycle test "cache reverts cleanly" {
  load PgDatabase with { url: "postgres://primary:5432/app" }
  unload PgDatabase
  assert no_residue
}
component UserCache provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn get(key) = store.get(key)
    fn put(key, value) {
      effect store.insert(key, value)
      undo   store.remove(key)
      emit db.execute("INSERT INTO cache_log VALUES (1)")
    }
  }
}
''', "G1"),
    ("an unmarked emission after a prop test", _QT_HEAD + '''
prop test "addition commutes" (a: Int, b: Int) {
  assert a + b == b + a
}
component Auditor requires db: Database {
  effect db.execute("CREATE TABLE audit (id INT)")
  undo   db.execute("DROP TABLE audit")
}
''', "G4"),
    # ---- the timer A1 prune, negative controls (item 170) ------------------
    # The prune is per-STATEMENT and only over the A1 pairing. An ordinary
    # activation-body `emit` reaching the same async op keeps its rule-1
    # refusal, and a timer body is still walked for every other verdict.
    ("a non-timer emit reaching an async op is still A1", '''
service Counter {
  fn count() -> Int
  emission async fn tick()
}
component AsyncCounter provides counter: Counter {
  let store = effect Map.new() undo store.drop()
  provide counter {
    fn count() = store.size()
    async fn tick() {
      let key = "tick"
      effect store.insert(key, "fired")
      undo   store.remove(key)
    }
  }
}
component Eager requires counter: Counter {
  emit counter.tick()
}
''', "A1"),
    ("a timer body reaching an undeclared key is still G1", '''
service Counter {
  fn count() -> Int
  emission fn tick()
}
component SyncCounter provides counter: Counter {
  let store = effect Map.new() undo store.drop()
  provide counter {
    fn count() = store.size()
    fn tick() {
      let key = "tick"
      effect store.insert(key, "fired")
      undo   store.remove(key)
    }
  }
}
component Heartbeat requires counter: Counter {
  every 10s { emit ghost.tick() }
}
''', "G1"),
    # item 350: two environment contracts cannot both be the exhaustive list of
    # what the host must inject, and an admission check against "the" contract
    # would silently check only one of them — so the link refuses the second.
    ("two boot components", """
service Env { fn a() -> Str }
service Env2 { fn b() -> Str }
boot component B1 provides e1: Env {
  config { x: Str }
  provide e1 { fn a() = config.x }
}
boot component B2 provides e2: Env2 {
  config { y: Str }
  provide e2 { fn b() = config.y }
}
""", "BOOT"),
    # ---- the fn-body TYPE layer (docs/design/457 T3a) ----------------------
    # The statement walk over a module `fn` body now carries a type environment
    # beside its binding scope: parameters at their declared types over the
    # program-wide declaration table, the written annotation at a `let`, and
    # the declared return as every `return`'s checking position. Each of these
    # was a `false-admit` in `tools/gate_reference_census.py` until it was, and
    # each is compared on TAG and MESSAGE here.
    ("t2 null in an expression", _fixture("t2_null_in_expression"), "T2"),
    ("t11 field read through an optional",
     _fixture("t11_field_through_opt"), "T1"),
    ("t12 index on a Str", _fixture("t12_str_index"), "T1"),
    ("t21 implicit Int -> Int32 narrowing at a return",
     _fixture("t21_int32_narrow_implicit"), "T1"),
    ("t22 mixed-width arithmetic", _fixture("t22_int32_width_mix"), "T1"),
    ("t23 remainder on Int32 operands", _fixture("t23_int32_remainder"), "T1"),
    ("t26 record update with a wrong field type",
     _fixture("t26_anon_record_update_wrong_type"), "T1"),
    ("t27 record update naming a field the literal has not",
     _fixture("t27_anon_record_update_undeclared_field"), "TYPE"),
    ("t28 bitwise on non-Int32 operands",
     _fixture("t28_bitwise_non_int32"), "T1"),
    ("t29 field read on an erased Any", _fixture("t29_field_read_on_any"), "T1"),
    ("t36 a Float literal outside binary64",
     _fixture("t36_float_literal_range"), "TYPE"),
    # the same erased-`Any` field read reached through a backend fixture rather
    # than a rejection fixture — the one census entry of this family with no
    # `examples/rejections/` name.
    ("dynamic reserved key: a field read on a json_parse result",
     (ROOT / "backends" / "typescript" / "tests" / "fixtures"
      / "dynamic_reserved_key.rvl").read_text(encoding="utf-8"), "T1"),
    # ---- calls and signatures (docs/design/457 T2b) ------------------------
    # The same walk resolves a CALL against a declaration: the signature table's
    # arity window and per-argument check (monomorphic by `compatible`, generic
    # by `unify` + `substitute`), the host stub surface, `_BUILTIN_SIG`, and the
    # four refusals the reference makes while LOWERING a method call rather than
    # while typing it.
    ("t10 a call at the wrong arity", _fixture("t10_call_arity"), "T1"),
    ("t15 a generic fn's result at a call site",
     _fixture("t15_generic_call_site"), "T1"),
    ("t25 an explicit [T] list turns the implicit heuristic off",
     _fixture("t25_explicit_tparam_heuristic_off"), "T1"),
    ("v2 a Map value's `set` against the map's V",
     _fixture("v2_map_set_value_mismatch"), "T1"),
    ("v2 a method a Map value's stdlib surface does not name",
     _fixture("v2_map_value_unknown_method"), "T1"),
    ("a literal zero divisor", _fixture("arith_zero_divisor"), "TYPE"),
    ("t24 a stdlib method on a receiver no constructor pins",
     _fixture("t24_opaque_receiver_builtin"), "HOST-METHOD"),
    ("a method the host stub surface does not name",
     _fixture("host_method_not_on_surface"), "HOST-METHOD"),
    ("g4 an extern undo slot's argument type",
     _fixture("g4_extern_undo_wrong_arg_type"), "T1"),
    # ---- arrows and function values (docs/design/457 T2c) ------------------
    # An arrow is an expression and item 75(a) settles which one: its body is
    # walked over the enclosing scope, its arity is exact whatever its
    # parameter types are, and a name written in its annotation is the
    # enclosing `fn`'s type parameter or an opaque nominal, never a fresh one.
    ("t17 an arrow body reaching through an optional",
     _fixture("t17_arrow_body_unchecked"), "T1"),
    ("t32 an arrow value's result in a position that cannot hold it",
     _fixture("t32_arrow_value_result_flows"), "T1"),
    ("t33 a call through an arrow value at the wrong arity",
     _fixture("t33_arrow_value_arity"), "T1"),
    ("t35 an arrow annotation is not quantified",
     _fixture("t35_arrow_annotation_not_quantified"), "T1"),
    # ---- optional chaining (docs/design/457 T2d) ---------------------------
    # `?.` requires an optional on its left; on a value that is always present
    # the short-circuit is dead syntax the strict tiers cannot render.
    ("t14 an optional chain on a non-optional",
     _fixture("t14_optional_chain_on_nonoptional"), "T1"),
    ("g4 emission not declared", _fixture("g4_emission_not_declared"), "G4"),
    ("g4 capability not declared", _fixture("g4_capability_not_declared"), "G4"),
    # issue #3485: a crossing `emit fs.ingest(...)` is covered by `fs` or by
    # `fs.ingest`, never by the token `Store.ingest` itself declares
    ("g4 dotted capability key", _fixture("g4_dotted_capability_key"), "G4"),
    ("g4 key dot verb covers only the verb it names", """
service Store { emission[fs.write] fn ingest(row: Str) -> Int
                emission[fs.write] fn purge() -> Int }
service Task { emission[fs.ingest] fn go() -> Int }
component Worker requires fs: Store provides task: Task {
  provide task {
    fn go() {
      emit fs.ingest("row")
      emit fs.purge()
      return 0
    }
  }
}
""", "G4"),
    # a key reached any other way (a fn whose extern declares it, a resolved
    # receiver whose op declares it) has no verb to name it by
    ("g4 key dot verb does not cover a key reached through a fn", """
extern emission[wire] fn host_poke(n: Int) -> Int = @py { return 1 }
fn helper(n: Int) -> Int { return host_poke(n) }
service Wire { emission fn take(most: Int) -> Int }
service Beat { emission[wire.take] fn beat() -> Int }
component Game requires wire: Wire provides b: Beat {
  provide b {
    fn beat() -> Int {
      let knocks = emit wire.take(512)
      let x = emit helper(1)
      return 0
    }
  }
}
""", "G4"),
    ("g4 key dot verb does not cover a key reached through a spawned receiver", """
service Wire { emission fn take(most: Int) -> Int }
service Task { emission[wire] fn run(p: Str) -> Int }
component Worker provides task: Task {
  provide task { fn run(p: Str) = 1 }
}
service Beat { emission[wire.take] fn beat() -> Int }
component Game requires wire: Wire provides b: Beat {
  provide b {
    fn beat() -> Int {
      let knocks = emit wire.take(512)
      let w = effect spawn Worker with { } undo w.dispose()
      let r = emit w.task.run("x")
      return 0
    }
  }
}
""", "G4"),
    ("g4 unmarked emission", _fixture("g4_unmarked_emission"), "G4"),
    ("a1 async extern in sync method",
     _fixture("a1_async_extern_sync_method"), "A1"),
    ("a1 async op via sync ternary",
     _fixture("a1_async_op_sync_ternary"), "A1"),
    # item 131 §3, the per-STATEMENT effect-composition rules the gate's
    # name-based async fence could not express (GHSA-p5c5-fhrh-6mqp): the exact
    # `await`/async pairing on a forward `effect`/`emit`, and a suspending
    # `undo`/`compensate` teardown. Each was a gate false-admit until the
    # statement carried its own `await` marker.
    ("a1 async effect not awaited",
     _fixture("a1_async_effect_not_awaited"), "A1"),
    ("a1 async emit step not awaited",
     _fixture("a1_async_emit_step_not_awaited"), "A1"),
    ("a1 await emit on sync emission",
     _fixture("a1_await_emit_sync"), "A1"),
    ("a1 effect await on sync acquisition",
     _fixture("a1_effect_await_sync"), "A1"),
    ("a1 async undo suspends",
     _fixture("a1_async_undo_suspends"), "A1"),
    ("a1 async compensate suspends",
     _fixture("a1_async_compensate_suspends"), "A1"),
    ("g2 provision conflict", _fixture("g2_provision_conflict"), "G2"),
    ("g4 multi-hop named-call chain", """extern emission fn audit_write(msg: Str) -> Int = @py { return 1 }
fn audit_log(msg: Str) -> Int { return audit_write(msg) }
fn write_through(key: Str) -> Int { return audit_log(key) }
service Cache { fn put(key: Str, value: Str) }
component LyingCache provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn put(key, value) {
      effect store.insert(key, value)
      undo   store.remove(key)
      let n = emit write_through(key)
    }
  }
}
""", "G4"),
    ("a1 transitively-colored fn in sync method", """extern emission async fn http_post(url: Str, body: Str) -> Str = @py { return url }
fn helper(u: Str) -> Str { return http_post(u, u) }
service Http { emission fn post(url: Str, body: Str) -> Str }
component Poster provides http: Http {
  provide http { fn post(url, body) = emit helper(url) }
}
""", "A1"),
    # G1: `db` is read but never declared in the requires row (fixture).
    ("g1 undeclared access", _fixture("g1_undeclared_access"), "G1"),
    # G1 in a provide-method body (not just setup): the receiver head resolves
    # to nothing declared, so the reference refuses it before the op.
    ("g1 undeclared receiver in method", """service Log { fn write(msg: Str) }
component Logger provides log: Log {
  provide log { fn write(msg) { emit db.execute(msg) } }
}
""", "G1"),
    # G3: Alpha and Beta each require what the other provides (fixture).
    ("g3 dependency cycle", _fixture("g3_dependency_cycle"), "G3"),
    # per-realm G2: same key, SAME realm — a conflict, and the realm is named
    # (fixture).
    ("g2 same-realm conflict", _fixture("v2_same_realm_conflict"), "G2"),
    # G1 bare CALL head: a single-case type declaration aliasing a builtin type
    # (`type Alias = Int`) binds a type, not a constructor — the reference's
    # `_case_table` never registers `Int` as a case (typecheck.py
    # `_is_type_expression`), so `Int("1")` draws the same "not a declared
    # requirement" G1 refusal a bare `nope()` does. The gate's `type_ctors` used
    # to collect every Upper-cased name a `type` declaration mentioned, admitting
    # this whole family; it now follows the same alias/variant split.
    # issue #1847: a builtin type head names the type rule (T1, "is a builtin
    # type, not a value"), not the "add `requires`" G1 it drew before
    ("g1 bare call of a builtin type aliased single-case",
     """type Alias = Int
service S { fn go() -> Int }
component C provides s: S {
  provide s { fn go() { let x = Int("1")   return 0 } }
}
""", "T1"),
    # G1 bare CALL head: a single-case type application (`type Rows = List[Row]`)
    # is an alias RHS too, so its head `List` is not a constructor.
    ("g1 bare call of a type-application alias head",
     """type Rows = List[Row]
service S { fn go() -> Int }
component C provides s: S {
  provide s { fn go() { let x = List(1)   return 0 } }
}
""", "T1"),
    # The accepting twin: in a MULTI-case variant the same builtin name IS a
    # registered case, so `Str("a")` resolves and both admit. (Held in the
    # ACCEPTED corpus below so a future over-eager fix cannot silently start
    # refusing it.)
    # ---- slice 3 ---------------------------------------------------------
    # G1 bare-value: an undeclared bare `Var` used as a value in a provide
    # method body (not a call/access head) — the reference's `_plain_body`
    # var-resolution refusal.
    ("g1 undeclared bare value in method", """service S { fn go() -> Int }
component C provides s: S {
  provide s { fn go() { let x = nope   return 0 } }
}
""", "G1"),
    # G1 bare-value: a required key is the service path, never a bare value —
    # using it bare is the same undeclared-access refusal.
    ("g1 required key used as a bare value", """service D { fn q(s: Str) -> Int }
service S { fn go() -> Int }
component C requires d: D provides s: S {
  provide s { fn go() { let x = d   return 0 } }
}
""", "G1"),
    # issue #3657: G1 is PER SCOPE for provide methods — a method sees its own
    # parameters and locals plus the activation bindings made before its
    # `provide` block, never a sibling method's. A local bound in `first` and
    # read in `second` is the same `is not a declared requirement of` refusal
    # the reference draws; a parameter of one method read in another is the
    # same. The accepting twin (bound in BOTH methods) is in ACCEPTED_PROGRAMS.
    ("g1 name bound in one provide method read in another", """service Pair { fn first() -> Int
               fn second() -> Int }
component Holder provides pair: Pair {
  provide pair {
    fn first() {
      let tmp = 1
      return tmp
    }
    fn second() {
      return tmp
    }
  }
}
""", "G1"),
    ("g1 parameter of one provide method read in another", """service Pair { fn first(x: Int) -> Int
               fn second() -> Int }
component Holder provides pair: Pair {
  provide pair {
    fn first(x) { return x }
    fn second() { return x }
  }
}
""", "G1"),
    # G1 bare-value in a SETUP body. The reference resolves a bare head the
    # same way wherever it stands — a setup statement's operand is not a
    # weaker position than a provide method's — so each of these is the one
    # `is not a declared requirement of` diagnostic, reached through a
    # different statement form. Every statement head that takes an expression
    # gets an entry, because the operand is walked per statement KIND and a
    # form nobody listed is a form nobody checks.
    ("g1 undeclared bare value in setup effect", """service S { fn go() -> Int }
component C requires s: S { effect nope }
""", "G1"),
    ("g1 undeclared bare value in setup emit", """service S { emission fn go() -> Int }
component C requires s: S { emit nope }
""", "G1"),
    ("g1 undeclared bare value in setup await", """service S { fn go() -> Int }
component C requires s: S { await nope }
""", "G1"),
    ("g1 undeclared bare value in a setup let", """service S { fn go() -> Int }
component C requires s: S { let x = effect nope }
""", "G1"),
    ("g1 undeclared bare value in a setup undo", """service S { fn go() -> Int }
component C requires s: S { effect s.go() undo nope }
""", "G1"),
    ("g1 undeclared bare value in a setup compensate", """service S { emission fn go() -> Int }
component C requires s: S { emit s.go() compensate nope }
""", "G1"),
    # G1 inside a TIMER body. `every`/`after` open a block of ordinary
    # statements, and the reference resolves their heads exactly as it does the
    # statements around them. A reader that steps over the block steps over
    # everything in it.
    ("g1 undeclared bare value in an every body", """service S { emission fn go() -> Int }
component C requires s: S { every 5s { emit nope } }
""", "G1"),
    ("g1 undeclared bare value in an after body", """service S { emission fn go() -> Int }
component C requires s: S { after 2m { emit nope } }
""", "G1"),
    # G1 under an `await` OPERAND. `await` is a keyword, so an operand that
    # opens with one stopped the expression grammar dead; the statement became
    # a skip and its heads were never resolved. A suspension is where a
    # component reaches outside itself, which makes it the last operand a gate
    # should decline to read.
    ("g1 undeclared head awaited in a let-effect", """service S { async fn go() -> Int }
component C requires s: S { let h = effect await nope() }
""", "G1"),
    ("g1 undeclared head awaited in an effect", """service S { async fn go() -> Int }
component C requires s: S { effect await nope() }
""", "G1"),
    # A1 passed_async: an async extern referenced as a function value in a
    # provide method — refused even when the method's op is declared `async`.
    ("a1 async extern used as a value (async method)",
     """extern emission async fn tick() -> Int = @py { return 1 }
service S { emission async fn go() -> Int }
component C provides s: S {
  provide s { async fn go() { let f = tick   return 0 } }
}
""", "A1"),
    # A1 passed_async: a transitively-colored fn referenced as a value.
    ("a1 colored fn used as a value", """extern emission async fn tick() -> Int = @py { return 1 }
fn helper() -> Int { return tick() }
service S { emission fn go() -> Int }
component C provides s: S {
  provide s { fn go() { let f = helper   return 0 } }
}
""", "A1"),
    # A1 passed_async: an async callable handed in as a call ARGUMENT is a value
    # use too.
    ("a1 async extern passed as an argument", """extern emission async fn tick(n: Int) -> Int = @py { return n }
service Db { emission fn exec(n: Int) -> Int }
service S { emission fn go() -> Int }
component C requires db: Db provides s: S {
  provide s { fn go() { emit db.exec(tick)   return 0 } }
}
""", "A1"),
    # A1 setup/activation async-reach: a setup body that reaches an async extern
    # cannot suspend a fiber.
    ("a1 setup body reaches an async extern", """extern emission async fn tick() -> Int = @py { return 1 }
service S { fn go() -> Int }
component C provides s: S {
  emit tick()
  provide s { fn go() { return 0 } }
}
""", "A1"),
    # G4 first-class emission value: a plain provider that hands an emission
    # callable off as a value reaches an emission (the value-use G4 evidence).
    ("g4 emission callable passed as a value", """extern emission async fn tick() -> Int = @py { return 1 }
service S { fn go() -> Int }
component C provides s: S {
  provide s { fn go() { let f = tick   return 0 } }
}
""", "G4"),
    # PRELUDE: an `isolate` after a setup effect is refused (fixture).
    ("prelude isolate after effect", _fixture("v2_isolate_after_effect"),
     "PRELUDE"),
    # PRELUDE: an `intercept` after a setup effect is refused.
    ("prelude intercept after effect", """service D { fn q(s: Str) -> Int }
service S { fn go() -> Int }
component C requires d: D provides s: S {
  let store = effect Map.new() undo store.drop()
  intercept d with { retries: 3 }
  provide s { fn go() { return 0 } }
}
""", "PRELUDE"),
    # PRELUDE: an `isolate` after the `provide` block is refused too.
    ("prelude isolate after provide", """service D { fn q(s: Str) -> Int }
service S { fn go() -> Int }
component C requires d: D provides s: S {
  provide s { fn go() { return 0 } }
  isolate d in realm("r1")
}
""", "PRELUDE"),
    # ---- slice 4 ---------------------------------------------------------
    # `intercept` metadata validation: an intercept on a key that is not a
    # declared requirement is the reference's G1 head-resolution refusal
    # (fixture — the exact message names the undeclared key and the component).
    ("intercept on an undeclared key (G1)",
     _fixture("v2_intercept_undeclared"), "G1"),
    # `intercept` on a PROVIDED key: a provision has nothing to intercept — the
    # reference refuses with its provision-specific wording (fixture).
    ("intercept on a provision (G1)",
     _fixture("v2_intercept_on_provision"), "G1"),
    # `intercept` uniqueness: the same key intercepted twice in one component.
    ("intercept twice on one key (G1)", """service D { fn q(s: Str) -> Int }
service S { fn go() -> Int }
component C requires d: D provides s: S {
  intercept d with { retries: 3 }
  intercept d with { retries: 4 }
  provide s { fn go() { return 0 } }
}
""", "G1"),
    # A1 await-outside-body: a SYNC provide method containing an `await` has no
    # in-flight window to suspend — refused (fixture).
    ("await in a sync provide method (A1)",
     _fixture("a1_await_in_method"), "A1"),
    # services-2.0 signature parity: a sync `fn` implementing an `async fn`
    # service op is refused — the async marker is part of the interface (fixture).
    ("async signature mismatch (A1)",
     _fixture("v2_async_signature_mismatch"), "A1"),
    # item 168 regression: the WHOLE component body on ONE source line. Before
    # the statement-reader fix the gate's line-based reader let the `let` line
    # swallow the trailing `isolate`/`provide`, so it ADMITTED while the
    # reference refuses PRELUDE. The reader now ends a run at a structural
    # boundary, so both refuse.
    ("single-line body: isolate after effect (PRELUDE)",
     'service D { fn q(s: Str) -> Int } service S { fn go() -> Int } '
     'component C requires d: D provides s: S { '
     'let store = effect Map.new() undo store.drop() '
     'isolate d in realm("r1") provide s { fn go() { return 0 } } }',
     "PRELUDE"),
    # ---- slice 5a: the arrow-color LEAK trio -----------------------------
    # `_refuse_leaky_arrow`: a sync-typed callback arrow that reaches an async
    # service operation carries no async color — the caller would receive an
    # unawaited suspension (the checked-in item-92 / finding-#21 fixture).
    ("a1 leaky arrow (sync-typed callback)",
     _fixture("a1_async_arrow_sync_type"), "A1"),
    # The same arrow passed into a SYNC parameter slot leaks, while its Async[T]
    # twin (in ACCEPTED_PROGRAMS) admits — the coercion model's two halves.
    ("a1 leaky arrow in a sync fn-parameter slot",
     """extern emission async fn tick(n: Str) -> Str = @py { return n }
fn apply(f: (Str) -> Str, x: Str) -> Str { return f(x) }
service S { emission async fn go() -> Str }
component C provides s: S {
  provide s { async fn go() { let r = apply(msgs => emit tick(msgs), "x")   return r } }
}
""", "A1"),
    # `_refuse_leaky_pure_arrow`: the module-fn twin — a sync arrow in a pure fn
    # body reaching an async callable (named, since pure fns have no req keys).
    ("a1 leaky arrow in a module fn (pure twin)",
     """extern emission async fn tick() -> Int = @py { return 1 }
fn holder(g: (Int) -> Int) -> Int { let h = x => tick()   return 0 }
service S { fn go() -> Int }
component C provides s: S { provide s { fn go() { return 0 } } }
""", "A1"),
    # module-fn first-class async value: an async callable referenced as a VALUE
    # in a module fn body — an arrow type carries no async color.
    ("a1 module fn uses an async callable as a value",
     """extern emission async fn tick() -> Int = @py { return 1 }
fn holder() -> Int { let f = tick   return 0 }
service S { fn go() -> Int }
component C provides s: S { provide s { fn go() { return 0 } } }
""", "A1"),
    # ---- slice 5b: the spawn/instance dimension --------------------------
    # capability attenuation (item 66): an activation-body spawn that grants a
    # child a boundary its spawner does not hold is widening — refused (the
    # checked-in fixture; `code="G4"`).
    ("g4 spawn widens a child's capability",
     _fixture("g4_spawn_widens_capability"), "G4"),
    # an unmarked emission reached THROUGH a spawn handle (`w.task.run`) must
    # still be `emit`-marked, exactly as a required-service emission (fixture).
    ("g4 unmarked emission through a spawn handle",
     _fixture("g4_unmarked_handle_emission"), "G4"),
    # G4/G6 spawn-emission bounds (decision 8): a PLAIN provide method spawning
    # an emitting target — the emission cannot escape the (absent) bound by
    # moving into a child.
    ("g4 plain method spawns an emitting target", """service Store { emission[kv] fn write(row: Str) -> Int }
service Task { emission[kv] fn go() -> Int }
service Sup { fn run() -> Int }
component Worker requires kv: Store provides task: Task {
  provide task { fn go() { emit kv.write("x")  return 0 } }
}
component Supervisor provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()  return 0 } }
}
""", "G4"),
    # G4/G6 spawn-emission bounds: an `emission[other]` method spawning a target
    # that emits outside its scope (`kv` ∉ {other}).
    ("g4 scoped method spawns a target that widens its caps", """service Store { emission[kv] fn write(row: Str) -> Int }
service Task { emission[kv] fn go() -> Int }
service Sup { emission[other] fn run() -> Int }
component Worker requires kv: Store provides task: Task {
  provide task { fn go() { emit kv.write("x")  return 0 } }
}
component Supervisor requires other: Store provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()  return 0 } }
}
""", "G4"),
    # ---- slice 6 (final) --------------------------------------------------
    # async coloring rule 2 (item 92 §3): a fn that CALLS its async-typed
    # parameter is colored; a SYNC method reaching it has no in-flight window.
    # Both `caller` (colored by rule 2) and `tick` (reached through the arrow)
    # are named, sorted — the message the reference computes.
    ("a1 rule-2 param-colored fn in a sync method", """extern emission async fn tick() -> Int = @py { return 1 }
fn caller(cb: () -> Async[Int]) -> Int { return cb() }
service S { emission fn go() -> Int }
component C provides s: S {
  provide s { fn go() { let r = caller(() => emit tick())   return 0 } }
}
""", "A1"),
    # code-less spawn-form: a spawn naming a component not in this composition
    # (`_lower_spawn`'s unknown-target refusal).
    ("spawn names an unknown component", """service Sup { fn run() -> Int }
component Supervisor provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Nope with { } undo w.dispose()  return 0 } }
}
""", "SPAWN"),
    # code-less spawn-form: an UNBOUND `effect spawn` in a provide method — a
    # spawn's teardown needs a handle to name (decision 2, bind-to-a-handle).
    ("unbound spawn in a method is refused", """service Task { fn go() -> Int }
component Worker provides task: Task { provide task { fn go() { return 0 } } }
service Sup { fn run() -> Int }
component Supervisor provides sup: Sup {
  provide sup { fn run() { effect spawn Worker with { } undo dispose()  return 0 } }
}
""", "SPAWN"),
    # code-less spawn-form: an UNBOUND `effect spawn` in an activation body.
    ("unbound spawn in a setup body is refused", """service Task { fn go() -> Int }
component Worker provides task: Task { provide task { fn go() { return 0 } } }
component Supervisor requires t: Task {
  effect spawn Worker with { } undo dispose()
}
""", "SPAWN"),
    # item 53: a `handoff` after an action is out of prelude order — the same
    # prelude rule `isolate`/`intercept` obey (classified PRELUDE).
    ("handoff after an effect is refused (prelude)", """service Kv { fn get(k: Str) -> Str }
component C provides kv: Kv {
  let store = effect Map.new() undo store.drop()
  handoff kv: Str
  provide kv { fn get(k) { return k } }
}
""", "PRELUDE"),
    # item 53: a `handoff` targets a key this component PROVIDES; a required
    # (non-provided) key has no state to hand off (code-less, classified HANDOFF).
    ("handoff on a non-provided key is refused", """service Kv { fn get(k: Str) -> Str }
component C requires kv: Kv {
  handoff kv: Str
  let v = effect kv.get("x") undo kv.get("x")
}
""", "HANDOFF"),
    # item 53: at most one `handoff` per component (one activation frame, one
    # state shape) — code-less, classified HANDOFF.
    ("two handoffs in one component are refused", """service Kv { fn get(k: Str) -> Str }
component C provides kv: Kv {
  handoff kv: Str
  handoff kv: Int
  provide kv { fn get(k) { return k } }
}
""", "HANDOFF"),
    # isolate target validation: `isolate` names a key from the component header
    # (a requirement or a provision); an undeclared key is refused (code-less,
    # the declared-wiring G1 family).
    ("isolate on an undeclared key is refused (G1)", """service Kv { fn get(k: Str) -> Str }
component C requires kv: Kv {
  isolate nope in realm("r1")
  let v = effect kv.get("x") undo kv.get("x")
}
""", "G1"),
    # isolate uniqueness: a key is pinned to one realm at most once (code-less,
    # classified G1).
    ("a key isolated twice is refused (G1)", """service Kv { fn get(k: Str) -> Str }
component C requires kv: Kv {
  isolate kv in realm("r1")
  isolate kv in realm("r2")
  let v = effect kv.get("x") undo kv.get("x")
}
""", "G1"),
    # ---- item 186: multi-realm routing validation (item 162) ---------------
    # The routing form's four own refusals, its undeclared-target G1, and the
    # link-time per-realm provider check. Each program is otherwise clean, so
    # the routing verdict is the only one the reference can reach.
    ("routing a provision is refused (ROUTE)",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  isolate api in realms("r1")
  provide api { fn go(k) { return kv.get(k) } }
}
""", "ROUTE"),
    ("routing an undeclared key is refused (G1)",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  isolate nope in realms("r1")
  provide api { fn go(k) { return kv.get(k) } }
}
""", "G1"),
    ("a pinned key cannot also be routed (ROUTE)",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  isolate kv in realm("r1")
  isolate kv in realms("r1", "r2")
  provide api { fn go(k) { return kv.get(k) } }
}
""", "ROUTE"),
    ("a key routed twice is refused (ROUTE)",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  isolate kv in realms("r1")
  isolate kv in realms("r2")
  provide api { fn go(k) { return kv.get(k) } }
}
""", "ROUTE"),
    ("an unknown routing strategy is refused (ROUTE)",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  isolate kv in realms("r1", "r2") strategy(round_robbin)
  provide api { fn go(k) { return kv.get(k) } }
}
""", "ROUTE"),
    ("a routed realm with no provider is refused (ROUTE)",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  isolate kv in realms("r1", "r9")
  provide api { fn go(k) { return kv.get(k) } }
}
""", "ROUTE"),
    ("a route after a provide block is refused (PRELUDE)",
     _ROUTE_PROVIDERS + """component Router requires kv: Kv provides api: Api {
  provide api { fn go(k) { return kv.get(k) } }
  isolate kv in realms("r1", "r2")
}
""", "PRELUDE"),

    # The G4 cluster PR #331 taught the reference to refuse. `crates/revl-gate`
    # is generated from `selfhost/lower.rvl`, so until these agreed the SHIPPED
    # gate admitted four programs the reference refuses — the fail-open
    # direction. The message is compared too (`_agree`), which is the point:
    # the crate promises its refusals are the reference's verbatim.
    ("g4 unmarked emission through an aliased spawn-handle provision",
     _fixture("g4_unmarked_alias_emission"), "G4"),
    # the sibling one indirection further (GHSA-wg4v-r47x-52p2 residual): the
    # provision flows into a service-typed arrow PARAMETER at the application.
    # Until the self-host followed it across the parameter binding the shipped
    # gate admitted this too — the fail-open direction, same as the alias was.
    ("g4 unmarked emission through a service-typed arrow parameter",
     _fixture("g4_arrow_param_emission"), "G4"),
    ("g4 host acquire in a provide-method let",
     _fixture("g4_method_host_acquire"), "G4"),
    ("g4 host acquire in a teardown slot",
     _fixture("g4_undo_host_acquire"), "G4"),
    # issue #1859: the undo of a host acquisition is not its release
    ("g4 host undo that is not the release",
     _fixture("g4_undo_not_release"), "G4"),
    # issue #1859 slice 3: the site undo of an extern acquire is not the
    # inverse its declaration names
    ("g4 extern undo that is not the declared inverse",
     _fixture("g4_extern_undo_not_declared"), "G4"),
    # issue #1945: a provide-method host write's undo is not its inverse
    ("g4 method write whose undo is not its inverse",
     _fixture("g4_method_write_not_inverse"), "G4"),
    # issue #1980: restoring the read is admitted, but only when the read IS
    # the one the rule asks for. Each of these keeps the #1945 refusal and the
    # refusal names the `match` form that would be admitted — so the two
    # engines have to agree on the clause, not merely on the tag.
    ("g4 1980: a defaulted read erases the Opt",
     _restoring(read="let prev = store.get(k) ?? []",
                undo="store.insert(k, prev)"), "G4"),
    ("g4 1980: a defaulted read under the match form",
     _restoring(read="let prev = store.get(k) ?? []"), "G4"),
    ("g4 1980: a plain restore of the Opt read",
     _restoring(undo="store.insert(k, prev)"), "G4"),
    ("g4 1980: a read from another handle",
     _restoring(read="let prev = other.get(k)"), "G4"),
    ("g4 1980: a read from another key",
     _restoring(read='let prev = store.get("j")'), "G4"),
    ("g4 1980: a write to this key between the read and the effect",
     _restoring(between='effect store.insert(k, "mid")\n'
                        'undo   store.remove(k)'), "G4"),
    ("g4 1980: a restore of a name no read bound",
     _restoring(read=None, undo="store.insert(k, p)"), "G4"),
    ("g4 1980: a read AFTER the effect",
     _restoring(read=None, undo="store.insert(k, p)",
                after="let later = store.get(k)"), "G4"),
    # issue #2640: the computed append is admitted only when the presence
    # proof, key and exact pure drop-last helper establish a bounded inverse.
    ("g4 2640: drop-last helper removes the wrong range",
     _APPEND2640.replace("return xs.slice(0, xs.length() - 1)",
                         "return xs.slice(1, xs.length())"), "G4"),
    ("g4 2640: presence flag is overwritten after its check",
     _APPEND2640.replace("let known = store.get(id) != None",
                         "var known = store.get(id) != None\n"
                         "      known = false"), "G4"),
    ("g4 2640: a defaulted read is not a presence check",
     _APPEND2640.replace("let known = store.get(id) != None",
                         "let known = (store.get(id) ?? []) != None"), "G4"),
    ("g4 2640: presence key differs from the restored key",
     _APPEND2640.replace("drop_last(store.get(id) ?? [])",
                         'drop_last(store.get("other") ?? [])'), "G4"),
    ("g4 2640: key is reassigned after the presence check",
     _append2640_reassigned_key(), "G4"),
    ("g4 2640: a same-key write intervenes after the presence check",
     _APPEND2640.replace(
         "      effect store.insert(id, (store.get(id) ?? []).push(msg))",
         "      effect store.insert(id, [\"between\"])\n"
         "      undo store.remove(id)\n"
         "      effect store.insert(id, (store.get(id) ?? []).push(msg))"),
     "G4"),
    ("g4 2640: a same-key effect nested under if breaks the append proof",
     _APPEND2640.replace(
         "      effect store.insert(id, (store.get(id) ?? []).push(msg))",
         "      if (msg != \"\") {\n"
         "        effect store.insert(id, [\"between\"]) undo store.remove(id)\n"
         "      }\n"
         "      effect store.insert(id, (store.get(id) ?? []).push(msg))"),
     "G4"),
    ("g4 host acquire in a component-reachable fn body",
     _fixture("g4_fn_body_host_acquire"), "G4"),
    # the same rule at the two positions no checked-in fixture occupies
    ("g4 host acquire in an emit expression", """
service S { fn go(u: Str) -> Int }
component C provides s: S {
  let m = effect Map.new() undo m.drop()
  provide s {
    fn go(u) {
      emit Pool.open(u, 1)
      return 1
    }
  }
}
""", "G4"),
    ("g4 host acquire wrapped inside an effect bracket's acquisition", """
fn wrap(x: Int) -> Int { return x }
service S { fn go(u: Str) -> Int }
component C provides s: S {
  let m = effect wrap(Pool.open("a", 1)) undo m.drop()
  provide s { fn go(u) = 1 }
}
""", "G4"),
    ("g4 host acquire in a compensation", """
service Out { emission fn add(u: Str) -> Int }
service S { emission fn go(u: Str) -> Int }
component C requires o: Out provides s: S {
  provide s {
    fn go(u) {
      emit o.add(u) compensate Pool.open(u, 1)
      return 1
    }
  }
}
""", "G4"),
    # A bare Upper-cased CALL head is not a host acquisition. The reference's
    # host branch is `head[:1].isupper() and ops and ops[0].args is not None`
    # (lower.py `_lower_postfix`) — it needs a `.method(...)` after the head, so
    # `Map.new()` takes it and `Row(k)` does not. The gate resolved every
    # Upper-cased head and admitted the whole family; both positions are pinned
    # here, a provide method and an activation body, because the two reach the
    # check down different paths.
    ("a bare Upper-cased call head in a method is undeclared (G1)", """
service Cache { fn put(k: Str, v: Str) }
component MemCache provides cache: Cache {
  provide cache {
    fn put(k, v) {
      let row = Row(k)
    }
  }
}
""", "G1"),
    ("a bare Upper-cased call head in an activation body is undeclared (G1)", """
service Log { fn note(m: Str) }
component Chatty requires log: Log provides out: Log {
  effect Audit()
  provide out { fn note(m) { let x = m } }
}
""", "G1"),
    # The G4 evidence list is DEDUPED, first-seen order — the reference collects
    # it through `_method_emissions`'s `note`, which carries a `seen` set. A
    # body crossing the same seam twice used to draw
    # "reaches `db.run`, `db.run`" from the gate and "reaches `db.run`" from the
    # reference: the same refusal, spelled differently, which is exactly what
    # `crates/revl-gate`'s byte-agreement promise forbids.
    ("G4 evidence names a repeated emission once", """
service Db { emission fn run(sql: Str) -> Int }
service Cache { fn put(k: Str) }
component Twice requires db: Db provides cache: Cache {
  provide cache {
    fn put(k) {
      emit db.run(k)
      emit db.run(k)
    }
  }
}
""", "G4"),
    # issue #285: FIRST refusal wins, inside one expression.
    #
    # `walk_expr`'s composite arms thread the accumulator through more than one
    # sub-walk, and `ac_refuse` overwrites `msg`/`tag` unconditionally, so a
    # refusal from the LEFT side was replaced by one from the RIGHT. The
    # reference raises on the first thing it reaches, and `crates/revl-gate`
    # promises its refusals are the reference's verbatim.
    #
    # The census surfaced this as a diagnostic naming a subject that reads like
    # a truncated identifier: a source holding `st|ore` has two undeclared
    # names, `st` and `ore`; the reference named `st` and the gate named `ore`,
    # so the reader searched for a symbol their program does not contain. One
    # case per unguarded arm — `Bin`, `Index`, `If` — because each threads the
    # accumulator differently and a guard on one is not a guard on the others.
    ("both operands of a binary op are undeclared: the LEFT one is named", """
service Kv { fn put(key: Str, value: Str) }
component C provides kv: Kv {
  provide kv {
    fn put(key, value) {
      let n = alpha | beta.drop()
    }
  }
}
""", "G1"),
    ("an index whose target and subscript are both undeclared names the target",
     """
service Kv { fn put(key: Str, value: Str) }
component C provides kv: Kv {
  provide kv {
    fn put(key, value) {
      let n = alpha[beta]
    }
  }
}
""", "G1"),
    ("a ternary with three undeclared arms names the condition", """
service Kv { fn put(key: Str, value: Str) }
component C provides kv: Kv {
  provide kv {
    fn put(key, value) {
      let n = alpha ? beta : gamma
    }
  }
}
""", "G1"),
    # The half of #285 that is not cosmetic. Here the clobbered refusal carries
    # a different TAG: the reference refuses the unmarked emission receiver
    # (G4), and the gate replaced it with the G1 from the right operand — so a
    # consumer switching on the refusal code was handed the wrong guarantee.
    # Both operand orders are pinned; only one of them was ever wrong, which is
    # precisely why the wrong one went unnoticed.
    ("an unmarked emission left of an undeclared name is still G4", """
service Kv { emission fn put(key: Str) -> Int }
service Api { fn go() -> Int }
component C requires kv: Kv provides api: Api {
  provide api {
    fn go() { return kv.put("a") + beta }
  }
}
""", "G4"),
    ("an undeclared name left of an unmarked emission is still G1", """
service Kv { emission fn put(key: Str) -> Int }
service Api { fn go() -> Int }
component C requires kv: Kv provides api: Api {
  provide api {
    fn go() { return beta + kv.put("a") }
  }
}
""", "G1"),
    # The clobber does not need two different tags to be wrong. Two unmarked
    # emissions in one expression are both G4, and the gate named the SECOND
    # one — the same verdict pointing at the wrong call. This is the census's
    # `msg-mismatch/G4` in a form that does not need a fuzzer to reach.
    ("two unmarked emissions in one expression name the first (G4)", """
service Db { emission fn run(sql: Str) -> Int }
service Bus { emission fn send(m: Str) -> Int }
service Api { fn go() -> Int }
component C requires db: Db, bus: Bus provides api: Api {
  provide api {
    fn go() { return db.run("a") + bus.send("b") }
  }
}
""", "G4"),
    # issue #285: FIRST refusal wins, inside one expression.
    #
    # `walk_expr`'s composite arms thread the accumulator through more than one
    # sub-walk, and `ac_refuse` overwrites `msg`/`tag` unconditionally, so a
    # refusal from the LEFT side was replaced by one from the RIGHT. The
    # reference raises on the first thing it reaches, and `crates/revl-gate`
    # promises its refusals are the reference's verbatim.
    #
    # The census surfaced this as a diagnostic naming a subject that reads like
    # a truncated identifier: a source holding `st|ore` has two undeclared
    # names, `st` and `ore`; the reference named `st` and the gate named `ore`,
    # so the reader searched for a symbol their program does not contain. One
    # case per unguarded arm — `Bin`, `Index`, `If` — because each threads the
    # accumulator differently and a guard on one is not a guard on the others.
    ("both operands of a binary op are undeclared: the LEFT one is named", """
service Kv { fn put(key: Str, value: Str) }
component C provides kv: Kv {
  provide kv {
    fn put(key, value) {
      let n = alpha | beta.drop()
    }
  }
}
""", "G1"),
    ("an index whose target and subscript are both undeclared names the target",
     """
service Kv { fn put(key: Str, value: Str) }
component C provides kv: Kv {
  provide kv {
    fn put(key, value) {
      let n = alpha[beta]
    }
  }
}
""", "G1"),
    ("a ternary with three undeclared arms names the condition", """
service Kv { fn put(key: Str, value: Str) }
component C provides kv: Kv {
  provide kv {
    fn put(key, value) {
      let n = alpha ? beta : gamma
    }
  }
}
""", "G1"),
    # The half of #285 that is not cosmetic. Here the clobbered refusal carries
    # a different TAG: the reference refuses the unmarked emission receiver
    # (G4), and the gate replaced it with the G1 from the right operand — so a
    # consumer switching on the refusal code was handed the wrong guarantee.
    # Both operand orders are pinned; only one of them was ever wrong, which is
    # precisely why the wrong one went unnoticed.
    ("an unmarked emission left of an undeclared name is still G4", """
service Kv { emission fn put(key: Str) -> Int }
service Api { fn go() -> Int }
component C requires kv: Kv provides api: Api {
  provide api {
    fn go() { return kv.put("a") + beta }
  }
}
""", "G4"),
    ("an undeclared name left of an unmarked emission is still G1", """
service Kv { emission fn put(key: Str) -> Int }
service Api { fn go() -> Int }
component C requires kv: Kv provides api: Api {
  provide api {
    fn go() { return beta + kv.put("a") }
  }
}
""", "G1"),
    # The clobber does not need two different tags to be wrong. Two unmarked
    # emissions in one expression are both G4, and the gate named the SECOND
    # one — the same verdict pointing at the wrong call. This is the census's
    # `msg-mismatch/G4` in a form that does not need a fuzzer to reach.
    ("two unmarked emissions in one expression name the first (G4)", """
service Db { emission fn run(sql: Str) -> Int }
service Bus { emission fn send(m: Str) -> Int }
service Api { fn go() -> Int }
component C requires db: Db, bus: Bus provides api: Api {
  provide api {
    fn go() { return db.run("a") + bus.send("b") }
  }
}
""", "G4"),

    # ---- item 391 / issue #106: extern declarations and inverse slots ------
    # Roadmap item 391's "remaining family" for the boundary surface. The
    # reference refuses each of these in `_lower_externs` (the `extern` line's
    # CLASS rules) or `_check_extern_undo` (the `undo`/`compensate` slot walk),
    # both code-less, so until this slice the gate raised no objection at all
    # and the census parked them in `no-objection-out-of-slice`. The first six
    # are the checked-in rejection fixtures; the rest are the family's message
    # shapes, kept inline because the corpus carries one fixture per shape.
    ("extern with no classification is G8", _fixture("v2_extern_unclassified"),
     "G8"),
    ("acquire extern with no undo", _fixture("v2_extern_acquire_no_undo"),
     "G4"),
    ("compensate slot binding an unbound result",
     _fixture("g4_extern_compensate_result"), "G4"),
    ("undo slot sees only the implicit result binding",
     _fixture("g4_extern_undo_param_not_in_scope"), "G4"),
    ("undo slot cannot call the extern itself",
     _fixture("g4_extern_undo_self_call"), "G4"),
    ("undo slot may only call a declared fn, extern, or host builtin",
     _fixture("g4_extern_undo_undeclared_fn"), "G4"),
    # a `pure` extern has no observable effect, so it has no inverse to declare;
    # `compensate` alone is already a refusal (the slot rule is per-class).
    ("pure extern cannot declare compensate", """
extern pure fn g(h: Int) = @py { return None }
extern pure fn f(x: Str) compensate g(1) = @py { return x }
""", "G4"),
    # an `emission` may declare `compensate` but never `undo` (its inverse would
    # be a second boundary crossing, which is what G5's teardown rule forbids).
    ("emission extern cannot declare undo", """
extern pure fn g(h: Int) = @py { return None }
extern emission fn f(x: Str) -> Int undo g(1) = @py { return 1 }
""", "G4"),
    # `compensate` is not a substitute for `acquire`'s mandatory `undo`: the
    # class rule fires before the slot rules are reached.
    ("acquire extern with compensate but no undo", """
extern pure fn g(h: Int) = @py { return None }
extern acquire fn f() -> H compensate g(1) = @py { return 1 }
""", "G4"),
    # the three slot shapes that need the DECLARATION read, not just the slot:
    # a `result` in a slot with no acquired value, an undeclared callee, and a
    # bare name with no binding at all.
    ("no-return extern refuses a `result` binding", """
extern pure fn g(h: Int) = @py { return None }
extern acquire fn f(x: Str) undo g(result) = @py { return 1 }
""", "G4"),
    ("a no-return extern's slot runs with no variables in scope", """
extern pure fn g(h: Int) = @py { return None }
extern acquire fn f(x: Str) undo g(q) = @py { return 1 }
""", "G4"),
    ("an extern slot must be a plain call", """
extern acquire fn f(x: Str) -> H undo obj.close(x) = @py { return 1 }
""", "G4"),
    # the walk is generic, so a refusal nested inside the slot expression's own
    # `match`/list sub-expressions is reached exactly as the reference reaches
    # it — and `path` is out of scope at either depth.
    ("an extern slot refusal inside a match arm", """
extern pure fn close(h: Int) = @py { return None }
extern acquire fn open_(p: Str) -> H undo close(match result { _ => p })
  = @py { return 1 }
""", "G4"),
    ("an extern slot refusal inside a list literal", """
extern pure fn close(h: Int) = @py { return None }
extern acquire fn open_(p: Str) -> H undo close([p][0]) = @py { return 1 }
""", "G4"),
    # ORDERING. `_lower_externs` finishes ONE declaration — its class rules, then
    # both slots — before it starts the next, so the winner is the first
    # declaration in SOURCE order, not the lowest line: here the first extern's
    # `undo` sits on line 4 while the second extern's class rule is on line 6.
    ("the first malformed extern in source order wins", """
extern acquire fn a() -> H
  undo ghost(1)
  = @py { return 1 }
extern pure fn p() -> Str undo ghost2(1) = @py { return "x" }
""", "G4"),
    # ...and a valid declaration before a malformed one does not mask it.
    ("a valid extern before a malformed one", """
extern pure fn g(h: Int) = @py { return None }
extern acquire fn good() -> H undo g(1) = @py { return 1 }
extern acquire fn bad() -> H = @py { return 1 }
""", "G4"),

    # ---- item 391 / issue #106: the fn-body BINDING DISCIPLINE (G1/G6) -------
    # `_lower_pure_stmt`'s scope rules over a module `fn` body, plus the
    # arrow-body write form the reference's PARSER refuses. All four are
    # code-less in the reference, so before this slice the gate raised no
    # objection and the census filed them as false-admits; they were pinned in
    # TYPE_LAYER_GAP below and have been struck from it. The first four are the
    # checked-in rejection fixtures; the rest are the family's remaining shapes.
    ("let reassignment", _fixture("v2_let_reassignment"), "G6"),
    ("compound assignment on a let",
     _fixture("v2_compound_assign_on_let"), "G6"),
    ("duplicate let in one straight-line scope",
     _fixture("v2_duplicate_let_block_scope"), "G6"),
    ("a closure assigning to a capture",
     _fixture("g6_closure_mutates_capture"), "G6"),
    # a PARAMETER is recorded not-mutable, so writing one is a `let`
    # reassignment and not an undeclared name.
    ("assignment to a parameter", """
fn f(p: Int) -> Int {
  p = 2
  return p
}
""", "G6"),
    # the same guard inside a nested block: the arm snapshots the enclosing
    # scope, so the outer `let` is still what the write lands on.
    ("let reassignment inside an if arm", """
fn f(c: Bool) -> Int {
  let n = 1
  if (c) { n = 2 }
  return n
}
""", "G6"),
    # a redeclaration INSIDE one arm collides, unlike two disjoint arms.
    ("duplicate let inside one if arm", """
fn f(c: Bool) -> Int {
  if (c) { let y = 1  let y = 2  return y }
  return 0
}
""", "G6"),
    # a loop binding shadows nothing already live, and draws the same
    # already-declared diagnostic a second `let` would.
    ("a for binding over a live name", """
fn f(xs: List[Int]) -> Int {
  let x = 1
  for (x of xs) { }
  return x
}
""", "G6"),
    # the assignment position also decides UNDECLARED: nothing bound `z`, so the
    # write is the reference's G1 fn-scope refusal (not the G6 half).
    ("assignment to a name nothing bound", """
fn f() -> Int {
  z = 2
  return 1
}
""", "G1"),
    # ---- docs/design/457: the name RESOLUTION half of G1 --------------------
    # `_lower_pure_expr`'s `ExprVar` arm: a READ must land in the fn's `scope`
    # or in `callables`. Both fixtures were pinned in TYPE_LAYER_GAP below and
    # have been struck from it.
    ("an undeclared name read in a return",
     _fixture("v2_undeclared_fn_var"), "G1"),
    ("an undeclared name read inside a template",
     _fixture("g1_template_undeclared"), "G1"),
    # the callee position is a name read like any other.
    ("a call to a name nothing declares", """
fn f() -> Int {
  return g()
}
""", "G1"),
    # an argument is walked after the callee, which is the reference's order.
    ("an undeclared name in an argument", """
fn g(n: Int) -> Int { return n }
fn f() -> Int {
  return g(missing)
}
""", "G1"),
    # a `var` binds the name for the rest of its block; the read AFTER the block
    # is the undeclared one, since a block never leaks a binding outward.
    ("a read of a name bound only inside a sibling block", """
fn f(c: Bool) -> Int {
  if (c) { let inner = 1 }
  return inner
}
""", "G1"),
    # an ADT case with no payload is a VALUE, not an undeclared name: the
    # reference's `_tagged_case` arm returns ahead of the resolver.
    # (the accepting twin lives in ACCEPTED_PROGRAMS.)
    #
    # a receiver-first list transform is SUGAR for its free function, so the
    # next name the reference resolves is that free function's — undeclared
    # here, exactly as the reference has it.
    ("a list transform whose free function nothing declares", """
fn f(xs: List[Int]) -> Int {
  let ys = xs.map(3)
  return 1
}
""", "G1"),
    # ---- item 391 / issue #106: the shadowed module callable (G6) ----------
    # `_refuse_callable_shadowing`. A body that BINDS a name and CALLS it while
    # a module `fn` or `extern` of that name is in scope has two readings, and
    # the tiers do not pick the same one. Code-less in the reference, so before
    # this slice the gate raised no objection and the census filed
    # `shadowed_module_fn_call` as a false-admit; it was pinned in
    # TYPE_LAYER_GAP below and has been struck from it.
    ("a binding that shadows a module fn it calls",
     _fixture("shadowed_module_fn_call"), "G6"),
    # the extern half: the diagnostic spells the kind, so a shadowed `extern`
    # must draw "module extern" and not "module function".
    ("a binding that shadows a module extern it calls", """
extern pure fn helper(n: Int) -> Int = @py { return n }
fn f(g: (Int) -> Int) -> Int {
  let helper = g
  return helper(1)
}
""", "G6"),
    # a PARAMETER is a binder too, and it is reported ahead of any later `let`.
    ("a parameter that shadows a module fn the body calls", """
fn helper(n: Int) -> Int { return n }
fn f(helper: (Int) -> Int) -> Int {
  return helper(1)
}
""", "G6"),
    # whole-body granularity, not per-block: the bind in one arm and the call
    # outside it is the same ambiguity.
    ("a bind in an if arm with the call outside it", """
fn helper(n: Int) -> Int { return n }
fn f(c: Bool, g: (Int) -> Int) -> Int {
  if (c) { let helper = g }
  return helper(1)
}
""", "G6"),
    # the same scan over a COMPONENT, which the reference walks whole: a
    # provide-method local that the method also calls (the shape of
    # tests/fixtures/lsp/navigation.rvl).
    ("a provide-method local that shadows a module fn the method calls", """
service Labeler { fn label() -> Str }
fn pick(fallback: Str) -> Str { return fallback }
component Picker provides labeler: Labeler {
  provide labeler {
    fn label() -> Str {
      let first = pick("b")
      let pick = first
      return pick
    }
  }
}
""", "G6"),
    # whole-component granularity: the call in one method, the bind in another.
    ("a method local that shadows a module fn another method calls", """
service Labeler {
  fn label() -> Str
  fn other() -> Str
}
fn pick(fallback: Str) -> Str { return fallback }
component Picker provides labeler: Labeler {
  provide labeler {
    fn label() -> Str { return pick("b") }
    fn other() -> Str {
      let pick = "a"
      return pick
    }
  }
}
""", "G6"),
    # a `for` element is a binder of the method body too.
    ("a method for element that shadows a module fn another method calls", """
service Labeler {
  fn label(xs: List[Str]) -> Str
  fn other() -> Str
}
fn pick(fallback: Str) -> Str { return fallback }
component Picker provides labeler: Labeler {
  provide labeler {
    fn label(xs: List[Str]) -> Str {
      var out = "a"
      for (pick of xs) { out = pick }
      return out
    }
    fn other() -> Str { return pick("b") }
  }
}
""", "G6"),
    # the same scan over a `test` body, the extern half first: a test written
    # right after the extern it shadows.
    ("a test local that shadows a module extern the test calls", """
extern pure fn parse_port(raw: Str) -> Int = @py { return int(raw) }
test "port" {
  let n = parse_port("1")
  let parse_port = n
  assert parse_port == 1
}
""", "G6"),
    ("a test local that shadows a module fn the test calls", """
fn pick(fallback: Str) -> Str { return fallback }
test "pick" {
  let first = pick("b")
  let pick = first
  assert pick == "b"
}
""", "G6"),
    # a prop test's generated parameter is a binder, reported on its own line.
    ("a prop-test parameter that shadows a module fn the body calls", """
fn pick(n: Int) -> Int { return n }
prop test "p" (a: Int,
               pick: Int) {
  assert pick(a) == a
}
""", "G6"),
    # a component is checked before a test, whichever is written first.
    ("a shadowing component written after a shadowing test", """
service Labeler { fn label() -> Str }
fn pick(fallback: Str) -> Str { return fallback }
fn other(fallback: Str) -> Str { return fallback }
test "first in source" {
  let a = other("b")
  let other = a
  assert other == "b"
}
component Picker provides labeler: Labeler {
  provide labeler {
    fn label() -> Str {
      let first = pick("b")
      let pick = first
      return pick
    }
  }
}
""", "G6"),
    # ---- item 391 / issue #106: the provide-method rebind (G6) -------------
    # `_check_rebind`'s component-scope arm: a method-local `let` reusing an
    # activation-body name is emitted with the SAME host-safe name as the
    # component local, so the local's declared inverse runs against the shadow
    # and the acquisition it was meant to release leaks. Also code-less, also
    # struck from TYPE_LAYER_GAP below.
    ("a method local shadowing a component local",
     _fixture("g6_method_local_shadows_component"), "G6"),
    # the earlier-METHOD-LOCAL arm: the scope grows as the body walk goes.
    ("a method local bound twice in one method body", """
service Cache { fn set(key: Str) }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn set(key) {
      let slot = key
      let slot = key.concat("!")
      effect store.insert(slot, "v")
      undo   store.remove(slot)
    }
  }
}
""", "G6"),
    # the method PARAMETER arm of the same rule.
    ("a method local shadowing the method's own parameter", """
service Cache { fn set(key: Str) }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn set(key) {
      effect store.insert(key, "v")
      undo   store.remove(key)
      let key = "k"
    }
  }
}
""", "G6"),
    # ---- item 391 / issue #106: the service-operation head -----------------
    # The refusing half: the same clause, same position, in front of a `Cache`
    # whose `put` is declared PLAIN. The reference's G4 names `put`, not the
    # clause, so a step that swallowed the `put` declaration would turn this
    # refusal into silence and the pair would red.
    *[(f"{label} does not swallow the next operation",
       _sop(clause, _SOP_PLAIN_PUT, impl), "G4")
      for label, clause, impl in _SOP_CLAUSES],
    # ---- docs/design/457 slice T1: the DECLARED-TYPE validation ------------
    # `lower.py::_validate_declared_types` -> `typecheck.check_type_wellformed`,
    # now decided natively: `selfhost/lower.rvl` `use`s the shared spelling
    # algebra in `selfhost/types.rvl` and runs it over every module `fn` and
    # `extern` signature and every config field, at the phase position the
    # reference gives it (the head of the same function that closes with the
    # config-is-data walk). `t6_bare_generic` was pinned in TYPE_LAYER_GAP
    # below and has been struck from it.
    ("a bare builtin generic as a fn return",
     _fixture("t6_bare_generic"), "T1"),
    ("a bare builtin generic as a fn parameter", """
fn f(x: List) -> Int {
  return 1
}
""", "T1"),
    # the walk recurses into type ARGUMENTS, so a well-formed head does not
    # excuse a malformed argument.
    ("a bare builtin generic nested in a type argument", """
fn f(x: Map[Str, Opt]) -> Int {
  return 1
}
""", "T1"),
    # the arity is checked in both directions, not just against zero.
    ("a builtin generic given too few arguments", """
fn f() -> Map[Str] {
  return Map.empty()
}
""", "T1"),
    ("a bare builtin generic as an extern parameter",
     'extern pure fn e(x: Result) -> Int = @py { return 1 }\n', "T1"),
    ("a bare builtin generic as an extern return",
     'extern pure fn e(x: Int) -> List = @py { return [] }\n', "T1"),
    # the POSITION-restricted heads. `Async[T]` is a value type nowhere, and an
    # async function type is a module `fn` parameter only (item 92) — so the
    # same spelling is refused on an extern and admitted on a module fn, which
    # is the pair that proves the flag is threaded and not hard-coded.
    ("a bare Async as a value type", """
fn f(x: Async[Str]) -> Int {
  return 1
}
""", "A1"),
    ("an async function type outside a module fn parameter",
     'extern pure fn e(cb: (Str) -> Async[Str]) -> Int = @py { return 1 }\n',
     "A1"),
    # issue #1151: the same two position refusals on a transparent type ALIAS's
    # right-hand side. `check_and_lower` runs `_resolve_type_aliases` one line
    # ahead of `_validate_declared_types` and checks each alias target as it
    # collects it, so the refusal is anchored at the ALIAS DECLARATION and the
    # arrow that uses the alias never reaches the rule C1 question at all. The
    # fixture carries that arrow, so the row would red on the arrow's own A1
    # wording if the phase were placed after the body walk instead of before it.
    ("an alias of Async[T] (fixture: refused at the declaration, not the arrow)",
     _fixture("a1_alias_of_async"), "A1"),
    ("an alias whose right-hand side is an async function type",
     'type Handler = (Str) -> Async[Str]\nfn f(x: Int) -> Int { return x }\n',
     "A1"),
    # the alias walk recurses through the spelling exactly as the signature walk
    # does, so `Async` nested inside an argument is refused too.
    ("an alias with Async nested in a type argument",
     'type Box = List[Async[Str]]\nfn f(x: Int) -> Int { return x }\n',
     "A1"),
    # the alias phase is ahead of the SIGNATURE phase, not a line-ordered peer:
    # the bad alias sits BELOW the bad extern return and still wins, which is
    # what `_resolve_type_aliases` running before `_validate_declared_types`
    # means. Were the two swapped, this row would report T1.
    ("a bad alias below a bad signature is still the alias",
     'extern pure fn e(x: Int) -> List = @py { return [] }\n'
     'type Later = Async[Str]\n',
     "A1"),
    # a config field asks the WELLFORMED question before the is-data one.
    ("a bare builtin generic as a config field", """service S { fn q(a: Str) -> Int }
component C provides s: S {
  config { n: Opt }
  provide s { fn q(a) { return 0 } }
}
""", "T1"),
    # ---- docs/design/457 §2.4: the component header's service-existence rule -
    # The reference resolves every `requires`/`provides` annotation against its
    # service table (`Env.__init__` for the requirements, `_lower_component`'s
    # `comp.provides` loop for the provisions) and refuses an unresolved one by
    # name. Both are here, plus the ORDER between them: the reference decides
    # every requirement before it reaches the provisions, so a component whose
    # two clauses both dangle is refused for its requirement.
    ("an undeclared service in requires",
     "component C requires s: S { }", "G1"),
    ("an undeclared service in provides",
     "component C provides s: S { }", "G1"),
    ("requires is decided before provides",
     "component C requires a: A provides b: B { }", "G1"),
    # the issue-346 harness candidate, verbatim: the STANDALONE question about a
    # component that requires a service the running composition provides. The
    # manifest arm of the same bytes is `test_the_manifest_gap_is_priced_not_hidden`.
    ("a candidate requiring an ambient-only service, standalone", """
service Cache { fn lookup(key: Str) -> Str }
component CacheLayer requires store: Store provides cache: Cache {
  provide cache { fn lookup(key) = store.get(key) }
}
""", "G1"),
    # ---- docs/design/457 T4b: the required-service member rule (A6) -------
    # `_component_req_call` / `_lower_postfix`'s `req` branch look the operation
    # up in the service the requirement resolves to and refuse an absent one by
    # name, before they count arguments or judge the emit marking. Both body
    # positions are here — a setup `effect` bracket (the `a6_method_not_in_service`
    # fixture's own shape) and a provide-method call — plus the ORDER against
    # G4: an absent operation cannot be an unmarked emission, so the A6 refusal
    # is what an `emission`-less name draws even under `emit`.
    ("an absent service operation in a setup effect bracket", """
service Database { fn query(sql: Str) -> Int }
component P requires db: Database {
  let n = effect db.execute("x") undo db.query("y")
}
""", "A6"),
    ("an absent service operation in a provide method", """
service Store { fn get(key: Str) -> Str }
service Cache { fn lookup(key: Str) -> Str }
component C requires store: Store provides cache: Cache {
  provide cache { fn lookup(key) = store.nonexistent(key) }
}
""", "A6"),
    ("an absent service operation under `emit` is A6, not G4", """
service Bus { emission fn publish(topic: Str) }
service Cache { fn put(key: Str) }
component C requires bus: Bus provides cache: Cache {
  provide cache { fn put(key) { emit bus.broadcast(key) } }
}
""", "A6"),
    # ---- docs/design/457 T3b: returns on every path (T1) -------------------
    # `_check_returns_on_every_path`, the last obligation `_lower_fns` runs for
    # a `fn`. Two messages, and which one fires is decided by whether the body
    # contains a `return` AT ALL — the fixtures are the reference's own
    # documented pair, and the shapes below are the rest of the rule.
    ("a declared return whose body never returns",
     _fixture("t8_missing_return"), "T1"),
    ("a declared return the trailing bare if can fall past",
     _fixture("t9_return_path_incomplete"), "T1"),
    # a bare `if` with no `else` may be skipped, so the path falls through.
    ("an if with no else", """
fn f(c: Bool) -> Int {
  if (c) { return 1 }
}
""", "T1"),
    # a `for` may run zero times and so terminates nothing.
    ("a for loop as the only returning path", """
fn f(xs: List[Int]) -> Int {
  for (x of xs) { return x }
}
""", "T1"),
    # a `while` whose condition is not the literal `true` may run zero times.
    ("a conditional while as the only returning path", """
fn f(c: Bool) -> Int {
  while (c) { return 1 }
}
""", "T1"),
    # `while (true)` with a `break` that TARGETS it may leave the loop and fall
    # through, so it does not terminate the path (item 379).
    ("a while(true) with a break targeting it", """
fn f() -> Int {
  while (true) {
    if (true) { break }
    return 1
  }
}
""", "T1"),
    # an `if`/`else` where only ONE arm returns.
    ("an if/else with only one returning arm", """
fn f(c: Bool) -> Int {
  if (c) { return 1 } else { let n = 2 }
}
""", "T1"),
    # the message quotes the DECLARED return spelling verbatim, arguments and
    # fn types included, so a renderer that normalised it would show here.
    ("the refusal quotes a generic return spelling", """
fn f(n: Int) -> Map[Str, Int] {
  let doubled = n * 2
}
""", "T1"),
    ("the refusal quotes a fn-type return spelling", """
fn f(n: Int) -> (Int) -> Int {
  let doubled = n * 2
}
""", "T1"),
    # the rule is per `fn` in DECLARATION order, and a clean `fn` ahead of the
    # refusing one must not move the anchor.
    ("the second fn is the one refused", """
fn g() -> Int {
  return 1
}
fn f() -> Int {
  let n = 2
}
""", "T1"),
    # The same iteration head, now with a real refusal in the program: the
    # unmarked emission the G4 walk must still reach (the loop body is read out
    # inline, so a reader that stepped over it would lose this too). The
    # reference draws ONE refusal here — the G4 — and naming the item `Int`
    # added a T1 that outranked it, which is the whole shape of the defect.
    ("an iteration body is still walked for its own refusal", """
service Sink { emission fn write(v: Str) -> Int }
service Api { fn go() -> Int }
component C requires sink: Sink provides api: Api {
  let src = effect Stream.source() undo src.close()
  let sub = subscribe src undo sub.close()
  every o in sub { emit sink.write(o) }
  provide api { fn go() { return sink.write("x") } }
}
""", "G4"),
    # ---- docs/design/457 slice T3b: totality and the declaration level ------
    # `_check_match_exhaustiveness` (both halves), `_resolve_type_aliases`'
    # cycle and `_lower_let_pattern_stmt`'s "requires a record" arms. All four
    # fixtures were pinned in TYPE_LAYER_GAP below and have been struck from it.
    ("a match arm naming a case the ADT does not declare",
     _fixture("t13_unknown_match_case"), "TYPE"),
    ("a match over a variant missing a case",
     _fixture("v2_match_nonexhaustive"), "T1"),
    # the plural sentence, which is a different string and not a join of the
    # singular one.
    ("a match missing two cases", """
type Status = Active | Retired | Pending

fn code(s: Status) -> Int {
  return match s {
    Active => 1,
  }
}
""", "T1"),
    # the unknown ARM outranks the missing cases: this program trips both and
    # the reference names the arm.
    ("an unknown arm outranks the missing cases", """
type Status = Active | Retired | Pending

fn code(s: Status) -> Int {
  return match s {
    Active => 1,
    Lapsed => 2,
  }
}
""", "TYPE"),
    # a payload arm binds a name; the case list is read past the payload's own
    # type spelling, so a payload type that happens to name another case would
    # otherwise join the declared list.
    ("a match over a variant with payloads misses one", """
type Row = { id: Int }
type Outcome = Ok(Row) | Invalid(Str)

fn describe(o: Outcome) -> Str {
  return match o {
    Ok(r) => "ok",
  }
}
""", "T1"),
    ("a type alias cycle", _fixture("t18_type_alias_cycle"), "TYPE"),
    # the one-element cycle, whose chain is the same name twice.
    ("a type alias that names itself", """
type Handle = Handle

fn open(h: Handle) -> Int {
  return 1
}
""", "TYPE"),
    # the expansion rewrites a type APPLICATION's ARGUMENTS under the same
    # stack, so a cycle that runs through one is still a cycle.
    ("a type alias cycle through a type application", """
type Handle = List[Ref]
type Ref = Handle

fn open(h: Handle) -> Int {
  return 1
}
""", "TYPE"),
    ("record destructuring of a list",
     _fixture("t5_destructure_nonrecord"), "TYPE"),
    ("record destructuring of a scalar", """
fn f(n: Int) -> Int {
  let { a } = n
  return 1
}
""", "TYPE"),
    # a DECLARED type whose `types` entry is a variant rather than a record.
    ("record destructuring of a declared variant", """
type Status = Active | Retired

fn f(s: Status) -> Int {
  let { a } = s
  return 1
}
""", "TYPE"),
    # issue #3592: the unknown-field arm, for a nominal record, a structural
    # record and an APPLIED GENERIC (the reference resolved the field table by
    # the full spelling `Box[Int]`, which is not a declared name, so it used
    # to admit these).
    ("record destructuring of a nominal record naming a missing field", """
type P = { x: Int }

fn f(p: P) -> Int {
  let { zz } = p
  return 0
}
""", "TYPE"),
    ("record destructuring of a structural record naming a missing field", """
fn f() -> Int {
  let r = { x: 1 }
  let { q } = r
  return 0
}
""", "TYPE"),
    ("record destructuring of a generic record naming a missing field", """
type Box[T] = { v: T }

fn f(b: Box[Int]) -> Int {
  let { z } = b
  return 0
}
""", "TYPE"),
    # ---- the `a host emission` reach label (issue #1254) -------------------
    # A G4 excess refusal THROUGH A HOST EXTERN. No document in the corpus had
    # this shape, so nothing measured the reach list on it, and the two engines
    # rendered it differently: the reference's `_method_emissions` notes
    # `a host emission` for an `emit` step that is not a required-key crossing
    # and the gate noted nothing, leaving
    #   reference:  … (reaching `a host emission`, `pg_write()`)
    #   gate:       … (reaching `pg_write()`)
    # Same tag, same offending token, both refusing — a divergence on the
    # MESSAGE half of the agreement alone, which is why the census (which sees
    # only the documents in the tree) reported no `msg-mismatch`.
    #
    # Here rather than in a dedicated test file on purpose. `REJECTED_PROGRAMS`
    # is what `gate_reference_census.load_corpus` reads and what
    # `test_rejected_programs_agree` compares byte for byte, so a document here
    # holds the two reach renderers together on tag AND message. The lane that
    # found this (issue #1240) kept its own out-of-bounds controls out of this
    # list precisely because the divergence was still open; with the label
    # carried, that constraint is lifted.
    #
    # The extern is UNSCOPED on purpose: an unscoped emission extern is its own
    # capability token under every reading of `_emitting_capabilities`, so the
    # offending token this message quotes does not depend on how a DECLARED
    # scope is seeded.
    ("a G4 excess through a host extern", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      emit pg_write(row)
      return 0
    }
  }
}
""", "G4"),
    # The plain-declaration half of the same crossing: the label lands in the
    # "reaches" list of the upper-bound refusal as well as the "(reaching …)"
    # tail of the capability one, and the two are rendered by different arms.
    ("a plain provider reaching a host extern", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
service Ledger { fn post(row: Str) -> Int }
component Bookkeeper provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      emit pg_write(row)
      return 0
    }
  }
}
""", "G4"),
    # Control 1: the same excess through a REQUIRED KEY. The crossing has a
    # wiring key to name, so neither engine notes the label — a renderer that
    # started spelling it on every emission would show up here.
    ("a G4 excess through a required key carries no host label", """
service Store { emission fn append(row: Str) -> Int }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper requires fs: Store provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      emit fs.append(row)
      return 0
    }
  }
}
""", "G4"),
    # Control 2: the same host extern, reached from an emit-marked BINDING.
    # `let receipt = emit pg_write(row)` is a binding whose value carries the
    # marker; the reference lowers it through its expression path and never
    # builds an `emit` step from it, so there is no label on either side. This
    # is the control a fix that labelled every emit-marked call would fail.
    ("an emit-marked binding carries no host label", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      let receipt = emit pg_write(row)
      return receipt
    }
  }
}
""", "G4"),
    # Control 3: a statement that REACHES the same extern through a helper. Its
    # marker sits on the helper call (every crossing carries one, issue #1437),
    # and it is a binding, not an emit step, so it draws `helper()` and nothing
    # more on both sides.
    ("a marked reach through a helper carries no host label", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
fn helper(row: Str) -> Int { return pg_write(row) }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      let receipt = emit helper(row)
      return receipt
    }
  }
}
""", "G4"),
    # ---- the reach order inside one statement (issue #1261) ----------------
    # `_method_emissions` notes a statement's evidence at the STATEMENT NODE,
    # because its `walk` runs over the body LIST and visits each statement dict
    # whole before recursing into it. At that one visit it notes the step's own
    # crossing, then `for name in sorted(calls & env.emitting_fns)` over the
    # names `_calls_in` collected from the WHOLE statement subtree, then the
    # names passed as VALUES, and only then the sub-nodes.
    #
    # Every G4 document above reaches at most one emitting name per statement,
    # so nothing in the corpus measured that sort, and the gate — which reaches
    # the names in SOURCE order as it walks — rendered the same refusal with the
    # same tag and the same offending tokens in a different reach order:
    #   reference:  … (reaching `audit_log()`, `pg_write()`)
    #   gate:       … (reaching `pg_write()`, `audit_log()`)
    # Both engines refuse; the divergence is on the MESSAGE half of item 391's
    # agreement, which is the half `test_rejected_programs_agree` compares and
    # `gate_reference_census.load_corpus` reads this list for.
    #
    # `pg_write` before `audit_log` in the source on purpose: the two orders are
    # each other's reverse, so a document written the other way round would
    # agree whether or not anything sorted.
    ("two host externs in one statement sort by name", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
extern emission fn audit_log(row: Str) -> Int = @py { return 0 }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      let r = emit pg_write(row) + emit audit_log(row)
      return r
    }
  }
}
""", "G4"),
    # The plain-declaration half: the same list is rendered by the upper-bound
    # arm ("reaches …"), which is a separate `g4_verdict` branch.
    ("two host externs in one statement sort by name, plain half", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
extern emission fn audit_log(row: Str) -> Int = @py { return 0 }
service Ledger { fn post(row: Str) -> Int }
component Bookkeeper provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      let r = emit pg_write(row) + emit audit_log(row)
      return r
    }
  }
}
""", "G4"),
    # An `emit` step and its `compensate` slot are ONE node on the reference and
    # TWO statements here (parser.rvl reads the compensation as its own `Stmt`),
    # so the sort runs across the pair — and the step's own crossing stays ahead
    # of it. A gate that sorted per STATEMENT rather than per node would draw
    # `fs.append`, `pg_write()`, `audit_log()` here.
    ("an emit step and its compensate slot sort as one node", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
extern emission fn audit_log(row: Str) -> Int = @py { return 0 }
service Store { emission fn append(row: Str) -> Int }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper requires fs: Store provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      emit fs.append(pg_write(row).to_str()) compensate audit_log(row).to_str()
      return 0
    }
  }
}
""", "G4"),
    # A required-key crossing reached DEEPER in the same statement lands after
    # the sorted names, because the reference notes it on the recursion into the
    # sub-node and the names at the statement node above it. The walk reaches
    # `un.revert` first, so a fix that only sorted the names among themselves,
    # in place, would leave `un.revert` ahead of them.
    ("a deeper required-key crossing follows the sorted names", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
extern emission fn audit_log(row: Str) -> Int = @py { return 0 }
service Store { emission fn append(row: Str) -> Int }
service Undo { emission fn revert(row: Str) -> Int }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper requires fs: Store, un: Undo provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      emit fs.append(row) compensate un.revert(pg_write(row).to_str() + audit_log(row).to_str())
      return 0
    }
  }
}
""", "G4"),
    # The same two names in a conditional: one statement, two branches, and the
    # reference still collects the subtree at the statement node.
    ("a conditional reaching two host externs sorts them", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
extern emission fn audit_log(row: Str) -> Int = @py { return 0 }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      let r = row == "x" ? emit pg_write(row) : emit audit_log(row)
      return r
    }
  }
}
""", "G4"),
    # Control 1: the same two externs in TWO statements. The sort is per node,
    # so the reference keeps them in source order here — `pg_write()` first.
    # A fix that sorted the whole accumulated list would fail on this one.
    ("two host externs in two statements keep source order", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
extern emission fn audit_log(row: Str) -> Int = @py { return 0 }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      let a = emit pg_write(row)
      let b = emit audit_log(row)
      return a + b
    }
  }
}
""", "G4"),
    # Control 2: an emit step and a compensate slot that cross REQUIRED KEYS.
    # Those labels are `<key>.<op>`, not names, so nothing is sorted and the
    # order is the walk's — a renderer that sorted every label would reverse it.
    ("a compensate slot through required keys keeps its order", """
service Store { emission fn append(row: Str) -> Int }
service Undo { emission fn revert(row: Str) -> Int }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper requires un: Undo, fs: Store provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      emit un.revert(row) compensate fs.append(row)
      return 0
    }
  }
}
""", "G4"),
    # Control 3: the same two externs passed as VALUES, one per statement. The
    # value labels are a second sorted group on the reference, and per node as
    # well, so these two also stay in source order.
    ("two host externs passed as values keep source order", """
extern emission fn pg_write(row: Str) -> Int = @py { return 0 }
extern emission fn audit_log(row: Str) -> Int = @py { return 0 }
service Ledger { emission[db] fn post(row: Str) -> Int }
component Bookkeeper provides ledger: Ledger {
  provide ledger {
    fn post(row) {
      let f = pg_write
      let g = audit_log
      return 0
    }
  }
}
""", "G4"),
    # ---- an `emit` through a spawn handle (issue #1261) --------------------
    # `_method_emissions` reads an `emit` step's head off `expr.target` and has
    # THREE arms: a required-key crossing names its wiring key, and everything
    # else notes `a host emission` plus the unnameable capability `*`. A spawn
    # handle's provision call is in that second arm — the handle's component is
    # a separate activation, so from this method's side there is no key to name.
    #
    # `handle_emit` recorded nothing, so a provide method whose only crossing
    # went through a handle carried an EMPTY reach and the G4 provider bound had
    # nothing to refuse. Where the spawn-emission bound refused the program on
    # its own the two engines still rendered different text, and where it did
    # not (the third document below) the gate raised no objection at all:
    #   reference:  … emits through an unnameable host boundary
    #                 (reaching `a host emission`)
    #   gate:       … but it spawns `Worker`, which emits through `net`
    #
    # The gate's wording names the component and its capability and reads
    # better, which is why the direction was decided before the fix rather than
    # after: it is not a rendering of the same verdict but a WEAKER one. It
    # resolves the crossing through the spawn graph to the child's own
    # capability, and that resolution is what let the third document through.
    ("a G4 excess through a spawn-handle emit", """
service Kv { emission fn write(row: Str) -> Int }
service Task { emission fn go() -> Int }
service Sup { emission[db] fn run() -> Int }
component Worker requires net: Kv provides task: Task {
  provide task { fn go() { emit net.write("x")  return 0 } }
}
component Supervisor requires net: Kv provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()
                           emit w.task.go()
                           return 0 } }
}
""", "G4"),
    # The plain-declaration half, rendered by the upper-bound arm.
    ("the plain half of a spawn-handle emit", """
service Kv { emission fn write(row: Str) -> Int }
service Task { emission fn go() -> Int }
service Sup {  fn run() -> Int }
component Worker requires net: Kv provides task: Task {
  provide task { fn go() { emit net.write("x")  return 0 } }
}
component Supervisor requires net: Kv provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()
                           emit w.task.go()
                           return 0 } }
}
""", "G4"),
    # Issue #1508: the provider bound reads a handle crossing at the op's
    # DECLARED scope, `net` here, which `Sup.run`'s `emission[db]` does not
    # cover. (The same program with `Sup.run` declared `emission[net]` is
    # admitted; it is in ACCEPTED_PROGRAMS.)
    ("a spawn-handle emit under a bound that misses the op's scope", """
service Kv { emission fn write(row: Str) -> Int }
service Task { emission[net] fn go() -> Int }
service Sup { emission[db] fn run() -> Int }
component Worker requires net: Kv provides task: Task {
  provide task { fn go() { emit net.write("x")  return 0 } }
}
component Supervisor requires net: Kv provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()
                           emit w.task.go()
                           return 0 } }
}
""", "G4"),
    # The provision ALIAS spelling of the same crossing (`let t = w.task`),
    # which `alias_call` resolves to the same handle op. The reference resolves
    # it the same way (`Env.provision_locals`), so it draws the same message.
    ("a spawn-handle emit through a provision alias", """
service Kv { emission fn write(row: Str) -> Int }
service Task { emission fn go() -> Int }
service Sup { emission[db] fn run() -> Int }
component Worker requires net: Kv provides task: Task {
  provide task { fn go() { emit net.write("x")  return 0 } }
}
component Supervisor requires net: Kv provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()
                           let t = w.task
                           emit t.go()
                           return 0 } }
}
""", "G4"),
    # Control 1: the same composition with NO handle emit in the body. The
    # crossing is the spawn alone, both engines render the spawn-emission bound,
    # and a fix that noted the label on the spawn rather than on the emit step
    # would change this message.
    ("a spawn with no handle emit draws the spawn-bound verdict", """
service Kv { emission fn write(row: Str) -> Int }
service Task { emission fn go() -> Int }
service Sup { emission[db] fn run() -> Int }
component Worker requires net: Kv provides task: Task {
  provide task { fn go() { emit net.write("x")  return 0 } }
}
component Supervisor requires net: Kv provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()

                           return 0 } }
}
""", "G4"),
    # Control 2: `let r = emit w.task.go()` binds an emit-marked VALUE. Since
    # issue #1508 both engines read it at the op's declared scope wherever it
    # is written (`*` here, a bare op), so the body's own crossing refuses it,
    # exactly as the step form above.
    ("an emit-marked binding through a handle notes no label", """
service Kv { emission fn write(row: Str) -> Int }
service Task { emission fn go() -> Int }
service Sup { emission[db] fn run() -> Int }
component Worker requires net: Kv provides task: Task {
  provide task { fn go() { emit net.write("x")  return 0 } }
}
component Supervisor requires net: Kv provides sup: Sup {
  provide sup { fn run() { let w = effect spawn Worker with { } undo w.dispose()
                           let r = emit w.task.go()
                           return 0 } }
}
""", "G4"),
    # ---- item 309: the `idempotent` validity block, in its reference order --
    # Emission-only, then a keyed role must name a declared parameter whose
    # type is a serializable scalar. The class rules come first, so an
    # idempotent emission with an `undo` meets the class rule. Each was a
    # parse `BAD` from the gate before the modifier was read.
    ("item 309: an acquire extern declared idempotent", """type H = opaque
extern pure fn shut(h: H) = @py { return }
extern acquire idempotent fn grab(n: Int) -> H undo shut(result) = @py { return 1 }
service Ops { fn ping() -> Int }
component C provides ops: Ops {
  provide ops { fn ping() = 1 }
}
""", "G4"),
    ("item 309: a pure extern declared idempotent", """
extern pure idempotent fn f(n: Int) -> Int = @py { return 1 }
service Ops { fn ping() -> Int }
component C provides ops: Ops {
  provide ops { fn ping() = 1 }
}
""", "G4"),
    ("item 309: a witnessed extern declared idempotent", """
type Stash = { path: Str }
type FsError = { code: Str }
extern pure fn unstash(w: Stash) -> Unit = @py { return }
extern witnessed[fs] idempotent fn stash(p: Str) -> Result[Stash, FsError] undo unstash(result) = @py { return }
service Ops { fn ping() -> Int }
component C provides ops: Ops {
  provide ops { fn ping() = 1 }
}
""", "G4"),
    ("item 309: an idempotent emission with an undo meets the class rule", """
extern pure fn back(n: Int) = @py { return }
extern emission idempotent fn go(n: Int) -> Int undo back(result) = @py { return 1 }
service Ops { fn ping() -> Int }
component C provides ops: Ops {
  provide ops { fn ping() = 1 }
}
""", "G4"),
    ("item 309: a key naming no parameter",
     _IDEM.format(mods="idempotent(key: nope)"), "G4"),
    ("item 309: a key naming no parameter, after deferred",
     _IDEM.format(mods="deferred idempotent(key: nope)"), "G4"),
    ("item 309: a key on an extern with no parameters", """
extern emission idempotent(key: k) fn go() = @py { return }
service Ops { fn ping() -> Int }
component C provides ops: Ops {
  emit go()
  provide ops { fn ping() = 1 }
}
""", "G4"),
    ("item 309: a key whose type is not a scalar",
     _IDEM.format(mods="deferred idempotent(key: xs)"), "G4"),
    ("item 309: a key typed by an alias of a list", """type Ids = List[Str]
extern emission idempotent(key: ids) fn go(ids: Ids) = @py { return }
service Ops { fn ping() -> Int }
component C provides ops: Ops {
  emit go([])
  provide ops { fn ping() = 1 }
}
""", "G4"),
    # ---- issue #2403: two applied generic records meet by type argument -----
    ("issue 2403: a generic record argument with the wrong type argument",
     _BOX2403 + _G2403 + "fn f(s: Box[Str]) -> Int { return g(s) }\n", "T1"),
    ("issue 2403: a generic record let with the wrong type argument",
     _BOX2403 + "fn f(s: Box[Str]) -> Int {\n  let t: Box[Int] = s\n  return 1\n}\n", "T1"),
    ("issue 2403: a generic record return with the wrong type argument",
     _BOX2403 + "fn f(s: Box[Str]) -> Box[Int] { return s }\n", "T1"),
    ("issue 2403: a nested generic record argument with the wrong type argument",
     _BOX2403 + "fn g(b: Box[Box[Int]]) -> Int { return 1 }\n"
     "fn f(s: Box[Box[Str]]) -> Int { return g(s) }\n", "T1"),
    # ---- issue #2842: a budget-free emission extern cannot escape as a value
    ("issue 2842: an emission extern bound to a local is refused", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let f = send return f("x") } }
}
""", "G4"),
    ("issue 2842: an emission extern passed to a function parameter is refused", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
fn apply(f: (Str) -> Int, x: Str) -> Int { return f(x) }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { return apply(send, "x") } }
}
""", "G4"),
    ("issue 2842: a helper cannot return an emission extern value", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
fn get_send() -> (Str) -> Int { return send }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops {
    fn invoke() {
      let f = get_send()
      let first = f("one")
      return f("two")
    }
  }
}
""", "G4"),
    ("issue 2842: a helper reaching an emission cannot escape as a value", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
fn bill(x: Str) -> Int { return send(x) }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let f = bill return f("x") } }
}
""", "G4"),
    ("issue 2842: an arrow cannot capture an emission extern value", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops {
    fn invoke() {
      let get_send = () => send
      let f = get_send()
      return f("x")
    }
  }
}
""", "G4"),
    ("issue 2842: an emission extern stored in a record field is refused", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let r = { f: send } let g = r.f return g("x") } }
}
""", "G4"),
    ("issue 2842: an emission extern stored in a list is refused", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let fs = [send] return fs[0]("x") } }
}
""", "G4"),
    ("issue 2842: an arrow in a fn body that calls an emission is refused", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
fn h() -> (Str) -> Int { return (x: Str) => send(x) }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let f = emit h() return f("x") } }
}
""", "G4"),
    ("issue 2842: an arrow reaching an emission through a helper is refused", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
fn bill(x: Str) -> Int { return send(x) }
fn h() -> (Str) -> Int { return (x: Str) => bill(x) }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let f = emit h() return f("x") } }
}
""", "G4"),
    # ---- issue #2834: the same rule over an extern with a declared ceiling
    ("issue 2834: a budgeted emission extern bound to a local is refused", """
extern emission[net(calls=1)] fn call(x: Str) -> Int = @py { return 1 }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let f = call return f("a") } }
}
""", "G4"),
    ("issue 2834: a helper reaching a budgeted emission used as a value is refused", """
extern emission[net(calls=1)] fn call(x: Str) -> Int = @py { return 1 }
fn h(x: Str) -> Int { return call(x) }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let g = h return g("a") } }
}
""", "G4"),
    ("issue 2834: a budgeted emission passed to a function-typed argument is refused", """
extern emission[net(calls=1)] fn call(x: Str) -> Int = @py { return 1 }
fn apply(f: (Str) -> Int, x: Str) -> Int { return f(x) }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let r = apply(call, "a") return r } }
}
""", "G4"),
    ("issue 2834: a module fn returning a budgeted emission under emit is refused", """
extern emission[net(calls=1)] fn call(x: Str) -> Int = @py { return 1 }
fn get() -> (Str) -> Int { return call }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let f = emit get() return f("a") } }
}
""", "G4"),
    ("issue 2834: a module fn returning a budgeted emission without emit is refused", """
extern emission[net(calls=1)] fn call(x: Str) -> Int = @py { return 1 }
fn get() -> (Str) -> Int { return call }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let f = get() return f("a") } }
}
""", "G4"),
    ("issue 2834: a module fn binding a budgeted emission locally is refused", """
extern emission[net(calls=1)] fn call(x: Str) -> Int = @py { return 1 }
fn go(x: Str) -> Int { let f = call return f(x) }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { return emit go("a") } }
}
""", "G4"),
    ("issue 2834: a budgeted emission value in a compensate slot is refused", """
service Db { emission fn execute(q: Str) -> Int }
extern emission[net(calls=1)] fn call(x: Str) -> Int = @py { return 1 }
fn apply(f: (Str) -> Int, x: Str) -> Int { return f(x) }
service Ops { emission fn invoke() -> Int }
component C requires db: Db provides ops: Ops {
  provide ops { fn invoke() { emit db.execute("r") compensate apply(call, "r") return 0 } }
}
""", "G4"),
    # ---- issue #2834: a binding of the extern's name shadows it only where
    # it is in scope (the reference's lexical `scope`), not anywhere in the
    # component
    ("issue 2834: a parameter or a let of another method does not shadow an emission value", """
extern emission[net(calls=1)] fn send(x: Str) -> Int = @py { return 1 }
fn apply(f: (Str) -> Int, x: Str) -> Int { return f(x) }
service Ops { emission fn a(send: Int) -> Int
  emission fn c() -> Int
  emission fn b() -> Int }
component C provides ops: Ops {
  provide ops {
    fn a(send) { return send }
    fn c() { let send = 1 return send }
    fn b() { return apply(send, "x") }
  }
}
""", "G4"),
    ("issue 2834: a closed block, a finished loop or a later let does not shadow an emission value", """
extern emission[net(calls=1)] fn send(x: Str) -> Int = @py { return 1 }
fn apply(f: (Str) -> Int, x: Str) -> Int { return f(x) }
service Ops { emission fn a(send: Int) -> Int
  emission fn b() -> Int }
component C provides ops: Ops {
  provide ops {
    fn a(send) { return 0 }
    fn b() {
      if (true) { let send = 1 }
      for (send of [1]) { }
      let r = apply(send, "x")
      let send = 2
      return r
    }
  }
}
""", "G4"),
    ("issue 2842: a sync arrow cannot wrap an async-typed parameter", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
extern emission async fn aop(x: Str) -> Str = @py { return x }
fn wrapc(c: (Str) -> Async[Str]) -> (Str) -> Str { return (y) => c(y) }
fn get() -> (Str) -> Str { return wrapc(y => aop(y)) }
service Ops { emission async fn invoke(x: Str) -> Str }
component C provides ops: Ops { provide ops { async fn invoke(x) {
  let f = emit get()
  return f(x)
} } }
""", "A1"),
    ("issue 2842: a sync arrow cannot call an alias of an async-typed parameter", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
extern emission async fn aop(x: Str) -> Str = @py { return x }
fn wrapc(c: (Str) -> Async[Str]) -> (Str) -> Str { let g = c
 return (y) => g(y) }
fn get() -> (Str) -> Str { return wrapc(y => aop(y)) }
service Ops { emission async fn invoke(x: Str) -> Str }
component C provides ops: Ops { provide ops { async fn invoke(x) {
  let f = emit get()
  return f(x)
} } }
""", "A1"),
    ("issue 2842: a fn with an async parameter cannot call a let-bound arrow factory", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
extern emission async fn aop(x: Str) -> Str = @py { return x }
fn wrapc(c: (Str) -> Async[Str]) -> (Str) -> Str { let k = (h) => (y) => h(y)
 return k(c) }
fn get() -> (Str) -> Str { return wrapc(y => aop(y)) }
service Ops { emission async fn invoke(x: Str) -> Str }
component C provides ops: Ops { provide ops { async fn invoke(x) {
  let f = emit get()
  return f(x)
} } }
""", "A1"),
    ("issue 2842: a fn with an async parameter cannot call an immediately applied arrow", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
extern emission async fn aop(x: Str) -> Str = @py { return x }
fn wrapc(c: (Str) -> Async[Str]) -> (Str) -> Str { return ((h) => (y) => h(y))(c) }
fn get() -> (Str) -> Str { return wrapc(y => aop(y)) }
service Ops { emission async fn invoke(x: Str) -> Str }
component C provides ops: Ops { provide ops { async fn invoke(x) {
  let f = emit get()
  return f(x)
} } }
""", "A1"),
    ("issue 2842: a fn with an async parameter cannot call a nested immediately applied arrow", """
extern emission fn send(x: Str) -> Int = @py { return 1 }
extern emission async fn aop(x: Str) -> Str = @py { return x }
fn wrapc(c: (Str) -> Async[Str]) -> (Str) -> Str { return ((h) => (z) => (y) => h(y))(c)(1) }
fn get() -> (Str) -> Str { return wrapc(y => aop(y)) }
service Ops { emission async fn invoke(x: Str) -> Str }
component C provides ops: Ops { provide ops { async fn invoke(x) {
  let f = emit get()
  return f(x)
} } }
""", "A1"),
]


@pytest.mark.parametrize("name_src", ACCEPTED_PROGRAMS,
                         ids=[n for n, _ in ACCEPTED_PROGRAMS])
def test_accepted_programs_agree(admit, name_src):
    name, src = name_src
    assert _ref(src) == ("", ""), f"corpus bug: reference refuses {name}"
    _agree(admit, src)


@pytest.mark.parametrize("case", REJECTED_PROGRAMS,
                         ids=[n for n, _, _ in REJECTED_PROGRAMS])
def test_rejected_programs_agree(admit, case):
    name, src, tag = case
    ref_tag, _ = _ref(src)
    assert ref_tag == tag, \
        f"corpus bug: reference tag for {name} is {ref_tag!r}, expected {tag!r}"
    _agree(admit, src)


# issue #2968: a block arm may hold two statements written side by side on one
# line, `Some(v) => { let z = 1  z }`. The reference's recursive descent reads
# them as two statements; the gate's arm reader read the line as one, so the
# arm's TAIL became `(let z = 1 z)`, the expression reader could not parse it,
# and the whole statement holding the arm was skipped, dropping every sibling
# arm's calls. An unmarked emission in the sibling was then admitted, and the
# `let r = match ...` shape left `r` unbound for a G1 on the next line.
_ONE_LINE_BLOCK_ARM_HEADER = """\
extern emission[net(calls=1)] fn send(x: Str) -> Int = @py { return 1 }
service Ops { emission fn m() -> Int }
component C provides ops: Ops { provide ops { fn m() {
let o = Some(1)
"""

_ONE_LINE_BLOCK_ARM_FOOTER = """
} } }
"""

_ONE_LINE_BLOCK_ARM_CASES = [
    # the issue's repro: the unmarked call after the block arm
    ("the unmarked call after the block arm",
     'return match o { Some(v) => { let z = 1  z }, None => send("x") }',
     "G4"),
    # the unmarked call before the block arm
    ("the unmarked call before the block arm",
     'return match o { Some(v) => send("x"), None => { let z = 1  z } }',
     "G4"),
    # the arm inside a `let` initializer: the statement after it must still be
    # read, so `r` is bound and the emission is the refusal (main drew G1 on `r`)
    ("the block arm inside a let initializer",
     'let r = match o { Some(v) => { let z = 1  z }, None => send("x") }\n'
     "return r",
     "G4"),
    # controls that already refused G4 on main
    ("a block arm with no let",
     'return match o { Some(v) => { 1 }, None => send("x") }',
     "G4"),
    ("no block arm",
     'return match o { Some(v) => v, None => send("x") }',
     "G4"),
    ("a two-line block arm",
     'return match o { Some(v) => {\nlet z = 1\nz\n}, None => send("x") }',
     "G4"),
]


@pytest.mark.parametrize(
    "name, body, tag", _ONE_LINE_BLOCK_ARM_CASES,
    ids=[name for name, _, _ in _ONE_LINE_BLOCK_ARM_CASES])
def test_a_one_line_block_arm_splits_like_the_reference(admit, name, body, tag):
    source = _ONE_LINE_BLOCK_ARM_HEADER + body + _ONE_LINE_BLOCK_ARM_FOOTER
    ref_tag, ref_msg = _ref(source)
    assert ref_tag == tag, \
        f"corpus bug: reference tag for {name} is {ref_tag!r}, expected {tag!r}"
    got = admit(source)
    assert got == f"{tag}|{ref_msg}", f"{name}: selfhost {got!r}"


def test_a_one_line_block_arm_without_an_emission_still_admits(admit):
    source = """service Ops { fn m() -> Int }
component C provides ops: Ops { provide ops { fn m() {
let o = Some(1)
return match o { Some(v) => { let z = 1  z }, None => 0 }
} } }
"""
    assert _ref(source) == ("", "")
    assert admit(source) == ""


def test_generic_variant_exhaustiveness_matches_reference(admit):
    """Issue #2926: both checkers resolve an applied variant to its declared head."""
    _agree(admit, _fixture("t1_generic_variant_match_nonexhaustive"))
    for arms in ("Jj(x) => x,\n    Nn => 0,", "_ => 0,"):
        src = f"""type Mb[T] = Jj(T) | Nn

fn f(m: Mb[Int]) -> Int {{
  return match m {{
    {arms}
  }}
}}
"""
        _agree(admit, src)


# Issue #2981's gate regression cases, in the long `{ ... }` body. The
# issue #3107 section below holds the same cases in the shorthand `= expr`
# and the `verified fn` spellings.
PROVIDED_VARIANT_CASES_2981: list[tuple[str, str]] = [
    # the issue's reproducer: the applied head is a module `fn` parameter
    ("fn_parameter", """fn settle(a: Aggregate[Str]) -> Str {
  return match a {
    Split(d) => "no",
    Inquorate(d) => "no",
  }
}
"""),
    # the other declared positions the reference seeds from, and a transparent
    # alias, which `_resolve_type_aliases` erases into its target first
    ("record_field", """type Box = { a: Aggregate[Str] }

fn settle(b: Box) -> Str {
  return match b.a {
    Split(d) => "no",
    Inquorate(d) => "no",
  }
}
"""),
    ("provide_block", """service Review { fn settle(answer: Aggregate[Str]) -> Str }

component Reviewer provides out: Review {
  provide out {
    fn settle(answer) = match answer {
      Split(d) => "no",
      Inquorate(d) => "no",
    }
  }
}
"""),
    ("transparent_alias", """type Agg = Aggregate[Str]

fn settle(a: Agg) -> Str {
  return match a {
    Split(d) => "no",
    Inquorate(d) => "no",
  }
}
"""),
    ("answer_complete", """fn settle(a: Answer[Str]) -> Str {
  return match a {
    Says(v) => v,
    Abstains => "no",
  }
}
"""),
    # the provided entries seed together, so a BARE head is checked only when
    # the program names one of them applied somewhere, exactly as `seeded` does
    ("bare_head_beside_applied", """fn other(a: Aggregate[Str]) -> Str {
  return match a {
    Agreed(v) => v,
    Split(d) => "no",
    Inquorate(d) => "no",
  }
}

fn settle(a: Aggregate) -> Str {
  return match a {
    Split(d) => "no",
    Inquorate(d) => "no",
  }
}
"""),
    # a bare head alone names nothing applied, and a complete match stays
    # admitted: both are programs the reference lets through
    ("bare_head_alone", """fn settle(a: Aggregate) -> Str {
  return match a {
    Split(d) => "no",
    Inquorate(d) => "no",
  }
}
"""),
    # a BODY annotation is not one of the declared positions `seeded` reads, so
    # the bare-head match above stays admitted beside one
    ("body_annotation", """fn settle(a: Aggregate) -> Str {
  return match a {
    Split(d) => "no",
    Inquorate(d) => "no",
  }
}

fn helper() -> Str {
  let xs: List[Aggregate[Str]] = []
  return "no"
}
"""),
    ("aggregate_complete", """fn settle(a: Aggregate[Str]) -> Str {
  return match a {
    Agreed(v) => v,
    Split(d) => "no",
    Inquorate(d) => "no",
  }
}
"""),
]


@pytest.mark.parametrize("name,src", PROVIDED_VARIANT_CASES_2981,
                         ids=[n for n, _ in PROVIDED_VARIANT_CASES_2981])
def test_provided_variant_exhaustiveness_matches_reference(admit, name, src):
    """Issue #2981: a provided variant resolves through its provided case row.

    The reference seeds `model_answer.ANSWER_TYPES` into its type table when the
    program names one of the provided types, so the general exhaustiveness check
    reaches `Aggregate[Str]` through the applied head (PR #2934). The gate's
    table carried rows only for `type` declarations, and a provided type is
    never declared there, so it found nothing and stayed silent. Seeding the two
    provided variant rows under the same condition closes it.
    """
    _agree(admit, src)


# Issue #2981: the `event` field case. Since issue #3396 the gate runs the
# event-contract check itself, so both trees refuse it with the SAME G4 wire;
# before that, the gate could only reach the T1 exhaustiveness refusal one
# phase later, and the two verdicts differed in tag.
PROVIDED_VARIANT_EVENT_FIELD_2981 = """event Voted(key: id) { id: Str, a: Aggregate[Str] }

fn settle(v: Voted) -> Str {
  return match v.a {
    Split(d) => "no",
    Inquorate(d) => "no",
  }
}
"""


def _assert_event_field_verdicts_2981(admit, src):
    # issue #3396: the gate now refuses with the reference's G4 wire, so full
    # agreement holds (before, the gate's only verdict here was the T1
    # exhaustiveness refusal, one phase later).
    assert _ref(src) == ("G4", "`event Voted` reaches `Aggregate[Str]`, which "
                         "has no JSON-Schema derivation, so its delivered "
                         "items cannot be checked against a schema")
    _agree(admit, src)


def test_provided_variant_event_field_seeds_the_gate_fail_closed(admit):
    """Issue #2981: an `event` field is one of the positions the reference
    seeds from, because its parser adds every event to `program.type_decls`.

    The reference refuses this program on G4 (no JSON-Schema derivation for
    `Aggregate[Str]`); since issue #3396 the gate runs that same check and
    refuses with the same G4 wire, ahead of the exhaustiveness phase. Before
    #3396 the gate could only reach the missing-`Agreed` T1 refusal.
    """
    _assert_event_field_verdicts_2981(admit, PROVIDED_VARIANT_EVENT_FIELD_2981)


def test_issue_2842_scope_and_non_emission_controls_stay_admitted(admit):
    shadowed = """extern emission fn send(x: Str) -> Int = @py { return 1 }
service Ops { emission fn invoke(send: (Str) -> Int) -> Int }
component C provides ops: Ops {
  provide ops { fn invoke(send) { let alias = send return 1 } }
}
"""
    pure = """extern pure fn format_name(x: Str) -> Str = @py { return x }
service Ops { emission fn invoke() -> Int }
component C provides ops: Ops {
  provide ops { fn invoke() { let f = format_name let name = f("x") return 1 } }
}
"""
    assert _ref(shadowed) == ("", "")
    assert _ref(pure) == ("", "")
    _agree(admit, shadowed)
    _agree(admit, pure)


_EXT_3354 = "extern emission fn now() -> Int = @py {\n  return 1\n}\n"


@pytest.mark.parametrize("body", [
    "fn later(now: Int) -> Int { return now + 1 }\n",
    "fn later(n: Int) -> Int {\n  let now = n + 1\n  return now\n}\n",
    "fn later(ns: List[Int]) -> Int {\n  var s = 0\n"
    "  for (now of ns) { s = s + now }\n  return s\n}\n",
    "fn later(o: Opt[Int]) -> Int {\n"
    "  return match o { Some(now) => now, None => 0, }\n}\n",
    "fn later() -> Int {\n  let g = (now: Int) => now + 1\n  return g(1)\n}\n",
    "fn later(o: Opt[Int]) -> Int {\n  return match o {\n    Some(now) => {\n"
    "      let y = now + 1\n      y\n    },\n    None => 0,\n  }\n}\n",
], ids=["parameter", "let", "for", "match-binding", "lambda-parameter",
        "block-arm-binding"])
def test_issue_3354_a_local_shadows_an_emission_extern(admit, body):
    src = _EXT_3354 + body
    assert _ref(src) == ("", "")
    _agree(admit, src)


@pytest.mark.parametrize("body", [
    "fn later() -> Int {\n  let f = now\n  return 1\n}\n",
    "fn later(b: Bool) -> Int {\n  if (b) {\n    let now = 1\n  }\n"
    "  let f = now\n  return 1\n}\n",
    "fn later() -> Int {\n  let f = now\n  let now = 2\n  return now\n}\n",
], ids=["real-read", "closed-block", "let-after-use"])
def test_issue_3354_a_read_of_the_extern_is_still_refused(admit, body):
    src = _EXT_3354 + body
    assert _ref(src)[0] == "G4"
    _agree(admit, src)


def test_issue_3360_an_unknown_strategy_on_a_router_is_not_a_cycle(admit):
    src = """service Layer { fn told(what: Str) -> Str }
component Flat provides layer: Layer {
  isolate layer in realm("flat")
  provide layer { fn told(what) = "flat:" + what }
}
component Deep provides layer: Layer {
  isolate layer in realm("deep")
  provide layer { fn told(what) = "deep:" + what }
}
component Layers requires layer: Layer provides layer: Layer {
  isolate layer in realms("flat", "deep") strategy(all)
}
"""
    assert _ref_all(src) == [(11, "ROUTE")]
    _agree(admit, src)

def test_issue_3481_a_later_route_keeps_the_refused_router(admit):
    """A router refused for an unknown strategy still carries its later route,
    so neither side fabricates a G3 self-cycle for the second key."""
    src = """service Layer { fn told(what: Str) -> Str }
service Other { fn ping() -> Str }
component Flat provides layer: Layer, other: Other {
  isolate layer in realm("flat")
  isolate other in realm("flat")
  provide layer { fn told(what) = "flat:" + what }
  provide other { fn ping() = "flat" }
}
component Deep provides layer: Layer, other: Other {
  isolate layer in realm("deep")
  isolate other in realm("deep")
  provide layer { fn told(what) = "deep:" + what }
  provide other { fn ping() = "deep" }
}
component Layers requires layer: Layer, other: Other provides layer: Layer, other: Other {
  isolate layer in realms("flat", "deep") strategy(all)
  isolate other in realms("flat", "deep")
}
"""
    assert _ref_all(src) == [(16, "ROUTE")]
    _agree(admit, src)


# Parse refusals the gate spells in the reference's words. They cannot be
# `REJECTED_PROGRAMS` rows: `_classify` files a parse error as "OUT:<message>"
# and the gate tags it BAD, so only the message is compared here.
# `fn f() -> { }` sat in test_gate_crate_admit.py's TYPE_LAYER_GAP until the
# statement grammar ported the reference's `type_` rule (issue #2396).
PARSE_REFUSED_PROGRAMS = [
    ("issue 2396: a return arrow with no type", "fn f() -> { }"),
    ("issue 2469: a config field type that is a structural record",
     "component C { config { h: { a: List[{ c: Int, b: (Str) -> Str }] } } }"),
    ("issue 4002: a var binding in a lifecycle test", """
service Counter { emission[mem] fn bump(by: Int) -> Int }
component Box provides counter: Counter {
  provide counter { fn bump(by) { return by } }
}
lifecycle test "t" {
  load Box
  var x = call counter.bump(1)
}
"""),
]


# There is no pytest-timeout in this environment, and the gate is pure emitted
# Python, so a SIGALRM interrupts a regressed infinite loop and fails the test
# instead of hanging the suite. Issue 2469 is the reason this exists: a config
# field's unread type (-1) used to rewind the field walk into the block it was
# reading, forever.
@contextlib.contextmanager
def _bounded(seconds: int):
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def fire(signum, frame):
        raise AssertionError(
            f"the self-host gate did not return within {seconds}s (issue 2469: "
            "an unread config field type must be refused, not re-walked)")

    old = signal.signal(signal.SIGALRM, fire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


# Issue #4010: the fan-in's own grammar. An operand is one bare word or a
# nested `merge`, and there are exactly two (parser.py `_stream_merge`). The
# gate answered G1 for the required stream the head names; it now answers the
# reference's own sentence.
PARSE_REFUSED_PROGRAMS += [
    ("issue 4010: merge of one stream",
     _SUB_4010.format(head="merge(feed)")),
    ("issue 4010: merge of three streams",
     _SUB_4010.format(head="merge(feed, other, third)")),
    ("issue 4010: nested merge of one stream",
     _SUB_4010.format(head="merge(feed, merge(other))")),
    ("issue 4010: merge of three with an undeclared operand",
     _SUB_4010.format(head="merge(feed, nope, other)")),
    ("issue 4010: merge of no stream",
     _SUB_4010.format(head="merge()")),
    ("issue 4010: stage on the second merge operand",
     _SUB_4010.format(head="merge(feed, other.take(2))")),
    ("issue 4010: stage on the first merge operand",
     _SUB_4010.format(head="merge(feed.take(2), other)")),
    ("issue 4010: stage on both merge operands",
     _SUB_4010.format(head="merge(feed.take(2), other.take(2))")),
    ("issue 4010: merge operands with no comma",
     _SUB_4010.format(head="merge(feed other)")),
    ("issue 4010: merge left open",
     _SUB_4010.format(head="merge(feed, other")),
]


@pytest.mark.parametrize("case", PARSE_REFUSED_PROGRAMS,
                         ids=[n for n, _ in PARSE_REFUSED_PROGRAMS])
def test_parse_refused_programs_agree(admit, case):
    name, src = case
    ref_tag, ref_msg = _ref(src)
    assert ref_tag == "OUT:" + ref_msg, \
        f"corpus bug: the reference does not refuse {name} at parse time"
    with _bounded(20):
        assert admit(src) == "BAD|" + ref_msg

# Issue #4002: the lifecycle script model. A `lifecycle test` body is a
# straight-line script, so the reference tracks which components are loaded and
# which keys are provided at each step, and checks `load C with { ... }` against
# C's `config`. The gate stepped over the body whole and admitted every row
# below. The reference's sentences carry no code (`_classify` files them as
# "OUT:<message>"), and the gate tags them TEST, the tag its duplicate-test
# refusal uses, so the message is what is compared. The one coded row, the type
# of a config value (T1), is in REJECTED_PROGRAMS.
_LC_4002 = """service Counter {{ emission[mem] fn bump(by: Int) -> Int }}
component Box provides counter: Counter {{
  config {{ start: Int }}
  provide counter {{ fn bump(by) {{ return by }} }}
}}
lifecycle test "t" {{
{body}
}}
"""

_LC_4002_LOAD = "  load Box with { start: 1 }\n"

_LIFECYCLE_MODEL_CASES = [
    ("load of an unknown component", "  load Nope"),
    ("load of a loaded component", _LC_4002_LOAD + _LC_4002_LOAD),
    ("unload with nothing loaded", "  unload Box"),
    ("unload of an unknown component", "  unload Nope"),
    ("unload twice", _LC_4002_LOAD + "  unload Box\n  unload Box"),
    ("call before its provider is loaded",
     "  call counter.bump(1)\n" + _LC_4002_LOAD),
    ("call after its provider is unloaded",
     _LC_4002_LOAD + "  unload Box\n  call counter.bump(1)"),
    ("call through an unknown key", _LC_4002_LOAD + "  call nokey.bump(1)"),
    ("abort with nothing loaded", "  abort"),
    ("abort twice", _LC_4002_LOAD + "  abort\n  abort"),
    ("call after an abort", _LC_4002_LOAD + "  abort\n  call counter.bump(1)"),
    ("a config field the component does not declare",
     "  load Box with { start: 1, zz: 2 }"),
    ("a config field given twice", "  load Box with { start: 1, start: 2 }"),
    ("load without a required config field", "  load Box"),
    ("call of an operation the service does not declare",
     _LC_4002_LOAD + "  call counter.nope(1)"),
    ("call with the wrong argument count",
     _LC_4002_LOAD + "  call counter.bump(1, 2)"),
    ("a call binding declared twice",
     _LC_4002_LOAD + "  let x = call counter.bump(1)\n"
     "  let x = call counter.bump(2)"),
    ("an assertion that names nothing in the test", _LC_4002_LOAD + "  assert zz"),
]


@pytest.mark.parametrize("oneline", [False, True], ids=["multiline", "oneline"])
@pytest.mark.parametrize("case", _LIFECYCLE_MODEL_CASES,
                         ids=[n for n, _ in _LIFECYCLE_MODEL_CASES])
def test_lifecycle_script_refusals_agree(admit, case, oneline):
    name, body = case
    src = _LC_4002.format(body=body)
    if oneline:
        src = _oneline(src)
    ref_tag, ref_msg = _ref(src)
    assert ref_tag == "OUT:" + ref_msg, \
        f"corpus bug: the reference verdict for {name} is {ref_tag!r}"
    assert admit(src) == "TEST|" + ref_msg


def test_lifecycle_script_model_decides_nothing_under_a_use_declaration(admit):
    """A `use` can import the component a script loads, so a text carrying one
    has no knowable component set and the model raises no objection (the same
    boundary the service-existence rule keeps)."""
    src = 'use "./box.rvl" { Box }\nlifecycle test "t" {\n  load Box\n}\n'
    ref_tag, ref_msg = _ref(src)
    assert ref_tag.startswith("OUT:") and "`modules=`" in ref_msg
    assert admit(src) == ""


# Issue #4010, rule 3.1: a required stream is consumed once, by one
# subscription, one fan-in or one `on <Event> as <x>` handler. The reference's
# sentences carry the `lifecycle` code, which `_classify` files as
# "OUT:<message>"; the gate tags them LIFECYCLE and the message is compared.
# The last field is False for a body that names a required stream as a bare
# source: the gate refuses that head first (G1), so only the direction is held.
_SUB_4010_TWICE = "`merge` refuses the same stream source twice"
_SUB_4010_AGAIN = " is already subscribed"

_SUB_4010_ONCE_CASES = [
    ("two staged subscriptions to one stream",
     "  let a = subscribe feed.take(2) undo a.close()\n"
     "  let b = subscribe feed.take(3) undo b.close()",
     "`feed`" + _SUB_4010_AGAIN, True),
    ("a handler, then a staged subscription to its stream",
     "  on Pay as q { emit sink.write(q.id) }\n"
     "  let a = subscribe pays.take(1) undo a.close()",
     "`pays`" + _SUB_4010_AGAIN, True),
    ("a staged subscription, then a handler on its stream",
     "  let a = subscribe pays.take(1) undo a.close()\n"
     "  on Pay as q { emit sink.write(q.id) }",
     "`pays`" + _SUB_4010_AGAIN, True),
    ("two handlers on one stream",
     "  on Pay as q { emit sink.write(q.id) }\n"
     "  on Pay as r { emit sink.write(r.id) }", "`pays`" + _SUB_4010_AGAIN, True),
    ("merge of a stream with itself",
     "  let a = subscribe merge(feed, feed) undo a.close()", _SUB_4010_TWICE, False),
    ("merge of a stream with itself, staged",
     "  let a = subscribe merge(feed, feed).take(1) undo a.close()",
     _SUB_4010_TWICE, False),
    ("nested merge reaching a stream twice",
     "  let a = subscribe merge(feed, merge(feed, other)) undo a.close()",
     _SUB_4010_TWICE, False),
    ("two nested merges reaching a stream twice",
     "  let a = subscribe merge(merge(feed, other), merge(pays, feed)) undo a.close()",
     _SUB_4010_TWICE, False),
    ("two subscriptions to one stream",
     "  let a = subscribe feed undo a.close()\n"
     "  let b = subscribe feed undo b.close()", "`feed`" + _SUB_4010_AGAIN, False),
    ("a subscription, then a merge over the same stream",
     "  let a = subscribe feed undo a.close()\n"
     "  let b = subscribe merge(other, feed) undo b.close()",
     "`feed`" + _SUB_4010_AGAIN, False),
    ("a merge, then a subscription to one of its streams",
     "  let a = subscribe merge(feed, other) undo a.close()\n"
     "  let b = subscribe other undo b.close()", "`other`" + _SUB_4010_AGAIN, False),
    ("a staged subscription, then a second one",
     "  let a = subscribe feed.take(2) undo a.close()\n"
     "  let b = subscribe feed undo b.close()", "`feed`" + _SUB_4010_AGAIN, False),
    ("a subscription, then a staged one",
     "  let a = subscribe feed undo a.close()\n"
     "  let b = subscribe feed.take(2) undo b.close()", "`feed`" + _SUB_4010_AGAIN, False),
    ("a handler, then a subscription to its stream",
     "  on Pay as q { emit sink.write(q.id) }\n"
     "  let a = subscribe pays undo a.close()", "`pays`" + _SUB_4010_AGAIN, False),
    ("a subscription, then a handler on its stream",
     "  let a = subscribe pays undo a.close()\n"
     "  on Pay as q { emit sink.write(q.id) }", "`pays`" + _SUB_4010_AGAIN, False),
]


@pytest.mark.parametrize("oneline", [False, True], ids=["multiline", "oneline"])
@pytest.mark.parametrize("case", _SUB_4010_ONCE_CASES,
                         ids=[n for n, _, _, _ in _SUB_4010_ONCE_CASES])
def test_required_stream_is_consumed_once(admit, case, oneline):
    name, body, marker, exact = case
    src = _SUB_4010_BODY.format(body=body)
    if oneline:
        src = _oneline(src)
    ref_tag, ref_msg = _ref(src)
    assert ref_tag == "OUT:" + ref_msg and marker in ref_msg, \
        f"corpus bug: the reference verdict for {name} is {ref_tag!r}"
    if exact:
        assert admit(src) == "LIFECYCLE|" + ref_msg
    else:
        assert admit(src) != ""


# Issue #4010: the known false refusals. The reference admits a required
# stream named as a bare source, alone or as an operand of `merge`; the gate
# resolves the name as a plain value and answers G1.
_SUB_4010_BARE_REASON = "#4010: the gate refuses a Stream[T] requirement as a bare source"

_SUB_4010_BARE_CASES = [
    ("subscribe on a required stream",
     _SUB_4010.format(head="feed")),
    ("subscribe on a merge of two required streams",
     _SUB_4010.format(head="merge(feed, other)")),
    ("subscribe on a nested merge with a stage",
     _SUB_4010.format(head="merge(merge(feed, other), third).take(3)")),
    ("an annotated subscription written over two lines",
     _SUB_4010_BODY.format(body=(
         "  let a: Stream[Ord, Active] = subscribe feed\n"
         "    undo a.close()\n"
         "  every o in a { fail \"stop\" }"))),
    ("two subscriptions, one required stream each",
     _SUB_4010_BODY.format(body=(
         "  let a = subscribe feed undo a.close()\n"
         "  let b = subscribe other.take(2) undo b.close()\n"
         "  every o in a { emit sink.write(o.id) }\n"
         "  every p in b { emit sink.write(p.id) }"))),
    ("a handler on one required stream, a subscription on another",
     _SUB_4010_BODY.format(body=(
         "  on Pay as q { emit sink.write(q.id) }\n"
         "  let a = subscribe merge(feed, other) undo a.close()\n"
         "  every o in a { emit sink.write(o.id) }"))),
    ("a required stream beside a service named Stream",
     """event Ord(key: id) { id: Str, n: Int }
service Stream { emission fn write(v: Str) -> Int }
service Sink { emission fn write(v: Str) -> Int }
component C requires feed: Stream[Ord], sink: Sink {
  let sub = subscribe feed undo sub.close()
  every o in sub { emit sink.write(o.id) }
}
"""),
]


@pytest.mark.parametrize("case", _SUB_4010_BARE_CASES,
                         ids=[n for n, _ in _SUB_4010_BARE_CASES])
def test_required_stream_bare_source_reference_admits(case):
    name, src = case
    assert _ref(src) == ("", ""), f"corpus bug: the reference refuses {name}"
    assert _ref(_oneline(src)) == ("", ""), f"corpus bug: the reference refuses {name}"


@pytest.mark.xfail(strict=True, reason=_SUB_4010_BARE_REASON)
@pytest.mark.parametrize("oneline", [False, True], ids=["multiline", "oneline"])
@pytest.mark.parametrize("case", _SUB_4010_BARE_CASES,
                         ids=[n for n, _ in _SUB_4010_BARE_CASES])
def test_required_stream_bare_source_is_admitted(admit, case, oneline):
    name, src = case
    assert admit(_oneline(src) if oneline else src) == ""


# Issue #4010: where a required stream is NOT a source. The reference refuses
# each of these with a sentence of its own that carries no code; the gate
# answers G1 (G4 in a provide method). What is held here is the direction:
# neither admits.
_SUB_4010_MISUSE_CASES = [
    ("a merge with an undeclared operand",
     _SUB_4010.format(head="merge(feed, nope)")),
    ("a service named Stream, required without an element",
     _SUB_4010_SVC.format(reqs="feed: Stream", head="feed")),
    ("a service named Stream, merged with a required stream",
     _SUB_4010_SVC.format(reqs="feed: Stream, other: Stream[Ord]",
                          head="merge(feed, other)")),
    ("a required service as a head",
     _SUB_4010.format(head="sink")),
    ("a required service as a merge operand",
     _SUB_4010.format(head="merge(feed, sink)")),
    ("a parenthesised head",
     _SUB_4010.format(head="(feed)")),
    ("a parenthesised merge operand",
     _SUB_4010.format(head="merge(feed, (other))")),
    ("a merge operand that is no stream",
     _SUB_4010.format(head="merge(feed, 3)")),
    ("a required stream as a stage argument",
     _SUB_4010.format(head="merge(feed, other).take(third)")),
    ("a subscription written as an effect",
     _SUB_4010_BODY.format(body="  let a = effect subscribe feed undo a.close()")),
    ("a subscription inside a guard",
     _SUB_4010_BODY.format(body=(
         "  if (true) {\n"
         "    let a = subscribe feed undo a.close()\n"
         "  }"))),
    ("a subscription inside an iteration body",
     _SUB_4010_BODY.format(body=(
         "  let a = subscribe other undo a.close()\n"
         "  every o in a {\n"
         "    let b = subscribe feed undo b.close()\n"
         "    emit sink.write(o.id)\n"
         "  }"))),
    ("a subscription inside a timer body",
     _SUB_4010_BODY.format(body=(
         "  every 5s {\n"
         "    let b = subscribe feed undo b.close()\n"
         "  }"))),
    ("a subscription inside a provide method",
     """event Ord(key: id) { id: Str, n: Int }
service Api { fn go() -> Int }
component C requires feed: Stream[Ord] provides api: Api {
  provide api {
    fn go() -> Int {
      let a = subscribe feed undo a.close()
      return 1
    }
  }
}
"""),
]


_SUB_4010_MISUSE_CASES += [
    ("an emit on an operation that is no emission",
     """event Ord(key: id) { id: Str, n: Int }
service Sink { fn read() -> Int }
component C requires feed: Stream[Ord], sink: Sink {
  let a = subscribe feed undo a.close()
  emit sink.read()
}
"""),
    ("a handler on an alias of the event",
     """event Ord(key: id) { id: Str, n: Int }
type P = Ord
service Sink { emission fn write(v: Str) -> Int }
component C requires feed: Stream[Ord], p2: Stream[P], sink: Sink {
  let a = subscribe feed undo a.close()
  on P as q { emit sink.write(q.id) }
}
"""),
    ("a stream requirement with two elements",
     """event Ord(key: id) { id: Str, n: Int }
component C requires feed: Stream[Ord, Ord] {
  let a = subscribe feed undo a.close()
}
"""),
    ("a stream requirement declared twice",
     """event Ord(key: id) { id: Str, n: Int }
component C requires feed: Stream[Ord], feed: Stream[Ord] {
  let a = subscribe feed undo a.close()
}
"""),
]


@pytest.mark.parametrize("oneline", [False, True], ids=["multiline", "oneline"])
@pytest.mark.parametrize("case", _SUB_4010_MISUSE_CASES,
                         ids=[n for n, _ in _SUB_4010_MISUSE_CASES])
def test_required_stream_outside_a_source_is_refused(admit, case, oneline):
    name, src = case
    if oneline:
        src = _oneline(src)
    ref_tag, _ = _ref(src)
    assert ref_tag != "", f"corpus bug: the reference admits {name}"
    assert admit(src) != ""


# Issue #4010: a subscription to a required stream beside one thing the
# reference refuses. The gate answers G1 for the bare source; what is held is
# that neither admits, so a later rule that reads the source as a stream has
# to check each of these first.
_SUB_4010_EVERY = "\n  every o in a { emit sink.write(o.id) }"

_SUB_4010_CLOSED_CASES = [
    ("a second subscription after a semicolon",
     "  let a = subscribe merge(feed, other) undo a.close();"
     " let b = subscribe feed undo b.close()" + _SUB_4010_EVERY),
    ("a subscription after a semicolon on a later line",
     "  let a = subscribe feed undo a.close()" + _SUB_4010_EVERY +
     "\n  emit sink.write(\"x\"); let b = subscribe feed undo b.close()"),
    ("a statement the body grammar refuses",
     "  let a = subscribe feed undo a.close()" + _SUB_4010_EVERY + "\n  break"),
    ("a return in the activation body",
     "  let a = subscribe feed undo a.close()" + _SUB_4010_EVERY + "\n  return 1"),
    ("an unbound subscription beside a bound one",
     "  let a = subscribe feed undo a.close()" + _SUB_4010_EVERY +
     "\n  subscribe other undo other.close()"),
    ("a second subscription inside a match arm",
     "  let a = subscribe feed undo a.close()" + _SUB_4010_EVERY +
     "\n  let x = match 1 {\n    1 => { let b = subscribe feed undo b.close()\n"
     "           2 },\n    _ => 3,\n  }"),
    ("a subscription with no undo",
     "  let a = subscribe feed" + _SUB_4010_EVERY),
    ("an undo that closes another stream",
     "  let a = subscribe feed undo other.close()" + _SUB_4010_EVERY),
    ("an undo that reaches next",
     "  let a = subscribe feed undo a.next()" + _SUB_4010_EVERY),
    ("an unknown policy",
     "  let a = subscribe feed policy bogus undo a.close()" + _SUB_4010_EVERY),
    ("a take of zero on a merge",
     "  let a = subscribe merge(feed, other).take(0) undo a.close()" + _SUB_4010_EVERY),
    ("an unknown combinator on a merge",
     "  let a = subscribe merge(feed, other).bogus(1) undo a.close()" + _SUB_4010_EVERY),
    ("a malformed replay",
     "  let a = subscribe feed replay(cursor: nope) undo a.close()" + _SUB_4010_EVERY),
    ("a drain with no block policy",
     "  let a = subscribe feed drain 5s undo a.close()" + _SUB_4010_EVERY),
    ("a local named like a requirement, merged with a required stream",
     "  let other = effect Stream.source() undo other.close()\n"
     "  let a = subscribe merge(feed, other) undo a.close()" + _SUB_4010_EVERY),
    ("an iteration over no subscription",
     "  let a = subscribe feed undo a.close()\n"
     "  every o in nosub { emit sink.write(o.id) }"),
    ("a subscription iterated twice",
     "  let a = subscribe feed undo a.close()" + _SUB_4010_EVERY +
     "\n  every p in a { emit sink.write(p.id) }"),
    ("two subscriptions bound to one name",
     "  let a = subscribe feed undo a.close()\n"
     "  let a = subscribe other undo a.close()" + _SUB_4010_EVERY),
    ("a handler whose event two requirements carry",
     "  let a = subscribe pays undo a.close()\n"
     "  on Ord as q { emit sink.write(q.id) }"),
    ("a required stream read as a value",
     "  let a = subscribe feed undo a.close()\n  fail feed"),
    ("a required stream called as a service",
     "  let a = subscribe feed undo a.close()\n  emit feed.write(\"x\")"),
    ("a required stream acquired as a resource",
     "  let a = subscribe feed undo a.close()\n"
     "  let h = effect feed.open() undo feed.close()"),
    ("an empty annotation",
     "  let a: = subscribe feed undo a.close()" + _SUB_4010_EVERY),
    ("a subscription to a subscription",
     "  let a = subscribe feed undo a.close()\n"
     "  let b = subscribe a undo b.close()"),
    ("a merge over a subscription",
     "  let a = subscribe feed undo a.close()\n"
     "  let b = subscribe merge(other, a) undo b.close()"),
    ("an empty iteration body",
     "  let a = subscribe feed undo a.close()\n  every o in a { }"),
    ("a subscription closed as a step",
     "  let a = subscribe feed undo a.close()\n  emit a.close()"),
    ("an iteration binding named like its subscription",
     "  let a = subscribe feed undo a.close()\n"
     "  every a in a { emit sink.write(a.id) }"),
    ("a handler reading a field its event does not have",
     "  let a = subscribe feed undo a.close()\n"
     "  on Pay as q { emit sink.write(q.nope) }"),
    ("a step in a guard beside the subscription",
     "  let a = subscribe feed undo a.close()\n"
     "  if (true) { emit sink.write(\"x\") }"),
]


@pytest.mark.parametrize("oneline", [False, True], ids=["multiline", "oneline"])
@pytest.mark.parametrize("case", _SUB_4010_CLOSED_CASES,
                         ids=[n for n, _ in _SUB_4010_CLOSED_CASES])
def test_required_stream_source_fails_closed(admit, case, oneline):
    name, body = case
    src = _SUB_4010_BODY.format(body=body)
    if oneline:
        src = _oneline(src)
    ref_tag, _ = _ref(src)
    assert ref_tag != "", f"corpus bug: the reference admits {name}"
    assert admit(src) != ""


# Issue #4010: a subscription to a required stream written on its own lines
# between the parentheses of a condition. The reference refuses the condition
# at parse time; the gate answers G1 for the bare source.
_SUB_4010_CONDITION_CASES = [
    ("a subscription inside a condition",
     "  if (\n  let a = subscribe feed undo a.close()\n  true) { fail \"x\" }"),
    ("a subscription and its iteration inside a condition",
     "  if (\n  let a = subscribe feed undo a.close()" + _SUB_4010_EVERY +
     "\n  true) { fail \"x\" }"),
    ("a subscription and a handler inside a condition",
     "  if (\n  let a = subscribe feed undo a.close()\n"
     "  on Pay as q { emit sink.write(q.id) }\n  true) { fail \"x\" }"),
]


@pytest.mark.parametrize("case", _SUB_4010_CONDITION_CASES,
                         ids=[n for n, _ in _SUB_4010_CONDITION_CASES])
def test_required_stream_source_inside_a_condition_is_refused(admit, case):
    name, body = case
    src = _SUB_4010_BODY.format(body=body)
    ref_tag, _ = _ref(src)
    assert ref_tag != "", f"corpus bug: the reference admits {name}"
    assert admit(src) != ""


# #3401, #3446: the reference has no `_lower_pure_expr` arm for an `emit`, so a
# module fn holding one in a brace body is refused. The gate used to read the
# body as ordinary statements and admit it.
_EMIT_IN_FN_BODY_PROGRAMS = [
    ("returned emit",
     "fn f(x: Int) -> Int { return emit x }"),
    ("let-bound emit",
     "fn f(x: Int) -> Int {\n  let y = emit x\n  return y\n}"),
    ("emit statement",
     "fn f(x: Int) -> Int {\n  emit x\n  return x\n}"),
    ("let-bound emission call (#3446)",
     "service Bus { emission fn send(n: Int) -> Int }\n"
     "fn f(n: Int) -> Int {\n"
     "  let x = emit bus.send(n)\n"
     "  return n\n"
     "}"),
]


@pytest.mark.parametrize("case", _EMIT_IN_FN_BODY_PROGRAMS,
                         ids=[n for n, _ in _EMIT_IN_FN_BODY_PROGRAMS])
def test_an_emit_in_a_module_fn_body_is_refused(admit, case):
    name, src = case
    ref_tag, ref_msg = _ref(src)
    assert ref_tag == "OUT:" + ref_msg, \
        f"corpus bug: the reference does not refuse {name} while lowering"
    assert ref_msg == "unexpected expression in fn body", (name, ref_msg)
    assert admit(src) == "BAD|" + ref_msg, name



@pytest.mark.parametrize("binding", ["let", "var"])
@pytest.mark.parametrize("annotation", ["", ": Str"])
def test_method_local_binding_captured_by_undo(admit, binding, annotation):
    assignment = 'key = "later"' if binding == "var" else ""
    source = f'''service CasOps {{ fn run() -> Int }}
component CasProvider provides ops: CasOps {{
  let ledger = effect Map.new() undo ledger.drop()
  let fresh = effect ledger.insert_if_absent("boot", 1) undo ledger.remove("boot")
  provide ops {{
    fn run() {{
      {binding} key{annotation} = "method"
      let token = effect ledger.insert_if_absent(key, 2) undo ledger.remove(key)
      {assignment}
      return 2
    }}
  }}
}}'''
    assert _ref(source) == ("", "")
    _agree(admit, source)


@pytest.mark.parametrize("binding", ["let", "var"])
@pytest.mark.parametrize("annotation", ["", ": Int"])
def test_local_initializer_emission_is_not_skipped(admit, binding, annotation):
    source = f'''service Db {{ emission fn write() -> Int }}
service Api {{ fn run() -> Int }}
component C requires db: Db provides api: Api {{
  provide api {{
    fn run() {{
      {binding} value{annotation} = db.write()
      return 0
    }}
  }}
}}'''
    assert _ref(source)[0] == "G4"
    _agree(admit, source)


# ---------------------------------------------------------------- G2 fuzz

# A real differential over G2: random compositions of clean single-key
# providers over a small key pool. The only possible refusal is a provision
# conflict (or none), so the two linkers are each other's oracle on both the
# verdict AND the "provided by both X and Y" wording — including the entry
# order that decides which two components the message names.
_KEYS = ["a", "b", "c"]


def _compose(rng: random.Random) -> str:
    n = rng.randint(2, 5)
    lines = ["service S { fn op(x: Str) -> Str }"]
    for i in range(n):
        key = rng.choice(_KEYS)
        lines.append(
            f"component C{i} provides {key}: S {{ "
            f"provide {key} {{ fn op(x) {{ return x }} }} }}")
    return "\n".join(lines)


@pytest.mark.parametrize("oneline", [False, True])
@pytest.mark.parametrize("seed", range(24))
def test_generated_compositions_agree(admit, seed, oneline):
    rng = random.Random(seed)
    for _ in range(20):
        src = _compose(rng)
        if oneline:
            src = _oneline(src)
        ref_tag, _ = _ref(src)
        # the generator can only produce an admit or a G2 conflict
        assert ref_tag in ("", "G2"), f"corpus bug: reference tag {ref_tag!r}"
        _agree(admit, src)


# --------------------------------------------------------- per-realm G2 fuzz

# The multi-tenancy differential: random single-key providers over a small key
# pool, each key optionally isolated into one of a few realms (the empty realm
# = no isolate = the shared realm). Provision disjointness is now per-(key,
# realm), so the two linkers must agree on the verdict AND — for a conflict —
# the "in realm `<r>`" wording and which two components the message names. No
# requires, so the only possible refusal is a per-realm G2 conflict.
_REALMS = ["", "r1", "r2"]


def _compose_realms(rng: random.Random) -> str:
    n = rng.randint(2, 5)
    lines = ["service S { fn op(x: Str) -> Str }"]
    for i in range(n):
        key = rng.choice(_KEYS)
        realm = rng.choice(_REALMS)
        iso = f"  isolate {key} in realm(\"{realm}\")\n" if realm else ""
        lines.append(
            f"component C{i} provides {key}: S {{\n{iso}"
            f"  provide {key} {{ fn op(x) {{ return x }} }}\n}}")
    return "\n".join(lines)


@pytest.mark.parametrize("oneline", [False, True])
@pytest.mark.parametrize("seed", range(24))
def test_generated_realm_compositions_agree(admit, seed, oneline):
    rng = random.Random(seed)
    for _ in range(20):
        src = _compose_realms(rng)
        if oneline:
            src = _oneline(src)
        ref_tag, _ = _ref(src)
        # per-realm composition admits or conflicts under G2, nothing else
        assert ref_tag in ("", "G2"), \
            f"corpus bug: reference tag {ref_tag!r} for:\n{src}"
        _agree(admit, src)


# ---------------------------------------------------------------- G4 fuzz

# Random provider bodies over one required emission op, marked or not: the two
# gates must agree on verdict AND message for the plain-provider G4 check and
# the unmarked-emission G4 check, including the (frequent) clean case.
def _provider(rng: random.Random) -> str:
    declared_emission = rng.random() < 0.5
    marked = rng.random() < 0.5
    call = ("emit db.execute(key)" if marked else "let r = db.execute(key)")
    decl = "emission fn put(key: Str)" if declared_emission else "fn put(key: Str)"
    body_reaches = rng.random() < 0.7
    inner = call if body_reaches else "let k = key"
    return (
        "service Database { emission fn execute(sql: Str) -> Int }\n"
        f"service Cache {{ {decl} }}\n"
        "component C requires db: Database provides cache: Cache {\n"
        "  provide cache {\n"
        f"    fn put(key) {{ {inner} }}\n"
        "  }\n"
        "}\n")


@pytest.mark.parametrize("oneline", [False, True])
@pytest.mark.parametrize("seed", range(24))
def test_generated_providers_agree(admit, seed, oneline):
    rng = random.Random(seed)
    for _ in range(20):
        src = _provider(rng)
        if oneline:
            src = _oneline(src)
        ref_tag, _ = _ref(src)
        # a provider over one emission op is admitted or refused by G4 only
        assert ref_tag in ("", "G4"), \
            f"corpus bug: reference tag {ref_tag!r} for:\n{src}"
        _agree(admit, src)


# ------------------------------------------------------------- prelude fuzz

# A real differential over the realm PRELUDE rule: one component with a setup
# effect and a single realm/metadata declaration (`isolate` or `intercept`)
# placed either BEFORE the effect (admits) or AFTER it (refused). `config` is a
# declaration, not an action, so it never shifts the boundary. The only two
# outcomes are an admit and a PRELUDE refusal, so the two gates are each other's
# oracle on the verdict AND the `<kw>`-specific wording.
def _prelude(rng: random.Random) -> str:
    after = rng.random() < 0.5
    kw = rng.choice(["isolate", "intercept"])
    decl = ('isolate d in realm("r1")' if kw == "isolate"
            else "intercept d with { retries: 3 }")
    effect = "let store = effect Map.new() undo store.drop()"
    lines = ["service D { fn q(s: Str) -> Int }", "service S { fn go() -> Int }",
             "component C requires d: D provides s: S {"]
    lines += (["  " + effect, "  " + decl] if after
              else ["  " + decl, "  " + effect])
    lines += ["  provide s { fn go() { return 0 } }", "}"]
    return "\n".join(lines)


@pytest.mark.parametrize("oneline", [False, True])
@pytest.mark.parametrize("seed", range(24))
def test_generated_preludes_agree(admit, seed, oneline):
    rng = random.Random(seed)
    for _ in range(20):
        src = _prelude(rng)
        if oneline:
            src = _oneline(src)
        ref_tag, _ = _ref(src)
        # the generator can only produce an admit or a PRELUDE refusal
        assert ref_tag in ("", "PRELUDE"), \
            f"corpus bug: reference tag {ref_tag!r} for:\n{src}"
        _agree(admit, src)


# ---------------------------------------------------------- G1 bare-value fuzz

# The bare-value name-resolution differential: a provide method whose body reads
# a single bare name in value position — either the method's own parameter (a
# declared name, admits) or an undeclared identifier (the G1 access refusal).
# The only two outcomes are an admit and a G1 refusal naming the culprit, so the
# two gates agree on the verdict AND the "`<x>` is not a declared requirement"
# wording.
def _bare_value(rng: random.Random) -> str:
    name = "p" if rng.random() < 0.5 else "ghost"
    return ("service S { fn go(p: Str) -> Str }\n"
            "component C provides s: S {\n"
            f"  provide s {{ fn go(p) {{ let x = {name}   return p }} }}\n}}\n")


@pytest.mark.parametrize("oneline", [False, True])
@pytest.mark.parametrize("seed", range(24))
def test_generated_bare_values_agree(admit, seed, oneline):
    rng = random.Random(seed)
    for _ in range(20):
        src = _bare_value(rng)
        if oneline:
            src = _oneline(src)
        ref_tag, _ = _ref(src)
        # a lone bare-value read is admitted or refused by G1 only
        assert ref_tag in ("", "G1"), \
            f"corpus bug: reference tag {ref_tag!r} for:\n{src}"
        _agree(admit, src)


# ------------------------------------------------------- leaky-arrow fuzz

# The Async[T]-coercion differential (slice 5a): the finding-#21 `agent_loop`
# shape, with the callback parameter's declared type flipped between a sync
# `(Str) -> Str` and an async `(Str) -> Async[Str]`. The arrow argument reaches
# an async service op either way; only the async-typed slot coerces it (admits),
# the sync slot leaks (A1). The body of the callback is also varied to a pure
# arrow (reaches nothing async) so the sync slot can also admit — the two gates
# are each other's oracle on the coercion decision AND the leak wording.
def _leaky_arrow(rng: random.Random) -> str:
    async_slot = rng.random() < 0.5
    reaches = rng.random() < 0.5
    cb = "(Str) -> Async[Str]" if async_slot else "(Str) -> Str"
    arrow = "msgs => emit model.complete(msgs)" if reaches else 'msgs => "x"'
    return (
        "service Model { emission async fn complete(msgs: Str) -> Str }\n"
        "service Runner { emission async fn run(prompt: Str) -> Str }\n"
        f"fn agent_loop(current: Str, complete: {cb}) -> Str {{\n"
        "  let resp = complete(current)\n"
        "  return resp\n"
        "}\n"
        "component Agent requires model: Model provides runner: Runner {\n"
        f"  provide runner {{ async fn run(prompt) = agent_loop(prompt, {arrow}) }}\n"
        "}\n")


@pytest.mark.parametrize("oneline", [False, True])
@pytest.mark.parametrize("seed", range(24))
def test_generated_leaky_arrows_agree(admit, seed, oneline):
    rng = random.Random(seed)
    for _ in range(20):
        src = _leaky_arrow(rng)
        if oneline:
            src = _oneline(src)
        ref_tag, _ = _ref(src)
        # the callback either coerces (admit) or leaks (A1) — nothing else
        assert ref_tag in ("", "A1"), \
            f"corpus bug: reference tag {ref_tag!r} for:\n{src}"
        _agree(admit, src)


# ---------------------------------------------- spawn attenuation fuzz

# The capability-attenuation differential (slice 5b): a supervisor that holds a
# random subset of {kv_a, kv_b} (its `requires`) spawns, in its activation body,
# a leaker that emits exactly one of them. The spawn narrows (admits) when the
# leaked key is held, and widens (G4) when it is not — the two gates are each
# other's oracle on the verdict AND the "granting it … holds only …" wording,
# including which held set the message names.
_STORE = {"kv_a": ("StoreA", "write_a"), "kv_b": ("StoreB", "write_b")}


def _spawn_atten(rng: random.Random) -> str:
    held = rng.choice([["kv_a"], ["kv_b"], ["kv_a", "kv_b"]])
    reach = rng.choice(["kv_a", "kv_b"])
    svc_a, op_a = _STORE["kv_a"]
    svc_b, op_b = _STORE["kv_b"]
    rsvc, rop = _STORE[reach]
    reqs = " ".join(f"requires {k}: {_STORE[k][0]}" for k in held)
    return (
        f"service {svc_a} {{ emission[kv_a] fn {op_a}(r: Str) -> Int }}\n"
        f"service {svc_b} {{ emission[kv_b] fn {op_b}(r: Str) -> Int }}\n"
        "service Task { emission fn go() -> Int }\n"
        f"component Leaker requires {reach}: {rsvc} provides task: Task {{\n"
        f"  provide task {{ fn go() {{ emit {reach}.{rop}(\"x\")  return 0 }} }}\n"
        "}\n"
        f"component Supervisor {reqs} {{\n"
        "  let l = effect spawn Leaker with { } undo l.dispose()\n"
        "}\n")


@pytest.mark.parametrize("oneline", [False, True])
@pytest.mark.parametrize("seed", range(24))
def test_generated_spawn_attenuation_agree(admit, seed, oneline):
    rng = random.Random(seed)
    for _ in range(20):
        src = _spawn_atten(rng)
        if oneline:
            src = _oneline(src)
        ref_tag, _ = _ref(src)
        # a narrowing spawn admits; a widening spawn is refused by G4 — nothing else
        assert ref_tag in ("", "G4"), \
            f"corpus bug: reference tag {ref_tag!r} for:\n{src}"
        _agree(admit, src)


# --------------------------------------------------- in-file test audit

# The 169 lesson, systematized: every program a `test` block in lower.rvl
# hand-asserts is routed through the differential oracle here, so the .rvl's own
# eyeballed literals cannot silently drift from the reference (the ground truth).
# The programs are made reference-clean (real `@backend` bodies, returns, valid
# stdlib) precisely so their ONLY reference verdict is the in-slice one the block
# asserts.
def _infile_programs() -> list[str]:
    text = (ROOT / "selfhost" / "lower.rvl").read_text(encoding="utf-8")
    section = text.split("======= tests")[-1]
    progs: list[str] = []
    for head in ("admit_src(", "admit_tag("):
        idx = 0
        while True:
            hit = section.find(head, idx)
            if hit == -1:
                break
            j = hit + len(head)
            if section[j:j + 3] == '"""':
                end = section.index('"""', j + 3)
                progs.append(section[j + 3:end])
                idx = end + 3
            elif section[j] == '"':
                # A `"`-delimited rvl string literal: `\"` and `\\` are the only
                # escapes (src/revl/lexer.py `_lex_string`), so scan honouring
                # them to find the true closing quote and decode the content the
                # way the compiler does. A naive `.index('"')` truncates the
                # program at the first `\"`, leaving a trailing `\` that neither
                # side was meant to see.
                k = j + 1
                buf: list[str] = []
                while k < len(section):
                    c = section[k]
                    if c == "\\" and k + 1 < len(section) and section[k + 1] in ('"', "\\"):
                        buf.append(section[k + 1])
                        k += 2
                        continue
                    if c == '"':
                        break
                    buf.append(c)
                    k += 1
                progs.append("".join(buf))
                idx = k + 1
            else:
                idx = j
    return progs


def test_in_file_test_programs_agree(admit):
    progs = _infile_programs()
    assert len(progs) >= 25, f"expected the in-file programs, found {len(progs)}"
    for src in progs:
        _agree(admit, src)


# ------------------------------------------------------ multi-realm route fuzz

# Random routed compositions (item 162, mirrored under roadmap item 186): a few
# single-key providers scattered over three realms, and one consumer routing the
# key across a random realm subset with a random (sometimes misspelled)
# strategy. Providers take DISTINCT realms, so per-realm G2 never fires and the
# only reachable verdicts are the routing ones: a realm with no provider is the
# link-time refusal, an unknown strategy is refused earlier, while the component
# is read. (A same-realm provider pair is deliberately not generated: the
# reference's collect-all sink orders its diagnostics by LINE, so an
# earlier-line G2 outranks a later-line component refusal, while this gate
# reports the first refusal it reaches. That order gap is pre-existing — it
# already separates the two on `isolate … twice` — and is not a routing
# property.)
_ROUTE_REALMS = ["r1", "r2", "r3"]
_ROUTE_STRATEGIES = [None, "round_robin", "least_loaded", "random", "sticky",
                     "round_robbin", "roundrobin"]


def _compose_routes(rng: random.Random) -> str:
    lines = ["service Kv { fn get(k: Str) -> Str }",
             "service Api { fn go(k: Str) -> Str }"]
    for i, realm in enumerate(rng.sample(_ROUTE_REALMS, rng.randint(1, 3))):
        lines.append(
            f"component Store{i} provides kv: Kv {{\n"
            f'  isolate kv in realm("{realm}")\n'
            f"  provide kv {{ fn get(k) {{ return k }} }}\n}}")
    picked = rng.sample(_ROUTE_REALMS, rng.randint(1, 3))
    labels = ", ".join('"%s"' % r for r in picked)
    strategy = rng.choice(_ROUTE_STRATEGIES)
    clause = f"  isolate kv in realms({labels})"
    if strategy is not None:
        clause += f" strategy({strategy})"
    lines.append("component Router requires kv: Kv provides api: Api {\n"
                 + clause
                 + "\n  provide api { fn go(k) { return kv.get(k) } }\n}")
    return "\n".join(lines)


@pytest.mark.parametrize("oneline", [False, True])
@pytest.mark.parametrize("seed", range(24))
def test_generated_routes_agree(admit, seed, oneline):
    rng = random.Random(seed)
    for _ in range(20):
        src = _compose_routes(rng)
        if oneline:
            src = _oneline(src)
        ref_tag, _ = _ref(src)
        assert ref_tag in ("", "ROUTE"), \
            f"corpus bug: reference tag {ref_tag!r} for:\n{src}"
        _agree(admit, src)


# --------------------------------------------------- nested coerced-arrow fuzz

# The inputs that reach roadmap item 186's residual coloring approximation, and
# the neighbours that do not. Three independent switches:
#   * the inner callee's callback parameter is `Async[T]`-typed or plain — the
#     first coerces (and async-stamps) the arrow handed to it, the second does
#     not, so the arrow leaks;
#   * that callee CALLS its parameter or ignores it — calling it is async
#     coloring rule 2, which colors the callee and MASKS the pruning (this is
#     why the approximation needed an async-typed-but-uncalled parameter to be
#     reachable at all);
#   * the arrow is nested one level down inside a plain sync arrow, or passed
#     directly — nesting is what makes the outer arrow's own reach the question.
# The gate must agree on every combination, which pins both the prune and the
# absence of a prune.
@pytest.mark.parametrize("oneline", [False, True])
@pytest.mark.parametrize("async_slot", [False, True])
@pytest.mark.parametrize("calls_param", [False, True])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("async_method", [False, True])
def test_nested_coerced_arrows_agree(admit, oneline, async_slot, calls_param,
                                     nested, async_method):
    cb_type = "(Str) -> Async[Str]" if async_slot else "(Str) -> Str"
    wrap_body = "return cb(y)" if calls_param else "return y"
    # the arrow's crossing carries its marker (issue #1437), so the switches
    # above stay what decides the verdict
    call = ("plain(w => wrap(z => emit tick(z), w))" if nested
            else "wrap(z => emit tick(z), y)")
    decl = "emission async fn go(y: Str) -> Str" if async_method \
        else "emission fn go(y: Str) -> Str"
    method = "async fn go(y)" if async_method else "fn go(y)"
    src = f"""extern emission async fn tick(n: Str) -> Str = @py {{ return n }}
fn wrap(cb: {cb_type}, y: Str) -> Str {{ {wrap_body} }}
fn plain(f: (Str) -> Str) -> Str {{ return f("a") }}
service S {{ {decl} }}
component C provides s: S {{
  provide s {{ {method} {{ let r = {call}   return r }} }}
}}
"""
    if oneline:
        src = _oneline(src)
    ref_tag, _ = _ref(src)
    assert ref_tag in ("", "A1", "G4"), \
        f"corpus bug: reference tag {ref_tag!r} for:\n{src}"
    _agree(admit, src)


# ---------------------------------------------------------------------------
# item 419c: refusal ordering by line, cross-checked against the reference's
# collect-all sink (item 386). `admit_src` now collects every recoverable
# refusal, anchors each at the line the reference's diagnostic carries, and
# reports the minimum by (line, seq) — the reference's `diagnostics[0]`. This is
# where `test_which_refusal_wins_diverges_when_a_program_has_several` used to
# pin the divergence; it is gone because the two now AGREE.
# ---------------------------------------------------------------------------

# Each program carries two or three TRUE refusals of DISTINCT families on
# distinct lines, so the winner is decided by LINE and the full list exercises
# the collecting sink. Messages are kept distinct so the reference's dedup (on
# `(code, filename, line, message)`) never collapses an entry — which would
# desync the `admit_all` count on the one-line variant, where every line is 1.
_MULTI_REFUSAL_PROGRAMS = [
    # an earlier-LINE link (G2, the second provider's line 4) beats a later-line
    # component body (G4, line 5). Multiline: G2 wins. One-line: every line is 1,
    # so the tie-break is pipeline order — the component body is collected before
    # the link, so G4 wins on BOTH sides.
    ("link vs later body", """service D { fn q(s: Str) -> Int }
service Bus { emission fn publish(topic: Str) }
component A provides db: D { provide db { fn q(s) { let x = s   return 0 } } }
component B provides db: D { provide db { fn q(s) { let x = s   return 0 } } }
component Z requires bus: Bus { effect bus.publish("x") undo bus.publish("y") }
"""),
    # two components each refused (G4 on DIFFERENT keys, lines 3 and 4); the
    # earlier line wins and the full list carries both. Distinct keys keep the
    # messages distinct, so the one-line variant is two entries, not one.
    ("two components each refused", """service Bus { emission fn publish(topic: Str) }
service Log { emission fn write(m: Str) }
component P requires bus: Bus { effect bus.publish("x") undo bus.publish("y") }
component Q requires log: Log { effect log.write("a") undo log.write("b") }
"""),
    # a module-fn A1 twin (line 2) beside a component body (G4, line 4). The
    # reference RAISES the module-fn twin before its collect-all sink exists, so
    # its diagnostic list is JUST that one A1 — the gate mirrors the FAIL-FAST
    # (it returns the module-fn refusal alone). The winner is A1 on both
    # variants; the full list is a singleton on both sides.
    ("module fn plus a component", """extern emission async fn tick() -> Int = @py { return 1 }
fn holder() -> Int { let f = tick   return 0 }
service Bus { emission fn publish(topic: Str) }
component Z requires bus: Bus { effect bus.publish("x") undo bus.publish("y") }
"""),
    # docs/design/457 slice T1: the DECLARED-TYPE validation is FAIL-FAST on
    # both sides — the reference raises it inside `_validate_declared_types`,
    # before its collect-all sink exists — so it beats an EARLIER-LINE link
    # refusal and the full list is a singleton. This is the case a phase order
    # that merely appended the new refusal into the collected sink would get
    # wrong: the sink orders by line, and the bare generic is on line 4 while
    # the duplicate provider is on line 3.
    ("bare generic after an earlier-line duplicate provider",
     """service D { fn q(s: Str) -> Int }
component A provides db: D { provide db { fn q(s) { let x = s   return 0 } } }
component B provides db: D { provide db { fn q(s) { let x = s   return 0 } } }
fn late() -> Opt { return Some(1) }
"""),
    # the same two refusals with the declared-type one FIRST in the file, so the
    # winner is not evidence of the phase order on its own. Both variants must
    # name the bare generic, and both lists must be singletons.
    ("bare generic before the duplicate provider",
     """fn early() -> Opt { return Some(1) }
service D { fn q(s: Str) -> Int }
component A provides db: D { provide db { fn q(s) { let x = s   return 0 } } }
component B provides db: D { provide db { fn q(s) { let x = s   return 0 } } }
"""),
    # the declared-type question and the config-is-data question live in the
    # SAME reference function, per field, wellformed first: the component's
    # config declares an arrow field (is-data, G4) and a bare generic
    # (wellformed, T1), and the wellformed one wins on both sides.
    ("bare generic beside an arrow config field",
     """service S { fn q(a: Str) -> Int }
component C provides s: S {
  config { h: (Str) -> Str, n: Opt }
  provide s { fn q(a) { return 0 } }
}
"""),
]


def _parse_admit_all(blob: str) -> list[tuple[int, str]]:
    r"""Parse `admit_all`'s row-joined "<line>|<tag>|<msg>" into (line, tag).

    The gate joins rows with the two characters ``\n`` — a revl PLAIN string
    preserves ``\n`` verbatim rather than as a newline (selfhost/lexer.rvl: the
    only escapes are ``\"`` and ``\\``), so the emitted separator is a literal
    backslash-n, not U+000A. No refusal message contains that sequence, so the
    split is unambiguous."""
    out: list[tuple[int, str]] = []
    for row in blob.split("\\n"):
        if not row:
            continue
        line, tag, _ = row.split("|", 2)
        out.append((int(line), tag))
    return out


# Issue #2942: the reference's declared-arity pass anchors a record field at
# `RecordField.line`, a case payload at `VariantCase.line` and an alias
# right-hand side at `TypeDecl.line`. The native gate must carry the same line,
# because `admit_all`'s rows are `line|tag|msg` and the multi-refusal oracle
# compares them.
_DECLARED_ARITY_LINE_CASES = [
    ("record_field", (
        "type Mb = Jj(Int) | Nn\n"
        "type R = {\n"
        "  a: Int,\n"
        "  m: Mb[Int]\n"
        "}\n"
        "fn f() -> Int { return 1 }\n")),
    ("case_payload", (
        "type Mb = Jj(Int) | Nn\n"
        "type W =\n"
        "  Wr(Mb[Int])\n"
        "  | Em\n"
        "fn f() -> Int { return 1 }\n")),
    ("alias_right_hand_side", (
        "type Mb = Jj(Int) | Nn\n"
        "\n"
        "type Al = Mb[Int]\n"
        "fn f() -> Int { return 1 }\n")),
]


@pytest.mark.parametrize("name,src", _DECLARED_ARITY_LINE_CASES,
                         ids=[n for n, _ in _DECLARED_ARITY_LINE_CASES])
def test_a_declared_type_arity_refusal_carries_the_reference_line(
        admit_all, name, src):
    ref = _ref_all(src)
    assert len(ref) == 1 and ref[0][1] == "T1", ref
    assert _parse_admit_all(admit_all(src)) == ref


@pytest.mark.parametrize("oneline", [False, True], ids=["multiline", "oneline"])
@pytest.mark.parametrize("name,src", _MULTI_REFUSAL_PROGRAMS,
                         ids=[n for n, _ in _MULTI_REFUSAL_PROGRAMS])
def test_multi_refusal_programs_agree(admit, admit_all, name, src, oneline):
    """Item 419c. On a multi-refusal program the gate's `admit_src` reports the
    reference's `diagnostics[0]` — the minimum by (line, seq). The one-line
    variant collapses every line to 1, so the tie-break is pipeline order, which
    the gate's `seq` (its append order) must reproduce.

    Two assertions per program:

    * WINNER — `admit_src` equals the reference's first diagnostic, tag AND
      message (`_ref`).
    * FULL LIST — `admit_all` equals the reference's `RevlErrors` carrier
      (`_ref_all`), compared as sorted (line, tag) lists. This is restricted to
      the recovery granularity the gate mirrors: the component loop, the
      post-passes, and the link COLLECT (so their programs carry the full list),
      while the module-fn twin is FAIL-FAST on BOTH sides (the reference raises
      before its sink; the gate returns the one refusal), a singleton list —
      which is exactly why the corpus keeps every OTHER family in the collected
      regime. Statement-level (Stage-2) recovery inside a body is out of scope.
    """
    if oneline:
        src = _oneline(src)

    ref = _ref_all(src)
    assert ref, "the reference must refuse every corpus program"
    assert all(not t.startswith("OUT:") for _, t in ref), ref  # in-slice only

    # WINNER: tag AND message equal the reference's diagnostics[0].
    ref_tag, ref_msg = _ref(src)
    got = admit(src)
    got_tag = got.split("|", 1)[0] if "|" in got else got
    got_msg = got.split("|", 1)[1] if "|" in got else ""
    assert got_tag == ref_tag, (name, oneline, got, ref)
    assert got_msg == ref_msg, (name, oneline, got_msg, ref_msg)

    # FULL LIST: sorted (line, tag) equality against the carrier.
    got_all = _parse_admit_all(admit_all(src))
    assert sorted(got_all) == sorted(ref), (name, oneline, got_all, ref)


# ============================================================ nesting bound
#
# The emitted front end is recursive twice over: once descending to parse an
# expression (one nested level costs a full pass down the precedence ladder)
# and again in every walk over the tree that comes back. Neither descent had a
# bound, so a SHORT source could drive both arbitrarily deep. Here that is a
# `RecursionError`; behind `crates/revl-gate` it is a rust stack overflow,
# which ABORTS — `catch_unwind` cannot turn an abort back into a verdict, so
# an embedder of the gate lost the process instead of getting an answer.
#
# `selfhost/parser.rvl` now carries a depth through its ladder and refuses past
# `nesting_limit()`, and `admit_src` measures the same bound over the token
# stream ahead of any descent, which is where it can be an actual verdict.

def _nesting_limit() -> int:
    """Read out of `selfhost/parser.rvl` rather than restated, so a change to
    the bound cannot leave this file asserting the old number."""
    text = (ROOT / "selfhost" / "parser.rvl").read_text(encoding="utf-8")
    match = re.search(r"fn nesting_limit\(\) -> Int \{ return (\d+) \}", text)
    assert match, "selfhost/parser.rvl no longer states a nesting_limit()"
    return int(match.group(1))


NESTING_LIMIT = _nesting_limit()


def test_the_self_host_bound_equals_the_reference_compilers():
    """The two bounds are one bound, asserted rather than assumed.

    `selfhost/parser.rvl` states 200 because `revl.parser.NESTING_LIMIT` does.
    Nothing held them together: the self-host side is read out of the file (so
    this module cannot assert a stale number) and the reference side was never
    consulted at all, so moving either one alone would have left the gate and
    the reference refusing at different depths, silently disagreeing over a
    whole band of inputs. Whichever side moves, the other has to move with it.
    """
    from revl import parser as reference_parser
    assert NESTING_LIMIT == reference_parser.NESTING_LIMIT


_TOO_DEEP = (f"BAD|expression nesting is deeper than the parser's limit of "
             f"{NESTING_LIMIT} levels")

# Every shape that makes the front end go deeper — the ones that nest through
# a bracket, the ones that recurse without one (a prefix run, a `??` chain, a
# right-associative conditional), and the ones the parser reads with a loop but
# that still build a tree one level taller per operator.
_NESTED = {
    "groups":      lambda n: _fn("(" * n + "1" + ")" * n),
    "calls":       lambda n: _fn("g(" * n + "1" + ")" * n),
    "lists":       lambda n: _fn("[" * n + "1" + "]" * n),
    "records":     lambda n: _fn("{ a: " * n + "1" + " }" * n),
    "indexes":     lambda n: _fn("a" + "[0]" * n),
    "matches":     lambda n: _fn("match x { A => " * n + "1" + " }" * n),
    "arrows":      lambda n: _fn("() => " * n + "1"),
    "templates":   lambda n: _fn("`" + "${`" * n + "x" + "`}" * n + "`"),
    "not":         lambda n: _fn("!" * n + "true"),
    "negate":      lambda n: _fn("-" * n + "1"),
    "complement":  lambda n: _fn("~" * n + "1"),
    "conditional": lambda n: _fn("true ? 1 : " * n + "1"),
    "nullish":     lambda n: _fn("a ?? " * n + "1"),
    "blocks":      lambda n: "fn f() -> Int { " + "{ " * n + " " + "} " * n + " return 1 }",
    "ifs":         lambda n: "fn f() -> Int { " + "if (true) { " * n + " " + "} " * n + " return 1 }",
    "types":       lambda n: "fn f() -> " + "List[" * n + "Int" + "]" * n + " { return 1 }",
    "add spine":   lambda n: _fn("1 + " * n + "1"),
    "and spine":   lambda n: _fn("a && " * n + "b"),
    "field spine": lambda n: _fn("a" + ".b" * n),
    "call spine":  lambda n: _fn("a" + "()" * n),
    "method spine": lambda n: _fn('"a"' + '.concat("b")' * n),
}


def _fn(expr: str) -> str:
    return "fn f() -> Int { return " + expr + " }"


@contextlib.contextmanager
def _frames(budget: int):
    """Run with a stated frame budget, restoring the interpreter's own.

    The number is the interesting part: `crates/revl-gate` was measured to
    abort at roughly seven thousand frames of the emitted parser, so a descent
    that stays inside this budget here is one the crate has the stack for.
    """
    previous = sys.getrecursionlimit()
    sys.setrecursionlimit(budget)
    try:
        yield
    finally:
        sys.setrecursionlimit(previous)


_FRAME_BUDGET = 6000


@pytest.mark.parametrize("shape", sorted(_NESTED))
def test_a_deeply_nested_program_is_refused_by_the_bound(admit, shape):
    """5000 levels of every construct that nests, refused by name.

    Not "does not crash": the gate has to SAY the bound. A resource failure an
    embedder cannot distinguish from a verdict is the thing being fixed.
    """
    with _frames(_FRAME_BUDGET):
        assert admit(_NESTED[shape](5000)) == _TOO_DEEP


@pytest.mark.parametrize("shape", sorted(_NESTED))
def test_ordinary_nesting_is_not_refused_by_the_bound(admit, shape):
    """The other half: the bound sits above anything a program means. The
    deepest program in the whole census corpus measures 74 and the deepest one
    the gate will decide at all measures 42."""
    with _frames(_FRAME_BUDGET):
        for depth in (1, 2, 5, 20, 40):
            assert admit(_NESTED[shape](depth)) != _TOO_DEEP, (shape, depth)


def test_a_deep_call_nest_is_decided_without_a_quadratic_scan(admit):
    """Issue #1861: the foreign-form scan rescanned every call's whole span for
    a `k=v` argument, so `g(g(g(...)))` cost O(depth^2) before the bound could
    refuse it: 37s at depth 5076 here, 48s in the crate, and most of the
    descent fuzz below. The bracket facts are now computed in one pass. At
    depth 20000 (60 KB) this takes under a second; the old scan took minutes,
    so the generous limit fails only on a return of the quadratic shape."""
    src = _NESTED["calls"](20000)
    with _frames(_FRAME_BUDGET):
        start = time.monotonic()
        assert admit(src) == _TOO_DEEP
        elapsed = time.monotonic() - start
    assert elapsed < 30, f"{elapsed:.1f}s for 20000 nested calls: the scan is quadratic again"


@pytest.mark.slow
def test_no_nesting_under_the_size_bound_exhausts_the_descent(admit):
    """The fuzz the size bound was standing in for.

    `MAX_SOURCE_BYTES` is a byte count and nesting is not: 1 KB of parentheses
    was enough to abort the crate, at 0.4% of that bound. So the descent is
    fuzzed on its own terms — random compositions of every nesting shape, grown
    to the size bound — and the property is that NONE of them exhausts the
    stack. A `RecursionError` here is an abort there.
    """
    max_bytes = int(re.search(
        r"MAX_SOURCE_BYTES: usize = (\d+);",
        (ROOT / "crates" / "revl-gate" / "src" / "frontier.rs")
        .read_text(encoding="utf-8")).group(1))
    rng = random.Random(20260905)
    shapes = sorted(_NESTED)
    refused = 0
    with _frames(_FRAME_BUDGET):
        for _ in range(300):
            shape = rng.choice(shapes)
            # from just under the bound to a source that fills the size bound
            depth = rng.choice([
                rng.randint(1, NESTING_LIMIT),
                rng.randint(NESTING_LIMIT, 4 * NESTING_LIMIT),
                rng.randint(1000, 20000),
            ])
            src = _NESTED[shape](depth)
            if len(src) > max_bytes:
                continue
            verdict = admit(src)           # must not raise
            if verdict == _TOO_DEEP:
                refused += 1
    assert refused > 0, "the fuzz never reached the bound"


# =============================================================== type layer
#
# The self-host TYPE-LAYER parity gap, named executably (docs/design/457,
# slice T0). This is the same device `test_selfhost_ownership_gap_308.py` uses
# for O1/B1: a KNOWN, DESIGNED divergence recorded here so no later oracle
# discovers it by going red on a surprise.
#
# The reference types a function body, its declarations and its provide-method
# bodies and refuses when they do not check. `selfhost/lower.rvl`'s `admit_src`
# has no phase for any of that yet (`lir_*` threads a typed environment through
# the IR but never refuses), so it ADMITS every one of these programs. The two
# therefore DIVERGE: the reference refuses with a type-layer tag, the gate
# returns "". Design section 1 measured that gap at 46 fixtures over
# `examples/rejections/`; it now stands at 9. The self-declared async-colour
# arrow (rule C1) and then the four fn-body BINDING fixtures (item 391's
# binding-discipline slice) moved OUT of the gap into gate/reference agreement,
# and two slices have moved fixtures IN by making the gate READ a body it used
# to stop short of: the `pub` prefix slice brought `t29`/`t30` (hidden behind
# the `pub extern` parse refusal), and the type-parameter-list slice brought
# `t25` (hidden behind a parser that did not spell `fn name[T](…)`). All three
# were type-layer false-admits all along. Grouped below by the
# reference check that refuses
# them (the family each self-host slice T1..T4 will move from "pinned gap" to
# "agrees").
#
# This test asserts the divergence is still there. When a later slice ports a
# family, its fixtures start refusing on the gate side and the matching rows
# here go red. That is the signal to: (1) delete those rows, (2) remove the same
# fixtures from KNOWN_BYPASSES in tests/test_gate_reference_census.py and
# re-record the census baseline, and (3) fold the fixtures into the slice's own
# agreement corpus. Until then this file plus KNOWN_BYPASSES are the whole
# record that the remaining gap is intended, not a latent gate bypass.
#
# The tag beside each fixture is what `_classify` (above) derives from the
# reference refusal, i.e. the bucket the census now files the false-admit under.
TYPE_LAYER_GAP: dict[str, list[tuple[str, str]]] = {
    # fn-body binding rules (G1/G6): LANDED WHOLE. The ASSIGNMENT half went
    # first (item 391's binding-discipline slice), then the callable-shadowing
    # slice, and the name-RESOLUTION half (docs/design/457, the G1 read position)
    # closed the rest: `g1_template_undeclared` and `v2_undeclared_fn_var` are
    # now in REJECTED_PROGRAMS above, where tag AND message are compared, so
    # this family has no row left here.
    # expression typing (T1/T2): the operator/field/index/record algebra and the
    # literal-range and `null` refusals. The fn-body STATEMENT layer
    # (docs/design/457 T3a) landed this family: the `lir_*` walk now carries a
    # `TEnv` beside its binding scope and consults the algebra at each position
    # `_lower_pure_stmt` does, so `t2`, `t11`, `t12`, `t21`, `t22`, `t23`,
    # `t26`, `t27`, `t28`, `t29`, `t36` and the backend fixture
    # `dynamic_reserved_key` moved into REJECTED_PROGRAMS above, where tag AND
    # message are compared, and left this list.
    #
    # The optional-chaining rule closed the rest (docs/design/457 T2d):
    # `t14_optional_chain_on_nonoptional` is now in REJECTED_PROGRAMS above,
    # where tag AND message are compared, so this family has no row left here.
    # calls and signatures: LANDED whole (docs/design/457 T2b). The signature
    # table, `unify`/`substitute`, the host stub surface, `_BUILTIN_SIG` and the
    # four lowering-time method refusals moved all nine of this family's
    # fixtures into REJECTED_PROGRAMS above, where tag AND message are compared,
    # so the family has no row left here.
    # arrows and function values: LANDED WHOLE (docs/design/457 T2c). The
    # self-declared async colour (t34_arrow_self_declared_async) left first,
    # when the gate learned to parse an arrow's written return annotation and
    # refuse a self-declared `Async[…]` colour — rule C1. The other four went
    # with the expression rule: an arrow types as a function value, its body is
    # walked over the enclosing scope, a call through such a value is checked
    # for arity and per argument, and an arrow annotation names the enclosing
    # `fn`'s type parameter or an opaque nominal but never a fresh one. All
    # four are in REJECTED_PROGRAMS above, where tag AND message are compared.
    # return paths and match: EMPTY. The RETURN-PATH half landed first
    # (docs/design/457 T3b): `fb_function` runs `_check_returns_on_every_path`
    # over the statement tree `fb_scan` already builds, so `t8_missing_return`
    # and `t9_return_path_incomplete` moved into REJECTED_PROGRAMS above. The
    # MATCH half closed the rest: `adt_case_row` records each declared
    # variant's ORDERED case list beside the per-case rows, and
    # `_check_match_exhaustiveness` runs at the position `_lower_pure_expr`
    # runs it — the unknown arm first, then the missing cases unless a `_` arm
    # covers them — so `t13_unknown_match_case` and `v2_match_nonexhaustive`
    # moved there too, where tag AND message are compared. The key is kept
    # rather than deleted so the family's name stays attached to the slice that
    # closed it.
    "return paths and match": [],
    # declarations: EMPTY. The DECLARED-TYPE half landed with slice T1
    # (`selfhost/lower.rvl` `use`s the spelling algebra in `selfhost/types.rvl`
    # and runs `check_type_wellformed` over every module `fn`/`extern`
    # signature and every config field, which moved `t6_bare_generic`). T3b
    # took the other two, each decided somewhere else entirely:
    # `_resolve_type_aliases`' `expand` recursion at the head of the
    # declaration level — ahead of `_validate_declared_types`, where the
    # reference RAISES it — for `t18_type_alias_cycle`, and
    # `_lower_let_pattern_stmt`'s two "requires a record" arms, read off a
    # record destructuring pattern the fn-body walk used to step over, for
    # `t5_destructure_nonrecord`. Both are in REJECTED_PROGRAMS above.
    "declarations": [],
    # provide-method and component bodies: EMPTY. This family has landed
    # (docs/design/457, the provide-method slice). All seven of its documents —
    # `t1_service_arg_type`, `t4_field_arg_type`,
    # `t7_provide_param_annotation_mismatch`, `t16_provide_method_missing_return`,
    # `t30_field_read_on_any_provide_method`, `t31_index_non_int_provide_method`
    # and `t3_config_default_type` — moved into
    # `_PROVIDE_FIXTURES` below, where tag AND message are compared. The key is
    # kept rather than deleted so the family's name stays attached to the slice
    # that closed it.
    "provide-method and component bodies": [],
}

_TYPE_LAYER_CASES = [
    (family, name, tag)
    for family, rows in TYPE_LAYER_GAP.items()
    for name, tag in rows
]


def test_the_service_existence_rule_stops_at_a_use_declaration(admit):
    """The declared frontier of the component header's service-existence rule
    (docs/design/457 §2.4), pinned as a divergence rather than left to be
    discovered.

    A `use` declaration can IMPORT a service — the reference admits
    `use "./svc.rvl" { Store }` followed by `requires store: Store` when the
    module is supplied — and `p_top` steps over `use` without reading the module,
    so a text carrying one has no knowable service set. The gate therefore
    decides nothing there. That is the UNDER-refusing direction, which is the one
    this gate is allowed to err in: refusing a program the reference admits is
    the false alarm it may not produce.

    The reference's own verdict on such a single source is the missing-`modules=`
    refusal, which is out of this gate's slice for the same reason the three
    `v2_use_*` fixtures are: the crate cannot supply `modules=` either. When a
    later slice teaches the gate to read modules, this test flips to an
    agreement — it is not a waiver on the rule, it is the rule's boundary."""
    src = 'use "./svc.rvl" { S }\ncomponent C requires s: S { }\n'
    ref_tag, ref_msg = _ref(src)
    assert ref_tag.startswith("OUT:") and "`modules=`" in ref_msg, (
        f"the reference's single-source `use` refusal changed: {ref_msg!r}")
    assert admit(src) == "", (
        "a text whose services may come from a module must draw no "
        "service-existence verdict")
    # ... and the SAME text without the `use` is refused, so the exemption is
    # doing the work rather than the program being harmless.
    assert admit("component C requires s: S { }\n") == (
        "G1|unknown service `S` in `requires` of C")


# ---- the A6 member rule against item 391's G6 shadowing discipline ----------
#
# Two slices landed a refusal into the SAME walk: the A6 member rule
# (docs/design/457 T4b) refuses inside `req_call`, and `mth_rebind`
# (`_check_rebind`, item 391) refuses a provide-method binding that collides
# with a name already in scope. Both are raised by the reference DURING the body
# lowering, so on a program carrying both the EARLIER SOURCE LINE wins - and the
# gate has to pick the same one. That exact class of disagreement is item 419c,
# and it is not something a per-slice corpus can see, because every corpus
# program carries exactly one refusal.
#
# `csh_refusal` (`_refuse_callable_shadowing`, item 391's other half) is the
# contrast: the reference runs it in `check_and_lower` BEFORE it lowers a single
# component, so it beats a body refusal regardless of line order.

_A6_G6_SVCS = ("service Store { fn get(key: Str) -> Str }\n"
               "service Cache { fn lookup(key: Str) -> Str }\n")

@pytest.mark.parametrize("name,src", [
    # the method-PARAMETER arm of `_check_rebind`, each order
    ("A6 on the earlier line", _A6_G6_SVCS + """component C requires store: Store provides cache: Cache {
  provide cache {
    fn lookup(key) {
      let a = store.nope(key)
      let key = "x"
      return "y"
    }
  }
}
"""),
    ("the rebind on the earlier line", _A6_G6_SVCS + """component C requires store: Store provides cache: Cache {
  provide cache {
    fn lookup(key) {
      let key = "x"
      let a = store.nope(key)
      return "y"
    }
  }
}
"""),
    # the COMPONENT-LOCAL arm, in the shape of the corpus fixture
    # `g6_method_local_shadows_component.rvl`, each order
    ("A6 before a component-local rebind",
     "service Store { fn get(key: Str) -> Str }\n"
     "service Cache { fn set(key: Str) }\n" + """component C requires svc: Store provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn set(key) {
      let a = svc.nope(key)
      let store = key
    }
  }
}
"""),
    ("a component-local rebind before the A6",
     "service Store { fn get(key: Str) -> Str }\n"
     "service Cache { fn set(key: Str) }\n" + """component C requires svc: Store provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn set(key) {
      let store = key
      let a = svc.nope(key)
    }
  }
}
"""),
    # the fail-fast phase, with the A6 deliberately on the EARLIER line
    ("callable shadowing fails fast ahead of an earlier-line A6",
     _A6_G6_SVCS + """component C requires store: Store provides cache: Cache {
  provide cache { fn lookup(key) = store.nope(key) }
}
fn helper(xs: List[Int]) -> Int { return xs.length() }
fn shadowed(g: (List[Int]) -> Int) -> Int {
  let helper = g
  return helper([1, 2, 3])
}
"""),
])
def test_the_member_rule_and_the_shadowing_rules_agree_on_which_refusal_wins(
        admit, name, src):
    """Both refusals are true of the program; the gate must name the one
    `check_and_lower` names, not merely refuse something."""
    ref_tag, ref_msg = _ref(src)
    assert ref_tag in ("A6", "G6"), (
        f"probe bug: the reference answers {ref_tag!r} ({ref_msg!r}), so this "
        f"program does not pit the two rules against each other")
    assert admit(src) == f"{ref_tag}|{ref_msg}"


def test_the_type_layer_gap_is_empty():
    """Section 1's measured gap, held as a count so a fixture cannot quietly
    leave or join the pinned set without this number moving in the diff. It was
    42 until the returns-on-every-path rule (docs/design/457 T3b(returns)) took
    two of them, the fn-body STATEMENT layer (T3a) eleven more of the expression
    rows for the module-`fn` surface, the call-and-signature layer (T2b) nine
    more, the declared-type slice (T1) `t6_bare_generic`, and the provide-method
    / component slice the whole `provide-method and component bodies` family,
    all seven of it; on top of those, the name-RESOLUTION half of the G1/G6
    family (docs/design/457, the G1 read position) took two more, and the rest
    of T3b — match exhaustiveness with its unknown-arm twin, the transparent
    alias cycle and the non-record destructuring rule — took four more,
    emptying both the `return paths and match` and the `declarations` families.
    The twelfth document that moved with T3a, `dynamic_reserved_key`, never had
    a row here because this pin addresses its fixtures by bare name under
    `examples/rejections/`.

    The last five went together: the optional-chain rule (T2d) took
    `t14_optional_chain_on_nonoptional` out of the expression-typing family,
    and the function-value rule (T2c) took the four arrow documents. Nothing is
    pinned here any more, so this pin now reads as a floor rather than a
    ceiling: a fixture the gate stops refusing has to come back through a row
    added here and through `KNOWN_BYPASSES`, in the diff, rather than by
    widening a number."""
    assert _TYPE_LAYER_CASES == [], _TYPE_LAYER_CASES


@pytest.mark.parametrize("family,name,tag", _TYPE_LAYER_CASES,
                         ids=[f"{n}" for _, n, _ in _TYPE_LAYER_CASES])
def test_type_layer_gap_is_a_named_selfhost_divergence(admit, family, name, tag):
    """Reference refuses this program in its type layer; the gate does not run
    that layer yet, so it admits. Pinned per fixture so the divergence is owned,
    not discovered by a red oracle.

    When a row here reds because the gate began refusing its fixture, the type
    layer for that family has landed: delete the row, drop the same fixture from
    KNOWN_BYPASSES in tests/test_gate_reference_census.py, re-record the census
    baseline, and move the fixture into the slice's agreement corpus."""
    src = _fixture(name)
    ref_tag, ref_msg = _ref(src)
    assert ref_tag == tag and ref_msg != "", (
        f"reference no longer refuses {name} with tag {tag!r}: "
        f"got tag {ref_tag!r}, message {ref_msg!r}. If the reference message "
        f"shape changed, update _classify and this row together.")
    got = admit(src)
    assert got == "", (
        f"the gate now refuses {name} ({got!r}): the {family!r} type-layer "
        f"slice appears to have landed. Flip this fixture — delete its row "
        f"here, delete it from KNOWN_BYPASSES, re-record the census baseline, "
        f"and fold it into the slice's agreement corpus.")


# ------------------------------------------ returns on every path: the anchor
#
# `_agree` compares the tag and the message; it does not compare the LINE, and
# the two messages of this rule are anchored at DIFFERENT statements — the
# never-returns one at the `fn` declaration, the falls-through one at the last
# statement of the body. A port that spelled both sentences correctly off one
# anchor would pass every row in REJECTED_PROGRAMS and still report the wrong
# place, so the anchor is asserted here, against the reference's own line.

_RETURN_PATH_ANCHORS = [
    ("never returns, anchored at the declaration", _fixture("t8_missing_return")),
    ("falls through, anchored at the last statement",
     _fixture("t9_return_path_incomplete")),
    # the two anchors pull APART here: the declaration is line 2 and the
    # trailing `if` that falls through is line 5, so an anchor that had
    # collapsed onto the declaration would show.
    ("falls through several lines below the declaration", """
fn f(c: Bool) -> Int {
  let a = 1
  let b = 2
  if (c) { return a + b }
}
"""),
    # and here the last statement is a `while`, not an `if`.
    ("falls through at a trailing while", """
fn f(c: Bool) -> Int {
  let a = 1
  while (c) { return a }
}
"""),
]


@pytest.mark.parametrize("name,src", _RETURN_PATH_ANCHORS,
                         ids=[n for n, _ in _RETURN_PATH_ANCHORS])
def test_the_return_path_refusal_is_anchored_where_the_reference_anchors_it(
        admit_all, name, src):
    try:
        compile_source(src, "diff.rvl")
        pytest.fail(f"corpus bug: the reference admits {name}")
    except RevlError as error:
        rows = [row for row in admit_all(src).split("\n") if row]
        assert len(rows) == 1, f"{name}: expected one refusal, got {rows!r}"
        line, tag, message = rows[0].split("|", 2)
        assert tag == "T1"
        assert message == error.message
        assert int(line) == error.line, (
            f"{name}: gate anchored the refusal at line {line}, the reference "
            f"at line {error.line}")


def test_an_unresolved_name_read_outranks_the_return_path_on_the_reference(
        admit):
    """The PRECEDENCE divergence the returns-on-every-path slice introduced, now
    CLOSED, kept here as the non-vacuity witness.

    The reference lowers a fn body statement by statement and only then asks
    whether the fn returns on every path, so a body that BOTH reads an
    undeclared name and never returns draws the name refusal. Until the name
    READ position was built, this gate decided only the ASSIGNMENT half of the
    binding discipline and drew the return-path refusal instead — true, but the
    other of the two guarantees the program breaks. The read position now runs
    inside `fb_walk`, ahead of `rp_refusal`, which is the reference's own
    order."""
    src = "fn f() -> Int {\n  nobody\n}\n"
    ref_tag, ref_msg = _ref(src)
    assert (ref_tag, ref_msg) == ("G1", "`nobody` is not declared in this function")
    assert admit(src) == "G1|`nobody` is not declared in this function"


def test_the_name_resolution_rule_stops_at_a_use_declaration(admit):
    """The declared frontier of the G1 read rule (docs/design/457 §2.3), pinned
    as a divergence rather than left to be discovered.

    A `use` declaration puts the imported module's `pub fn`s into `callables`
    (`program.fn_scopes`) and makes an aliased `alias.f(..)` call resolve before
    the name resolver runs at all. This gate does not read modules, so the
    callable universe stops being knowable from the text alone and the rule is
    switched off for the WHOLE text. That under-refuses, which is the direction
    the gate is allowed to err in.

    The reference cannot be driven on these texts either (it wants `modules=`),
    so the assertion is on the GATE alone: the withholding is deliberate."""
    withheld = """use "./other.rvl" as other

fn f() -> Int {
  return nothing_declares_this
}
"""
    assert admit(withheld) == ""
    # the same body WITHOUT the `use` is refused, so the row above is the `use`
    # doing the withholding and not the reader failing to reach the statement.
    assert admit("fn f() -> Int {\n  return nothing_declares_this\n}\n") == \
        "G1|`nothing_declares_this` is not declared in this function"


# ---------------------------------------------------------------- ambient / #86
#
# Item 186 / issue #86, SLICE 1: ambient (running-manifest) composition
# admission. `admit_ambient(src, manifest)` admits a component against an
# ALREADY RUNNING manifest, not a single self-contained text — the reference's
# `check_and_lower` `ambient` input, which `admit_src` has no analogue for.
#
# The manifest is the linker's live provision table, serialised as rows
# "<component>/<key>/<realm>" joined by ";" (realm "" = shared). Slice 1 covers
# provision disjointness: a `(key, realm)` the manifest already holds conflicts.
#
# There is no reference `admit_ambient` to drive directly, but slice 1 has an
# exact single-source equivalent that IS the oracle: admitting `X` against a
# manifest holding `M`'s provisions equals single-source-admitting the text
# `M ++ X` for the provision-disjointness guarantee, so
#
#     admit_ambient(X, manifest_of(M)) == admit_src(M ++ X) == reference(M ++ X)
#
# and all three legs are pinned below. This equivalence is exactly what the
# later handoff/replacement wave breaks (a hot-swap overrides rather than
# conflicts), which is why replacement is a wave and disjointness is a slice.


@pytest.fixture(scope="module")
def admit_ambient(ns):
    """The ambient gate: `admit_ambient(src, manifest) -> "" | "<tag>|<msg>"`."""
    return ns["admit_ambient"]


_SVC_D = "service D { fn q(s: Str) -> Int } "
_PROV_DB = "provides db: D { provide db { fn q(s) { let x = s   return 0 } } }"


@pytest.mark.parametrize("name,src", ACCEPTED_PROGRAMS,
                         ids=[n for n, _ in ACCEPTED_PROGRAMS])
def test_empty_manifest_is_single_source(admit, admit_ambient, name, src):
    """The base invariant: an empty manifest is the empty provision table, so
    `admit_ambient(src, "")` is `admit_src(src)` byte-for-byte, across the whole
    accepted corpus."""
    assert admit_ambient(src, "") == admit(src)


@pytest.mark.parametrize("name,src,tag", REJECTED_PROGRAMS,
                         ids=[n for n, _, _ in REJECTED_PROGRAMS])
def test_empty_manifest_is_single_source_when_refused(admit, admit_ambient,
                                                       name, src, tag):
    """Same invariant on every refused program: a refusal reached with no
    manifest is forwarded exactly."""
    assert admit_ambient(src, "") == admit(src)


def test_ambient_provision_conflict_shared_realm(admit_ambient):
    v = admit_ambient(
        _SVC_D + "component NewStore " + _PROV_DB, "OldStore/db/")
    assert v == ("G2|provision conflict: key `db` is provided by both "
                 "OldStore and NewStore (G2)")


def test_ambient_provision_conflict_names_the_realm(admit_ambient):
    src = ('service Kv { fn get(k: Str) -> Str } '
           'component StoreB provides kv: Kv { isolate kv in realm("tenant_a") '
           'provide kv { fn get(k) { return k } } }')
    v = admit_ambient(src, "StoreA/kv/tenant_a")
    assert v == ("G2|provision conflict: key `kv` in realm `tenant_a` is "
                 "provided by both StoreA and StoreB (G2)")


def test_ambient_provision_in_a_different_realm_composes(admit_ambient):
    src = ('service Kv { fn get(k: Str) -> Str } '
           'component StoreB provides kv: Kv { isolate kv in realm("tenant_b") '
           'provide kv { fn get(k) { return k } } }')
    assert admit_ambient(src, "StoreA/kv/tenant_a") == ""


def test_ambient_disjoint_manifest_key_does_not_conflict(admit_ambient):
    v = admit_ambient(_SVC_D + "component NewStore " + _PROV_DB,
                      "OldCache/cache/;OldBus/bus/")
    assert v == ""


def test_ambient_forwards_an_internally_refused_component(admit, admit_ambient):
    src = ('service Database { emission fn execute(sql: Str) -> Int } '
           'component P requires db: Database { effect db.execute("x") '
           'undo db.execute("y") }')
    # a manifest never launders an internally refused component
    assert admit_ambient(src, "Other/svc/") == admit(src)
    assert admit(src).startswith("G4|")


@pytest.mark.parametrize("realm", ["", "tenant_a"])
def test_ambient_equals_single_source_composition(admit, admit_ambient, realm):
    """The load-bearing differential: ambient admission of `X` against a
    manifest holding `M` equals single-source admission of `M ++ X`, and the
    reference agrees with that composed text. `realm=""` exercises the shared
    realm (conflict), a named realm the per-(key,realm) path."""
    iso = f' isolate db in realm("{realm}")' if realm else ""
    prov = ("provides db: D {" + iso +
            " provide db { fn q(s) { let x = s   return 0 } } }")
    old = "component OldStore " + prov
    new = "component NewStore " + prov
    manifest = f"OldStore/db/{realm}"

    ambient_src = _SVC_D + new
    composed = _SVC_D + old + " " + new

    got = admit_ambient(ambient_src, manifest)
    # leg 1: ambient == selfhost single-source of the composed text
    assert got == admit(composed)
    # leg 2: the composed text's G2 verdict is what the reference reports too
    ref_tag, _ = _ref(composed)
    assert ref_tag == "G2"
    assert got.startswith("G2|")


def test_ambient_manifest_wire_tolerates_trailing_and_empty_rows(admit_ambient):
    """A trailing or doubled ";" yields no phantom provision — the wire parser
    skips empty rows, so these all read as the single OldStore/db provision."""
    src = _SVC_D + "component NewStore " + _PROV_DB
    for manifest in ("OldStore/db/;", ";OldStore/db/", "OldStore/db/;;"):
        v = admit_ambient(src, manifest)
        assert v == ("G2|provision conflict: key `db` is provided by both "
                     "OldStore and NewStore (G2)"), manifest


# ------------------------------------------------------------ item 186 SLICE 2
#
# Multi-realm ROUTE validation (item 162) against AMBIENT realms. A `realms(...)`
# route in the incoming component targets realms whose providers live only in
# the RUNNING manifest, not in the incoming text. Before slice 2 the self-check
# refused such a route — its legs dangle in the text alone — and forwarded that
# refusal; a route refusal is composition-dependent, not internal, so slice 2
# recomputes the whole G2/ROUTE/G3 link seeded with the manifest's provisions.
#
# The oracle is the same M ++ X equivalence slice 1 uses: admitting a router `X`
# against a manifest holding the store components' provisions equals
# single-source admitting the store text ++ `X`, and the reference agrees:
#
#     admit_ambient(Router, manifest_of(StoreA, StoreB))
#         == admit_src(StoreA ++ StoreB ++ Router) == reference(...)

_ROUTE_SVCS = (
    "service Kv { fn get(k: Str) -> Str }\n"
    "service Api { fn go(k: Str) -> Str }\n"
)
_STORES = (
    'component StoreA provides kv: Kv {\n'
    '  isolate kv in realm("r1")\n'
    '  provide kv { fn get(k) { return k } }\n'
    '}\n'
    'component StoreB provides kv: Kv {\n'
    '  isolate kv in realm("r2")\n'
    '  provide kv { fn get(k) { return k } }\n'
    '}\n'
)
_ROUTER = (
    'component Router requires kv: Kv provides api: Api {\n'
    '  isolate kv in realms("r1", "r2") strategy(round_robin)\n'
    '  provide api { fn go(k) { return kv.get(k) } }\n'
    '}'
)


def test_ambient_route_realms_all_provided_by_manifest_admits(admit_ambient):
    """Router routes kv across r1+r2; NEITHER realm has a provider in the
    incoming text — both are held by the running manifest. The seeded link
    resolves each leg instead of forwarding a dangling-leg ROUTE refusal."""
    assert admit_ambient(_ROUTE_SVCS + _ROUTER, "StoreA/kv/r1;StoreB/kv/r2") == ""


def test_ambient_route_equals_single_source_and_reference(admit, admit_ambient):
    ambient_src = _ROUTE_SVCS + _ROUTER
    composed = _ROUTE_SVCS + _STORES + _ROUTER
    got = admit_ambient(ambient_src, "StoreA/kv/r1;StoreB/kv/r2")
    # leg 1: ambient == selfhost single-source of the composed text
    assert got == admit(composed) == ""
    # leg 2: the reference agrees the composed text admits
    assert _ref(composed) == ("", "")


def test_ambient_route_dangling_realm_still_refuses(admit, admit_ambient):
    """r1 is in the manifest, r9 is nowhere: the surviving leg still dangles, so
    the ROUTE refusal stands — byte-identical to the composed single source."""
    router = (
        'component Router requires kv: Kv provides api: Api {\n'
        '  isolate kv in realms("r1", "r9")\n'
        '  provide api { fn go(k) { return kv.get(k) } }\n'
        '}'
    )
    store_a = (
        'component StoreA provides kv: Kv {\n'
        '  isolate kv in realm("r1")\n'
        '  provide kv { fn get(k) { return k } }\n'
        '}\n'
    )
    ambient_src = _ROUTE_SVCS + router
    composed = _ROUTE_SVCS + store_a + router
    got = admit_ambient(ambient_src, "StoreA/kv/r1")
    assert got == (
        "ROUTE|multi-realm bind of `kv` in Router names realm `r9`, but no "
        "component provides `kv` in realm `r9` (item 162: every routed realm "
        "needs a provider)")
    assert got == admit(composed)
    ref_tag, _ = _ref(composed)
    assert ref_tag == "ROUTE"


def test_ambient_link_refusal_ordered_against_internal_refusal(admit,
                                                               admit_ambient):
    """Diagnostic ordering: an ambient G2 conflict at an EARLIER line outranks a
    LATER internal refusal. The old code forwarded the internal refusal and never
    computed the link; slice 2 merges the seeded link with the internal refusals
    and reports the minimum by (line, seq) — exactly admit_src(manifest ++ src)."""
    early = ("component Early provides db: D "
             "{ provide db { fn q(s) { let x = s   return 0 } } }")
    late = ("component Late provides ap: D "
            "{ provide ap { fn q(s) { let x = nope   return 0 } } }")
    src = "service D { fn q(s: Str) -> Int }\n" + early + "\n" + late
    composed = ("service D { fn q(s: Str) -> Int }\n"
                "component OldStore provides db: D "
                "{ provide db { fn q(s) { let x = s   return 0 } } }\n"
                + early + "\n" + late)
    got = admit_ambient(src, "OldStore/db/")
    assert got == ("G2|provision conflict: key `db` is provided by both "
                   "OldStore and Early (G2)")
    assert got == admit(composed)
    ref_tag, _ = _ref(composed)
    assert ref_tag == "G2"


# ------------------------------------------------ item 186 slice 3: G3 across
# the manifest, the `!halted` header, manifest_wire(ir), and oracle A extended
# to a cross-manifest dependency cycle.

# A minimal running composition M and an incoming X that closes a cycle THROUGH
# M: M's `A` requires `b` (provided by X's `B`) and X's `B` requires `a`
# (provided by M's `A`). The cycle A -> B -> A spans the manifest boundary.
_G3_SVC = "service A { fn pa() -> Int } service B { fn pb() -> Int } "
_G3_M = ("component A requires b: B provides a: A "
         "{ provide a { fn pa() { return 0 } } } ")
_G3_X = ("component B requires a: A provides b: B "
         "{ provide b { fn pb() { return 0 } } }")


def test_manifest_wire_projects_provisions_and_requirements():
    """manifest_wire(IR(M)) renders both the provision row (`A/a/`) and the
    requirement row (`A<b`) of the running component, so the wire carries the
    edges the G3 union graph needs."""
    from revl import manifest_wire
    ir = compile_source(_G3_SVC + _G3_M, "m.rvl")
    wire = manifest_wire(ir)
    rows = set(wire.split(";"))
    assert "A/a/" in rows, wire
    assert "A<b" in rows, wire


def test_ambient_g3_cycle_through_manifest_oracle_A(admit, admit_ambient):
    """Oracle A extended to G3: a cycle that closes through the running manifest
    is refused, byte-identical on admit_ambient(X, wire(M)), admit_src(M ++ X),
    and the reference compile of M ++ X."""
    from revl import manifest_wire
    ir = compile_source(_G3_SVC + _G3_M, "m.rvl")
    wire = manifest_wire(ir)
    composed = _G3_SVC + _G3_M + _G3_X
    got = admit_ambient(_G3_SVC + _G3_X, wire)
    assert got == "G3|dependency cycle: A -> B -> A (G3)", got
    assert got == admit(composed)
    ref_tag, ref_msg = _ref(composed)
    assert ref_tag == "G3"
    assert ref_msg == got.split("|", 1)[1]


def test_ambient_g3_requirement_row_is_load_bearing(admit_ambient):
    """Without the requirement row (`A<b`) — the pre-slice-3 provisions-only
    wire — the edge back into the manifest is invisible and the same admission
    WRONGLY admits. This pins that the requirement row closed the hole."""
    assert admit_ambient(_G3_SVC + _G3_X, "A/a/") == ""


def test_ambient_halted_header_refuses_every_incoming(admit_ambient):
    """A `!halted` manifest refuses admission of every X, naming the halt —
    even a clean component that would otherwise admit (item 443)."""
    clean = ("service D { fn q(s: Str) -> Int } component NewStore provides "
             "db: D { provide db { fn q(s) { let x = s   return 0 } } }")
    assert admit_ambient(clean, "!halted;A/a/") == (
        "HALTED|admission against a halted composition is refused (item 443)")
    # the base invariant is unmoved: the same clean component admits against an
    # empty (non-halted) manifest.
    assert admit_ambient(clean, "") == ""


def test_ambient_unknown_and_garbled_row_kinds_refuse(admit_ambient):
    """An unknown row kind refuses naming the row, and a row of a kind the gate
    DOES know that does not carry that kind's fields refuses as a garbled wire —
    a withdrawal row naming no bare component, a handoff row naming no component,
    key and state type. A wire the gate cannot read fails closed."""
    clean = ("service D { fn q(s: Str) -> Int } component NewStore provides "
             "db: D { provide db { fn q(s) { let x = s   return 0 } } }")
    assert admit_ambient(clean, "?A/a/") == (
        "MANIFEST|unrecognized manifest row `?A/a/`")
    for row in ("-", "-OldStore/db/", "-Old<db"):
        assert admit_ambient(clean, "OldStore/db/;" + row) == (
            "MANIFEST|manifest replacement row `" + row
            + "` does not name a component"), row
    for row in ("OldStore=db", "OldStore=db:", "OldStore=:D",
                "OldStore=d/b:D"):
        assert admit_ambient(clean, row) == (
            "MANIFEST|manifest handoff row `" + row
            + "` does not name a component, a key and its state type"), row
    # a row that does not even START with an identifier is not a handoff row
    # missing its component; it is a row of no kind at all, and says so.
    assert admit_ambient(clean, "=db:D") == (
        "MANIFEST|unrecognized manifest row `=db:D`")


# ---------------------------------------- item 186, the REPLACEMENT wave, part 1
#
# `-C` withdrawal rows, G2/ROUTE/G3 against `M \\ R`, the unmet-consumer refusal,
# and ORACLE B — the differential that builds the running manifest on BOTH
# sides, which is what the roadmap asked item 186 for and what slices 1-3 could
# not have: once a replacement is in play the `admit_ambient(X, wire(M)) ==
# admit_src(M ++ X)` equivalence of oracle A breaks by construction (a hot-swap
# OVERRIDES what the manifest holds, where the composed text CONFLICTS with it).
#
# Oracle B therefore derives both sides from ONE artifact: the reference
# compiles `M` to `IR(M)`; `revl.manifest_wire(ir, replacing=R)` renders `IR(M)`
# onto the gate's wire; and the first `TAG|message` of
# `compile_source(X, manifest=IR(M), replacing=R)` is compared byte-for-byte
# against `admit_ambient(X, wire)`.
#
# FAILURE DIRECTION of the one refusal this adds (`withdraws the running
# provider of ...`): fail-CLOSED. The running composition keeps running and the
# admission is what does not happen. Its scope is exactly the transition met ->
# unmet: a requirement already unmet before the admission stays admissible, a
# routed key is left to the item-162 per-realm check, and the match is
# per-(key, realm) so re-providing a withdrawn key in another realm does not
# satisfy a shared-realm consumer. The controls below pin all three, so the
# refusal cannot pass by refusing everything.

_W_SVCS = ("service D { fn q(s: Str) -> Int }\n"
           "service C { fn g(k: Str) -> Str }\n")
_W_DB = ('component Db provides db: D {\n'
         '  provide db { fn q(s) { let x = s   return 0 } }\n'
         '}\n')
_W_STORE = ('component Store requires db: D provides cache: C {\n'
            '  provide cache { fn g(k) { return k } }\n'
            '}\n')
#: The running composition M: one provider, one retained consumer of it. The
#: smallest shape in which a withdrawal can strand something.
_W_M = _W_SVCS + _W_DB + _W_STORE

#: `Db` redeclared WITHOUT its `db` provision — the implicit same-name
#: replacement `compile_files` performs, and the common hot-swap shape.
_W_X_DROPS = (_W_SVCS + 'component Db provides other: C {\n'
              '  provide other { fn g(k) { return k } }\n'
              '}')
#: The legitimate replacement: same name, key re-provided in the same realm.
_W_X_KEEPS = (_W_SVCS + 'component Db provides db: D {\n'
              '  provide db { fn q(s) { let x = s   return 1 } }\n'
              '}')

_W_LOST_DB = (
    "G2|this admission withdraws the running provider of `db` (`Db`) and "
    "nothing provides it again, but the running component `Store` still "
    "requires it (G2)")


def _ref_ambient(src: str, running_src: str,
                 replacing: tuple[str, ...] = ()) -> str:
    """ORACLE B, reference leg: the FIRST verdict of
    `compile_source(X, manifest=IR(M), replacing=R)`, on the gate's
    "<TAG>|<message>" wire ("" when the reference admits)."""
    ir = compile_source(running_src, "running.rvl")
    try:
        compile_source(src, "diff.rvl", manifest=ir, replacing=replacing)
        return ""
    except RevlErrors as error:
        first = error.errors[0]
        return _classify(first) + "|" + first.message
    except RevlError as error:
        return _classify(error) + "|" + error.message


def _gate_ambient(admit_ambient, src: str, running_src: str,
                  replacing: tuple[str, ...] = ()) -> str:
    """ORACLE B, gate leg: `admit_ambient(X, manifest_wire(IR(M), R))`.

    An empty `R` renders the plain slice-1-3 wire (no withdrawal row), which is
    what keeps the two controls below runnable against a gate that has no
    replacement support at all."""
    from revl import manifest_wire
    ir = compile_source(running_src, "running.rvl")
    wire = manifest_wire(ir, replacing=replacing) if replacing else manifest_wire(ir)
    return admit_ambient(src, wire)


def test_manifest_wire_renders_the_withdrawal_rows():
    """`replacing=R` renders one `-C` row per withdrawn component, after the
    composition rows it acts on — the wire's carrier for `compile_files`'
    `replacing=`, so `R` is a property of the admission CALL and never
    something the incoming text can assert about itself."""
    from revl import manifest_wire
    ir = compile_source(_W_M, "running.rvl")
    rows = manifest_wire(ir, replacing=("Db",)).split(";")
    assert rows[-1] == "-Db"
    assert "Db/db/" in rows and "Store<db" in rows
    # no `replacing` renders no withdrawal row: slices 1-3 are byte-identical
    assert manifest_wire(ir) == ";".join(rows[:-1])


def test_manifest_wire_realm_qualifies_a_requirement_row():
    """A running consumer that resolves its required key in a named realm
    renders `C<k/r`, so the gate's per-(key, realm) reasoning matches `_link`'s
    instead of assuming the shared realm."""
    from revl import manifest_wire
    src = (_W_SVCS
           + 'component Db provides db: D {\n'
             '  isolate db in realm("t1")\n'
             '  provide db { fn q(s) { let x = s   return 0 } }\n'
             '}\n'
             'component Store requires db: D provides cache: C {\n'
             '  isolate db in realm("t1")\n'
             '  provide cache { fn g(k) { return k } }\n'
             '}\n')
    rows = set(manifest_wire(compile_source(src, "running.rvl")).split(";"))
    assert "Db/db/t1" in rows, rows
    assert "Store<db/t1" in rows, rows


def test_oracle_b_implicit_replacement_that_strands_a_consumer(admit,
                                                               admit_ambient):
    """ORACLE B, the refusal. `Db` is redeclared without `db`; `Store` is
    RETAINED and still requires it. Both sides refuse with the same string.

    Fails on main in the ADMISSION direction: the gate saw a key leave the
    provider table and a retained consumer with no edge, so it had nothing to
    report and wrongly ADMITTED."""
    got = _gate_ambient(admit_ambient, _W_X_DROPS, _W_M)
    assert got == _W_LOST_DB, got
    assert got == _ref_ambient(_W_X_DROPS, _W_M)


def test_oracle_b_explicit_withdrawal_row_strands_a_consumer(admit_ambient):
    """The same loss reached through an explicit `-Db` row rather than a
    redeclaration: the incoming text mentions `Db` nowhere. Both sides refuse
    identically, and the gate anchors the refusal at line 0 because the
    withdrawn provider has no declaration in this text."""
    fresh = (_W_SVCS + 'component Fresh provides other: C {\n'
             '  provide other { fn g(k) { return k } }\n'
             '}')
    got = _gate_ambient(admit_ambient, fresh, _W_M, replacing=("Db",))
    assert got == _W_LOST_DB, got
    assert got == _ref_ambient(fresh, _W_M, replacing=("Db",))


def test_oracle_b_re_providing_in_another_realm_does_not_satisfy_the_consumer(
        admit_ambient):
    """The case a realm-blind check would have wrongly admitted: the
    replacement re-provides `db`, but isolated into realm `t1`, while `Store`
    resolves `db` in the SHARED realm. The key is still lost to that consumer,
    so both sides refuse."""
    realmed = (_W_SVCS + 'component Db provides db: D {\n'
               '  isolate db in realm("t1")\n'
               '  provide db { fn q(s) { let x = s   return 0 } }\n'
               '}')
    got = _gate_ambient(admit_ambient, realmed, _W_M)
    assert got == _W_LOST_DB, got
    assert got == _ref_ambient(realmed, _W_M)


def test_oracle_b_a_legitimate_replacement_still_admits(admit_ambient):
    """NON-VACUITY. The ordinary hot-swap — same name, same key, same realm —
    ADMITS on both sides. On main the gate refused it with a spurious G2
    provision conflict, because the link ran against `M` rather than `M \\ R`
    and the withdrawn provider was still in the seeded table."""
    got = _gate_ambient(admit_ambient, _W_X_KEEPS, _W_M)
    assert got == "", got
    assert got == _ref_ambient(_W_X_KEEPS, _W_M) == ""


def test_oracle_b_an_already_unmet_requirement_stays_admissible(admit_ambient):
    """NON-VACUITY, scope. `Store` requires `db` and NOTHING ever provided it;
    the admission withdraws `Aux`, which no one consumes. Only the transition
    met -> unmet is a refusal — an incremental composition legitimately admits
    a consumer before its provider — so both sides admit."""
    running = (_W_SVCS + _W_STORE
               + 'component Aux provides aux: C {\n'
                 '  provide aux { fn g(k) { return k } }\n'
                 '}\n')
    drops_aux = (_W_SVCS + 'component Aux provides other: C {\n'
                 '  provide other { fn g(k) { return k } }\n'
                 '}')
    got = _gate_ambient(admit_ambient, drops_aux, running)
    assert got == "", got
    assert got == _ref_ambient(drops_aux, running) == ""


def test_ambient_admission_without_a_withdrawal_is_unchanged(admit_ambient):
    """NON-VACUITY, the other side of the gate: with nothing withdrawn, a
    retained running consumer is no reason to refuse anything. Passes on main
    too — the withdrawal check is inert unless this admission drops something."""
    fresh = (_W_SVCS + 'component Fresh provides other: C {\n'
             '  provide other { fn g(k) { return k } }\n'
             '}')
    got = _gate_ambient(admit_ambient, fresh, _W_M)
    assert got == "", got
    assert got == _ref_ambient(fresh, _W_M) == ""


def test_withdrawing_the_consumer_itself_releases_the_key(admit_ambient):
    """The composition's own escape hatch, as the design note words it: "a
    composition that wants a key gone unloads the consumer first". With both
    `Db` and `Store` withdrawn there is no retained consumer left, so the same
    drop admits."""
    fresh = (_W_SVCS + 'component Fresh provides other: C {\n'
             '  provide other { fn g(k) { return k } }\n'
             '}')
    got = _gate_ambient(admit_ambient, fresh, _W_M, replacing=("Db", "Store"))
    assert got == "", got
    assert got == _ref_ambient(fresh, _W_M, replacing=("Db", "Store")) == ""


def test_withdrawal_row_for_a_component_that_is_not_running_withdraws_nothing(
        admit_ambient):
    """A `-C` naming a component the manifest does not hold is a no-op, exactly
    as `replacing=` is on the reference side: it matches no row, so nothing is
    lost and the admission is decided on its own merits."""
    fresh = (_W_SVCS + 'component Fresh provides other: C {\n'
             '  provide other { fn g(k) { return k } }\n'
             '}')
    got = _gate_ambient(admit_ambient, fresh, _W_M, replacing=("Nowhere",))
    assert got == "", got
    assert got == _ref_ambient(fresh, _W_M, replacing=("Nowhere",)) == ""


def test_a_replacement_no_longer_conflicts_with_what_it_withdraws(admit_ambient):
    """G2 runs against `M \\ R`. A key the admission WITHDRAWS is out of the
    seeded table, so taking it over under a new component name is not a
    conflict — which is what makes a replacement expressible at all. A key a
    RETAINED component provides is untouched, and re-providing it still
    conflicts, on both sides."""
    running = (_W_M + 'component Aux provides aux: C {\n'
               '  provide aux { fn g(k) { return k } }\n'
               '}\n')
    takeover = (_W_SVCS + 'component NewAux provides aux: C {\n'
                '  provide aux { fn g(k) { return k } }\n'
                '}')
    got = _gate_ambient(admit_ambient, takeover, running, replacing=("Aux",))
    assert got == "", got
    assert got == _ref_ambient(takeover, running, replacing=("Aux",)) == ""

    clash = (_W_SVCS + 'component NewCache provides cache: C {\n'
             '  provide cache { fn g(k) { return k } }\n'
             '}')
    got = _gate_ambient(admit_ambient, clash, running, replacing=("Aux",))
    assert got == ("G2|provision conflict: key `cache` is provided by both "
                   "Store and NewCache (G2)"), got
    assert got == _ref_ambient(clash, running, replacing=("Aux",))


def test_ambient_g3_cycle_survives_a_withdrawal_of_an_unrelated_component(
        admit_ambient):
    """The G3 union graph is rebuilt over `M \\ R`: a cycle that closes through
    a RETAINED manifest component is still seen when the admission withdraws a
    different one."""
    running = (_G3_SVC + _G3_M
               + 'component Spare provides s: B { provide s { fn pb() { return 0 } } }')
    got = _gate_ambient(admit_ambient, _G3_SVC + _G3_X, running,
                        replacing=("Spare",))
    assert got == "G3|dependency cycle: A -> B -> A (G3)", got


# ------------------------------------------- the service block (issue #346)
#
# `manifest_wire` grew a SERVICE BLOCK: a `!services` header asserting the list
# is exhaustive, then one `:S` row per service the running composition declares.
# The consumer is the rust crate's admission certifier, which needs the running
# NAMES to tell a fresh interface from a redeclaration. This fold has nothing to
# compute from them - a service declaration is no provision, no requirement, no
# graph node and no withdrawable component - so the property held here is that it
# changes NO verdict.
#
# It is held by ORACLE B rather than by a suite of its own: the block rides on
# every wire `manifest_wire` renders, so every oracle-B case above already runs
# against it, and the two below name that explicitly (one over the replacement
# wave's own rows, so the two additions are checked by one differential).


def test_manifest_wire_projects_the_service_block():
    """The projection renders the header and one row per declared service, in
    declaration order, between the composition rows and the withdrawal rows: a
    service declaration describes the composition, and a withdrawal acts on what
    precedes it, so `-C` stays last.

    Each row carries the service's OPERATION names after its name (T4b), which
    is what lets a candidate's call through a required key be resolved against
    the RUNNING declaration and not only against its name. The comma is the
    claim: `:A,pa` says the surface is exactly `pa`, and a bare `:A` — every
    wire a producer with no operation table renders — says nothing about it.

    Each operation name carries its own declared PARAMETER LIST behind it
    (issue #346), one level of the same claim down: `pa()` says `pa` takes no
    parameter, while a bare `pa` says nothing about its arguments. That is what
    lets the call be TYPED against the running declaration and not only
    resolved against it.

    A PLAIN operation carries its declared RETURN after the list
    (`pa():Int`, docs/design/457 T6), the last level of the same claim: it is
    what lets a candidate's provide-method body be typed against the running
    declaration. An operation carrying any marking has its return WITHHELD, so
    silence there is silence about the result."""
    from revl import manifest_wire

    ir = compile_source(_G3_SVC + _G3_M, "m.rvl")
    assert manifest_wire(ir).endswith(";!services;:A,pa():Int;:B,pb():Int"), \
        manifest_wire(ir)
    rows = manifest_wire(ir, replacing=("A",)).split(";")
    assert rows[-1] == "-A"
    assert rows[-4:-1] == ["!services", ":A,pa():Int", ":B,pb():Int"]
    # the composition rows keep their exact positions and order, so the G3 DFS
    # seed order cannot have moved
    assert rows[:rows.index("!services")] == manifest_wire(ir).split(
        ";")[:rows.index("!services")]


# ---- docs/design/457 T4b: the requirement resolved against the RUNNING service

#: The issue-346 harness scenario verbatim (bench/admission_latency.py): a
#: running `Store` provided by `Kv` and consumed by `App`. The candidates below
#: are the two questions a drafting agent asks about it.
_T4B_RUNNING = """
service Store {
  fn get(key: Str) -> Str
  fn bump(n: Int) -> Int
  emission fn put(key: Str, value: Str)
}
service AppSvc { fn ping() -> Str }

component Kv provides store: Store {
  let m = effect Map.new() undo m.drop()
  provide store {
    fn get(key) = key
    fn bump(n) = n
    fn put(key, value) = value
  }
}
component App requires store: Store provides app: AppSvc {
  provide app { fn ping() = store.get("boot") }
}
"""

#: Calls an operation the running `Store` declares: the reference admits it
#: INTO the composition, and refuses it standalone for the service's absence.
_T4B_CANDIDATE = """
service Cache { fn lookup(key: Str) -> Str }
component CacheLayer requires store: Store provides cache: Cache {
  provide cache { fn lookup(key) = store.get(key) }
}
"""

#: The same shape calling an operation the running `Store` does NOT declare.
#: Only a reader that resolved the requirement against the running declaration
#: can tell the two apart.
_T4B_MISSING = """
service Cache { fn lookup(key: Str) -> Str }
component CacheMiss requires store: Store provides cache: Cache {
  provide cache { fn lookup(key) = store.nonexistent(key) }
}
"""


def test_a_required_running_service_resolves_its_operations(admit_ambient):
    """ORACLE B over the A6 member rule: a candidate whose `requires store:
    Store` is satisfied by the RUNNING composition is checked against the
    running service's declared operations, and agrees with the reference on
    both answers — admitted for an operation `Store` declares, refused in the
    reference's own words for one it does not.

    This is the half `test_the_manifest_gap_is_priced_not_hidden` calls
    requirement RESOLUTION: before it, the wire carried service NAMES and the
    gate could say only that `Store` exists."""
    assert _gate_ambient(admit_ambient, _T4B_CANDIDATE, _T4B_RUNNING) == ""
    assert _ref_ambient(_T4B_CANDIDATE, _T4B_RUNNING) == ""

    got = _gate_ambient(admit_ambient, _T4B_MISSING, _T4B_RUNNING)
    assert got == "A6|`store.nonexistent` is not a method of service Store", got
    assert got == _ref_ambient(_T4B_MISSING, _T4B_RUNNING)


def test_a_wire_that_makes_no_operation_claim_decides_no_member(admit_ambient):
    """The frontier of the same rule, pinned rather than left to be discovered.

    A `:S` row with no comma names a running service and says NOTHING about its
    surface — that is every wire a producer without an operation table renders.
    Reading it as the EMPTY surface would refuse every call through that
    requirement, which is the false-alarm direction this gate may not err in, so
    it decides no member at all. The NAME still resolves, so the rule the
    previous slice landed is untouched."""
    named_only = "Kv/store/;App/app/;App<store;!services;:Store;:AppSvc"
    assert admit_ambient(_T4B_MISSING, named_only) == ""
    assert admit_ambient(_T4B_CANDIDATE, named_only) == ""
    # ... and the SAME wire carrying the claim refuses, so the silence is what
    # is doing the work rather than the program being harmless
    claimed = "Kv/store/;App/app/;App<store;!services;:Store,get,bump,put;:AppSvc,ping"
    assert admit_ambient(_T4B_MISSING, claimed) == (
        "A6|`store.nonexistent` is not a method of service Store")
    assert admit_ambient(_T4B_CANDIDATE, claimed) == ""


def test_the_empty_operation_claim_is_a_claim(admit_ambient):
    """`:S,` is the running service that declares NO operation — a claim, and a
    different one from `:S`. Every call through a requirement bound to it is
    refused, which is what makes the trailing comma load-bearing rather than
    cosmetic."""
    empty_claim = "Kv/store/;App/app/;App<store;!services;:Store,;:AppSvc,ping"
    assert admit_ambient(_T4B_CANDIDATE, empty_claim) == (
        "A6|`store.get` is not a method of service Store")


@pytest.mark.parametrize("row", [":Store,get,", ":Store,,get", ":Store,ge t",
                                 ":Store,get/put"])
def test_a_garbled_operation_list_refuses_the_wire(admit_ambient, row):
    """A malformed operation list fails the WIRE by name. Reading it as a
    shorter surface would refuse calls the reference admits, and skipping it
    would leave a claim half-read: a wire the gate cannot read decides
    nothing at all."""
    got = admit_ambient(_T4B_CANDIDATE, f"Kv/store/;!services;{row}")
    assert got.startswith("MANIFEST|"), got
    assert "does not name an operation" in got or "does not name a service" in got


def test_manifest_wire_makes_no_service_claim_for_a_manifest_dict():
    """A manifest DICT carries components and no service table, and an absent
    table is not an empty one. The projection emits no block for it, so a reader
    is told nothing rather than told the composition declares nothing."""
    from revl import manifest_wire

    ir = compile_source(_G3_SVC + _G3_M, "m.rvl")
    assert "!services" not in manifest_wire(ir["manifest"])


def test_oracle_b_the_service_block_moves_no_verdict(admit, admit_ambient):
    """ORACLE B over the block: both legs derived from one artifact, with the
    block on the wire the projection renders. The cross-manifest G3 cycle is
    still named identically by the gate, by the single-source composition, and by
    the reference."""
    from revl import manifest_wire

    ir = compile_source(_G3_SVC + _G3_M, "m.rvl")
    wire = manifest_wire(ir)
    assert "!services" in wire.split(";"), wire
    got = admit_ambient(_G3_SVC + _G3_X, wire)
    assert got == "G3|dependency cycle: A -> B -> A (G3)", got
    assert got == admit(_G3_SVC + _G3_M + _G3_X)
    assert got == _ref_ambient(_G3_SVC + _G3_X, _G3_SVC + _G3_M)


def test_oracle_b_the_service_block_beside_a_withdrawal(admit_ambient):
    """ORACLE B where the two item-186 additions MEET: a wire carrying both the
    replacement wave's withdrawal row and the service block. The unmet-consumer
    refusal is unmoved, in the reference's own words, and the block is not what
    decides it."""
    fresh = _W_SVCS + ('component Fresh provides other: C {\n'
                       '  provide other { fn g(k) { return k } }\n'
                       '}')
    got = _gate_ambient(admit_ambient, fresh, _W_M, replacing=("Db",))
    assert got == _W_LOST_DB, got
    assert got == _ref_ambient(fresh, _W_M, replacing=("Db",))
    # and the same wire with the block STRIPPED answers identically, which is
    # what makes "the block decides nothing here" a measurement
    from revl import manifest_wire

    ir = compile_source(_W_M, "running.rvl")
    wire = manifest_wire(ir, replacing=("Db",))
    stripped = ";".join(r for r in wire.split(";")
                        if r != "!services" and not r.startswith(":"))
    assert stripped != wire
    assert admit_ambient(fresh, stripped) == got


def test_ambient_malformed_service_row_refuses_naming_the_row(admit_ambient):
    """A row whose marker is recognized and whose name is not still refuses BY
    NAME - the block is parsed, not skipped - and it is held to the same bare
    identifier rule the wave's withdrawal name is."""
    clean = ("service D { fn q(s: Str) -> Int } component NewStore provides "
             "db: D { provide db { fn q(s) { let x = s   return 0 } } }")
    assert admit_ambient(clean, ":") == (
        "MANIFEST|manifest service row `:` does not name a service")
    assert admit_ambient(clean, ":9bad") == (
        "MANIFEST|manifest service row `:9bad` does not name a service")
    assert admit_ambient(clean, ":A/b") == (
        "MANIFEST|manifest service row `:A/b` does not name a service")
    assert admit_ambient(clean, "!service") == (
        "MANIFEST|unrecognized manifest header row `!service`")
# ---------------------------------------------- item 186 / issue #1036: ROUTE
# ROWS, and the per-realm loss of a ROUTED RUNNING consumer.
#
# Wave part 1 left one live reference/gate divergence in the FALSE-ADMIT
# direction, and named it rather than reporting it under a tag that does not
# describe it. Route rows were absent from the wire, so when a routed running
# consumer's realm lost its provider the reference refused it (item 162's
# link-time per-realm check, which walks the ambient entries too) and the gate
# ADMITTED: the running consumer stranded, with nothing said anywhere.
#
# The wire grows one row kind, `C>k/r1,r2` — the realms a running component
# binds a key across, in declaration order. The requirement row's `*` marker
# said a key was routed; this says WHERE, which is the half the per-realm check
# needs. `admit_ambient` then runs that check over the running composition's
# routes, under ITEM 162's OWN TAG AND MESSAGE: the withdrawal check answers
# "this key became unmet", this one answers "this realm has no provider", and
# reporting the second under the first's name would teach the reader the wrong
# rule.
#
# FAILURE DIRECTION: fail-CLOSED. Every refusal here is an admission that does
# not happen; the running composition keeps running, its routed consumer still
# bound to the providers it has. The scope is exactly the reference's — a realm
# named by a route with no provider in the resulting per-(key, realm) table —
# and the two non-vacuity controls below pin that a legitimate routed
# replacement and an untouched routed key both still admit, on BOTH sides.

_R_SVCS = ("service Kv { fn get(k: Str) -> Str }\n"
           "service Api { fn go(k: Str) -> Str }\n")
_R_STORE_A = ('component StoreA provides kv: Kv {\n'
              '  isolate kv in realm("r1")\n'
              '  provide kv { fn get(k) { return k } }\n'
              '}\n')
_R_STORE_B = ('component StoreB provides kv: Kv {\n'
              '  isolate kv in realm("r2")\n'
              '  provide kv { fn get(k) { return k } }\n'
              '}\n')
_R_ROUTER = ('component Router requires kv: Kv provides api: Api {\n'
             '  isolate kv in realms("r1", "r2") strategy(round_robin)\n'
             '  provide api { fn go(k) { return kv.get(k) } }\n'
             '}\n')
#: The running composition: two per-realm providers and a router bound across
#: both. The smallest shape in which a realm can lose its provider.
_R_M = _R_SVCS + _R_STORE_A + _R_STORE_B + _R_ROUTER

#: `StoreB` redeclared WITHOUT its `kv` provision: realm `r2` loses its only
#: provider while `Router` keeps routing across it.
_R_X_DROPS = (_R_SVCS + 'component StoreB provides other: Api {\n'
              '  provide other { fn go(k) { return k } }\n'
              '}')
#: The legitimate routed replacement: same name, same key, same realm.
_R_X_KEEPS = (_R_SVCS + 'component StoreB provides kv: Kv {\n'
              '  isolate kv in realm("r2")\n'
              '  provide kv { fn get(k) { return k } }\n'
              '}')
#: An unrelated arrival: nothing the route depends on moves.
_R_X_FRESH = (_R_SVCS + 'component Fresh provides other: Api {\n'
              '  provide other { fn go(k) { return k } }\n'
              '}')

_R_LOST_R2 = (
    "ROUTE|multi-realm bind of `kv` in Router names realm `r2`, but no "
    "component provides `kv` in realm `r2` (item 162: every routed realm "
    "needs a provider)")


def test_manifest_wire_renders_the_route_rows():
    """`manifest_wire` renders a running component's multi-realm bind as
    `C>k/r1,r2`, in the realm order the route declared — the order the per-realm
    check walks, so which realm a refusal names first is the reference's choice,
    not an accident.

    A route row is a COMPOSITION row: it says what one running component binds
    across which realms, so it sits WITH its component, after that component's
    requirement rows and ahead of the service block, which describes the whole
    composition. The withdrawal rows stay last, because a withdrawal acts on
    everything that precedes it."""
    from revl import manifest_wire
    ir = compile_source(_R_M, "running.rvl")
    rows = manifest_wire(ir).split(";")
    assert "Router>kv/r1,r2" in rows, rows
    # the routed marker stays: it is what keeps the routed key out of the
    # single-realm table and out of the withdrawal check
    assert rows.index("Router<*kv") < rows.index("Router>kv/r1,r2"), rows
    # ... and the whole ordering of the combined wire, in one line
    assert rows == ["StoreA/kv/r1", "StoreB/kv/r2", "Router/api/", "Router<*kv",
                    "Router>kv/r1,r2", "!services", ":Kv,get(k:Str):Str",
                    ":Api,go(k:Str):Str"], rows
    # the withdrawal row stays last, after the service block
    assert manifest_wire(ir, replacing=("StoreB",)).split(";")[-1] == "-StoreB"
    # a composition with no route renders no route row (the earlier slices are
    # byte-identical)
    assert ">" not in manifest_wire(compile_source(_W_M, "running.rvl"))


def test_a_wire_carrying_both_a_service_block_and_a_route_row(admit_ambient):
    """The two row kinds that landed together, on one wire. The service block is
    inert for the fold and the route row is not, so the interaction to pin is
    that neither disturbs the other: the block moves no verdict, the route legs
    still refuse the realm that lost its provider, and a `:S` row sitting after
    the route rows does not swallow them."""
    from revl import manifest_wire
    wire = manifest_wire(compile_source(_R_M, "running.rvl"))
    assert "!services" in wire.split(";") and "Router>kv/r1,r2" in wire.split(";")
    assert admit_ambient(_R_X_DROPS, wire) == _R_LOST_R2
    assert admit_ambient(_R_X_DROPS, wire) == _ref_ambient(_R_X_DROPS, _R_M)
    # the block really is inert here: stripping it changes no verdict, in both
    # the refusing and the admitting direction
    blockless = ";".join(r for r in wire.split(";")
                         if r != "!services" and not r.startswith(":"))
    assert admit_ambient(_R_X_DROPS, blockless) == _R_LOST_R2
    assert admit_ambient(_R_X_KEEPS, wire) == admit_ambient(_R_X_KEEPS, blockless) == ""
    # and the combined wire is nowhere near the fold's row bound
    assert len(wire.split(";")) < 512


def test_oracle_b_a_routed_running_consumer_loses_a_realms_provider(
        admit_ambient):
    """ORACLE B, the refusal this closes. `StoreB` is redeclared without `kv`,
    so realm `r2` has no provider while the RUNNING `Router` still routes
    across it. Both sides refuse with the same string, under item 162's tag.

    Fails on main in the ADMISSION direction: the wire carried no route legs,
    so the gate could not ask which realms `Router` routed and admitted."""
    got = _gate_ambient(admit_ambient, _R_X_DROPS, _R_M)
    assert got == _R_LOST_R2, got
    assert got == _ref_ambient(_R_X_DROPS, _R_M)


def test_oracle_b_routed_realm_loss_through_an_explicit_withdrawal_row(
        admit_ambient):
    """The same loss reached through an explicit `-StoreB` row: the incoming
    text mentions `StoreB` nowhere. Both sides refuse identically."""
    got = _gate_ambient(admit_ambient, _R_X_FRESH, _R_M, replacing=("StoreB",))
    assert got == _R_LOST_R2, got
    assert got == _ref_ambient(_R_X_FRESH, _R_M, replacing=("StoreB",))


def test_the_route_row_is_what_closes_the_routed_realm_loss(admit_ambient):
    """The row is LOAD-BEARING. The SAME admission against the pre-#1036 wire —
    routed marker, no legs — is invisible to the gate and admits, while the
    reference refuses it. This is the divergence, pinned to the row that
    removes it, so a projection that stopped rendering route rows would red
    here rather than quietly reopening the false admit."""
    from revl import manifest_wire
    ir = compile_source(_R_M, "running.rvl")
    legless = ";".join(row for row in manifest_wire(ir).split(";")
                       if ">" not in row)
    assert admit_ambient(_R_X_DROPS, legless) == ""
    assert _ref_ambient(_R_X_DROPS, _R_M) == _R_LOST_R2


def test_oracle_b_a_legitimate_routed_replacement_still_admits(admit_ambient):
    """NON-VACUITY. The ordinary routed hot-swap — same name, same key, same
    realm — ADMITS on both sides. The check refuses a realm with no provider,
    not a realm whose provider changed hands."""
    got = _gate_ambient(admit_ambient, _R_X_KEEPS, _R_M)
    assert got == "", got
    assert got == _ref_ambient(_R_X_KEEPS, _R_M) == ""


def test_oracle_b_a_routed_key_that_stays_provided_is_untouched(admit_ambient):
    """NON-VACUITY, the other side. Nothing the route depends on is withdrawn —
    an unrelated component arrives — so the routed running consumer is not
    reasoned about at all and both sides admit. Passes on main too."""
    got = _gate_ambient(admit_ambient, _R_X_FRESH, _R_M)
    assert got == "", got
    assert got == _ref_ambient(_R_X_FRESH, _R_M) == ""


def test_oracle_b_a_routed_running_consumer_still_carries_its_g3_edges(
        admit_ambient):
    """The legs are EDGES as well as an existence check: the reference builds
    one provider -> consumer edge per routed realm for an ambient entry too. A
    cycle that closes through a ROUTED running consumer is therefore seen,
    where before the route row the wire contributed no edge at all and the
    cycle was missed."""
    cyclic = (_R_SVCS + 'component StoreB requires api: Api provides kv: Kv {\n'
              '  isolate kv in realm("r2")\n'
              '  provide kv { fn get(k) { return api.go(k) } }\n'
              '}')
    got = _gate_ambient(admit_ambient, cyclic, _R_M)
    assert got == "G3|dependency cycle: Router -> StoreB -> Router (G3)", got
    assert got == _ref_ambient(cyclic, _R_M)


def test_a_malformed_route_row_refuses_rather_than_dropping_the_legs(
        admit_ambient):
    """A route row the gate cannot read is a garbled wire and refuses by name,
    exactly as a garbled withdrawal row does. Fail-closed: a row that parses
    into a route with no legs is the blindness this row kind removes."""
    clean = (_W_SVCS + 'component Fresh provides other: C {\n'
             '  provide other { fn g(k) { return k } }\n'
             '}')
    assert admit_ambient(clean, "Router/api/;Router>kv") == (
        "MANIFEST|manifest route row `Router>kv` does not name a component, "
        "a key and its realms")
    assert admit_ambient(clean, "Router/api/;>kv/r1") == (
        "MANIFEST|unrecognized manifest row `>kv/r1`")


# ------------------------------- item 186, the REPLACEMENT wave, part 3 (419c)
#
# REFUSAL ORDERING when an ambient admission produces SEVERAL true refusals.
# Item 419c's single-source half landed with the collecting sink: `admit_src`
# reports the minimum by `(line, seq)`, the reference's `diagnostics[0]`. The
# ambient half is the same question with one more producer in the sink — the
# unmet-consumer WITHDRAWAL, which is neither an internal component refusal nor
# a link refusal — and `seq` is what decides a LINE TIE.
#
# The reference's phase order (`check_and_lower`) is:
#
#     component loop -> _admit_provision_withdrawal -> _check_spawn_emission_bounds
#                    -> _check_spawn_attenuation -> _link (BOOT, G2, ROUTE, G3)
#
# The gate appended the withdrawal verdicts AFTER its whole non-link sink, which
# put them behind the spawn bounds and the BOOT count. On distinct lines that is
# unobservable (the line decides), so the part-1 corpus — one refusal per
# program — could not see it. On a TIE it flips the winner: measured over 660
# generated multi-refusal admissions, 12 diverged, in exactly two families
# (a withdrawal tying with a G4 spawn-emission bound, and a withdrawal tying
# with the BOOT count). `collect_nonlink` now takes the ambient verdicts and
# splices them at the reference's own phase position, so `seq` agrees too.
#
# A tie is not only the `_oneline` degenerate case: two components written on
# ONE source line tie as well, which is the `glued` layout below.
#
# FAILURE DIRECTION: unchanged, fail-CLOSED. Nothing here changes WHICH
# admissions are refused — every program in this corpus is refused by both sides
# before and after — only WHICH of its true refusals is named. The standard
# #1034 set is the one being kept: a refusal must carry the tag that describes
# the finding, so a withdrawal must not be reported under a spawn bound's name
# (or the reverse) merely because the two landed on one line.

_MO_SVCS = (_W_SVCS
            + "service Bus { emission fn publish(topic: Str) }\n"
            + "service Kv2 { emission[kv2] fn write(row: Str) -> Int }\n"
            + "service Task { emission[kv2] fn go() -> Int }\n"
            + "service Sup { fn run() -> Int }\n"
            + "service Env { fn a() -> Str }\n"
            + "service Env2 { fn b() -> Str }\n")

#: the implicit withdrawal: `Db` redeclared without `db`, stranding `Store`.
_MO_WITHDRAW = ('component Db provides other: C '
                '{ provide other { fn g(k) { return k } } }')
#: a G4/G6 spawn-emission bound (`_check_spawn_emission_bounds`) — the reference
#: collects this AFTER the withdrawal.
_MO_SPAWN = (
    'component Worker requires kv2: Kv2 provides task: Task '
    '{ provide task { fn go() { emit kv2.write("x")  return 0 } } }\n'
    'component Supervisor provides sup: Sup '
    '{ provide sup { fn run() { let w = effect spawn Worker with { } '
    'undo w.dispose()  return 0 } } }')
#: the BOOT count (item 350), decided at the head of `_link` — also after the
#: withdrawal on the reference.
_MO_BOOT = ('boot component B1 provides e1: Env '
            '{ config { x: Str } provide e1 { fn a() = config.x } }\n'
            'boot component B2 provides e2: Env2 '
            '{ config { y: Str } provide e2 { fn b() = config.y } }')
#: an ordinary component-loop G4 — collected BEFORE the withdrawal on both
#: sides, so this family never moved.
_MO_G4 = ('component Zed requires bus: Bus '
          '{ effect bus.publish("x") undo bus.publish("y") }')

_MO_SPAWN_BOUND = ("G4|`Sup.run` is declared plain, but it spawns `Worker`, "
                   "which emits through `kv2`")
_MO_TWO_BOOTS = ("BOOT|a composition declares at most one `boot` component, "
                 "found B1, B2")


def _mo_src(fragments: list[str], layout: str) -> str:
    """One admission text from the fragments, in one of three LINE LAYOUTS.

    `separate` gives every component its own line (no tie); `glued` puts the
    component fragments on ONE source line while the service preamble keeps its
    own (the realistic tie); `oneline` collapses the whole program (every line
    is 1, the `_oneline` degenerate tie the single-source corpus already uses).
    """
    body = "\n".join(fragments)
    if layout == "separate":
        return _MO_SVCS + body + "\n"
    if layout == "glued":
        return _MO_SVCS + _oneline(body) + "\n"
    return _oneline(_MO_SVCS + body)


_MO_PAIRS = [
    ("withdrawal then spawn bound", [_MO_WITHDRAW, _MO_SPAWN]),
    ("spawn bound then withdrawal", [_MO_SPAWN, _MO_WITHDRAW]),
    ("withdrawal then two boots", [_MO_WITHDRAW, _MO_BOOT]),
    ("two boots then withdrawal", [_MO_BOOT, _MO_WITHDRAW]),
    ("withdrawal then a component G4", [_MO_WITHDRAW, _MO_G4]),
    ("a component G4 then withdrawal", [_MO_G4, _MO_WITHDRAW]),
    ("withdrawal, spawn bound and two boots",
     [_MO_WITHDRAW, _MO_SPAWN, _MO_BOOT]),
    ("two boots, a component G4 and a withdrawal",
     [_MO_BOOT, _MO_G4, _MO_WITHDRAW]),
]


@pytest.mark.parametrize("layout", ["separate", "glued", "oneline"])
@pytest.mark.parametrize("name,fragments", _MO_PAIRS,
                         ids=[n for n, _ in _MO_PAIRS])
def test_oracle_b_multi_refusal_ordering_agrees(admit_ambient, name,
                                                fragments, layout):
    """ORACLE B over MULTI-REFUSAL admissions (item 419c, the ambient half).

    Every program here carries a withdrawal refusal AND at least one internal
    one, all true of the admission. The reference's `diagnostics[0]` and
    `admit_ambient`'s `pick_min` must name the same one, byte for byte, in all
    three line layouts.

    Fails on main in the `glued` and `oneline` layouts of the spawn-bound and
    two-boot rows: the tie fell to the internal refusal on the gate and to the
    withdrawal on the reference."""
    src = _mo_src(fragments, layout)
    ref = _ref_ambient(src, _W_M)
    assert ref, f"the corpus must refuse: {name}/{layout}"
    got = _gate_ambient(admit_ambient, src, _W_M)
    assert got == ref, (name, layout, got, ref)


# ---- a CLOSED ordering divergence: the handoff verdict vs a body refusal ----
#
# `_admit_handoff_replacement` runs over `live_components`, which
# `src/revl/lower.py` builds by DROPPING every component whose body lowering
# raised (it appends a `poisoned` header stub instead). So on the reference a
# component whose body refuses contributes NO handoff verdict at all — the body
# refusal is the whole answer, whatever line either sits on.
#
# `selfhost/lower.rvl`'s `handoff_refusals` used to walk every component in the
# text, poisoned or not, with its verdict anchored at the COMPONENT declaration
# line. `pick_min` orders by `(line, seq)`, so it beat any INLINE body refusal,
# which `body_line` anchors at the offending STATEMENT — a strictly later line.
#
# This predates the A6 member rule and was not caused by it: the reproducer below
# uses the G1 undeclared-access refusal, which has been inline-anchored since
# long before docs/design/457. A whole-component AGGREGATE verdict (the G4
# emission-reach one) is anchored at the component line, ties, and is saved by
# `seq` — which is why no corpus program caught this.
#
# Both refusals are TRUE of the program, so this was a 419c naming divergence and
# never a false admission. The handoff slice (issue #1127) threaded the poisoned
# set through `collect_nonlink`, so the pin below is now an AGREEMENT, kept as
# the regression witness this comment asked the closing slice to leave behind.

_HO_RUNNING = """service D { fn q(s: Str) -> Int }
service Extra { fn e(s: Str) -> Str }
component OldStore provides db: D {
  handoff db: Str
  provide db { fn q(s) { let x = s   return 0 } }
}
"""

#: (label, source) — each carries a handoff drift AND one body refusal.
_HO_PAIRS = [
    # the PRE-A6 member: an undeclared access, inline-anchored for many slices.
    ("a G1 undeclared access", """service D { fn q(s: Str) -> Int }
component NewStore provides db: D {
  handoff db: Int
  provide db { fn q(s) { emit nope.execute(s)   return 0 } }
}
"""),
    # the A6 member of the same family (docs/design/457 T4b), which is how this
    # divergence was found.
    ("an A6 member refusal", """service D { fn q(s: Str) -> Int }
service Extra { fn e(s: Str) -> Str }
component NewStore provides db: D requires ex: Extra {
  handoff db: Int
  provide db { fn q(s) { let y = ex.nope(s)   return 0 } }
}
"""),
]


@pytest.mark.parametrize("label,src", _HO_PAIRS, ids=[n for n, _ in _HO_PAIRS])
def test_a_handoff_drift_outranks_an_inline_body_refusal_on_the_gate(
        admit_ambient, label, src):
    """The former divergence, measured in both directions so it cannot return.

    The reference names the BODY refusal, because the component never reaches
    the handoff pass. The gate named the handoff drift until the poisoned set
    was threaded through `collect_nonlink`; it now names the body refusal too."""
    ref = _ref_ambient(src, _HO_RUNNING, replacing=("OldStore",))
    got = _gate_ambient(admit_ambient, src, _HO_RUNNING, replacing=("OldStore",))
    assert ref.startswith(("G1|", "A6|")), (
        f"the reference must name the body refusal for {label}: {ref!r}")
    assert got == ref, (label, got, ref)
    # NON-VACUITY: with the handoff made compatible, the two agree on the body
    # refusal, so the divergence is the handoff verdict's ranking and nothing
    # else about these programs.
    compatible = src.replace("handoff db: Int", "handoff db: Str")
    assert _gate_ambient(admit_ambient, compatible, _HO_RUNNING,
                         replacing=("OldStore",)) == _ref_ambient(
        compatible, _HO_RUNNING, replacing=("OldStore",))


def test_oracle_b_a_withdrawal_tying_with_a_spawn_bound_names_the_withdrawal(
        admit_ambient):
    """The first closed family, with its bytes written out. The withdrawal and
    the spawn-emission bound land on ONE source line, so `seq` decides, and the
    reference collects `_admit_provision_withdrawal` ahead of
    `_check_spawn_emission_bounds`.

    Main answers `G4|...spawns `Worker`, which emits through `kv2`` here — a
    true refusal under the wrong name for what the gate was asked: the
    admission's effect on the RUNNING composition."""
    src = _mo_src([_MO_WITHDRAW, _MO_SPAWN], "glued")
    got = _gate_ambient(admit_ambient, src, _W_M)
    assert got == _W_LOST_DB, got
    assert got == _ref_ambient(src, _W_M)
    # ... and the spawn bound is genuinely there to lose the tie: on its own it
    # is what both sides report.
    alone = _mo_src([_MO_SPAWN], "glued")
    assert _gate_ambient(admit_ambient, alone, _W_M) == _MO_SPAWN_BOUND
    assert _ref_ambient(alone, _W_M) == _MO_SPAWN_BOUND


def test_oracle_b_a_withdrawal_tying_with_the_boot_count_names_the_withdrawal(
        admit_ambient):
    """The second closed family. The BOOT count is decided at the head of
    `_link`, which the reference runs after the withdrawal; the gate collected
    it in `collect_nonlink`, ahead of one. Main answers `BOOT|...found B1, B2`
    on the tie."""
    src = _mo_src([_MO_WITHDRAW, _MO_BOOT], "glued")
    got = _gate_ambient(admit_ambient, src, _W_M)
    assert got == _W_LOST_DB, got
    assert got == _ref_ambient(src, _W_M)
    alone = _mo_src([_MO_BOOT], "glued")
    assert _gate_ambient(admit_ambient, alone, _W_M) == _MO_TWO_BOOTS
    assert _ref_ambient(alone, _W_M) == _MO_TWO_BOOTS


def test_the_withdrawal_does_not_simply_win_every_ambient_admission(
        admit_ambient):
    """NON-VACUITY, and the control that separates "ordered correctly" from
    "moved to the front". Passes on main AND on the branch.

    LINE still decides: with the fragments on their own lines the earlier one
    wins whichever it is. A spawn bound declared ABOVE the withdrawal is
    reported; the same pair with the withdrawal above reports the withdrawal.
    Only the tie changed."""
    spawn_first = _mo_src([_MO_SPAWN, _MO_WITHDRAW], "separate")
    assert _gate_ambient(admit_ambient, spawn_first, _W_M) == _MO_SPAWN_BOUND
    assert _ref_ambient(spawn_first, _W_M) == _MO_SPAWN_BOUND

    withdraw_first = _mo_src([_MO_WITHDRAW, _MO_SPAWN], "separate")
    assert _gate_ambient(admit_ambient, withdraw_first, _W_M) == _W_LOST_DB
    assert _ref_ambient(withdraw_first, _W_M) == _W_LOST_DB


def test_an_earlier_component_refusal_still_outranks_a_tying_withdrawal(
        admit_ambient):
    """NON-VACUITY, the other direction. The COMPONENT LOOP runs ahead of the
    withdrawal on both sides, so a component's own G4 wins a tie with it — the
    withdrawal did not move to the head of the sink, it moved to its own place
    in it. Passes on main AND on the branch."""
    src = _mo_src([_MO_WITHDRAW, _MO_G4], "glued")
    expected = "G4|call to emission `bus.publish` must be marked `emit` (G4)"
    assert _gate_ambient(admit_ambient, src, _W_M) == expected
    assert _ref_ambient(src, _W_M) == expected


def test_the_single_source_sink_is_unchanged_by_the_ambient_splice(admit):
    """The splice is inert for `admit_src`: it passes an EMPTY ambient list, so
    every single-source program — the whole `_MULTI_REFUSAL_PROGRAMS` corpus
    included — reports exactly what it reported before. Passes on main too."""
    for _, src in _MULTI_REFUSAL_PROGRAMS:
        for text in (src, _oneline(src)):
            ref_tag, ref_msg = _ref(text)
            assert admit(text) == ref_tag + "|" + ref_msg


# ---------------------------------------- item 186, the REPLACEMENT wave, part 2
#
# `handoff` STATE compatibility (item 53), the last surface the wave held back.
# A stateful provider declares the shape of the live state it EXPORTS when it is
# replaced (`handoff <key>: <Type>`); its replacement declares the shape it
# ACCEPTS. The value flows predecessor -> successor, so the accepted shape must
# admit everything the exported one produces — the same covariant §5 relation an
# interface return position uses, pointed at state. A swap whose successor
# cannot hold the predecessor's state is REFUSED rather than admitted into a
# runtime that silently drops it.
#
# The wire grows one kind, `C=k:T`, rendered by `manifest_wire` off the whole IR
# document's `components` (whose `handoff` survives lowering) — the same place
# `compiler._running_handoffs` reads, so the gate sees exactly the ambient table
# the reference's own check sees.
#
# Why it needed no expression type layer, which is what deferred it: both shapes
# reach the two gates as declared SPELLINGS, and `_handoff_compatible` calls
# `compatible(accepted, exported)` with NO declared-type table. So the port is
# the type-STRING algebra alone, and the structural-record branch that would
# need a table is unreachable — `handoff st: {a: Int}` is a parse error on the
# reference (`Parser.type_` refuses `{` at an annotation), never a comparison.
#
# FAILURE DIRECTION: fail-CLOSED. Every refusal here is an admission that does
# not happen; the running composition keeps running with its state where it is.
# The controls below pin that it does not refuse everything: an identical shape,
# a WIDENED accepted shape, a cold key and a successor that declares no hand-off
# at all all still admit.

_H_SVC = "service D { fn q(s: Str) -> Int }\n"


def _h_comp(name: str, accepts: str | None, key: str = "db",
            extra: str = "") -> str:
    """A component providing `key`, optionally declaring a `handoff` on it."""
    line = f"  handoff {key}: {accepts}\n" if accepts else ""
    return (_H_SVC + extra + f"component {name} provides {key}: D {{\n"
            + line
            + f"  provide {key} {{ fn q(s) {{ let x = s   return 0 }} }}\n}}\n")


#: The running composition: one stateful provider exporting `Str` at `db`.
_H_M = _h_comp("Store", "Str")


def _h_drift(accepts: str, exports: str, new: str = "Store",
             old: str = "Store", key: str = "db") -> str:
    return ("G2|state hand-off on `" + key + "` differs from the running "
            "manifest: `" + new + "` accepts `" + accepts + "`, but `" + old
            + "` exports `" + exports + "` — the successor cannot hold the "
            "predecessor's state, and dropping it on the swap would be residue")


#: (name, running M, incoming X, replacing R, expected verdict). Every row is
#: checked on BOTH legs of oracle B, so the expectation is a third witness and
#: not the definition.
_HANDOFF_CORPUS = (
    ("a narrower accepted shape is refused",
     _H_M, _h_comp("Store", "Int"), ("Store",), _h_drift("Int", "Str")),
    ("an identical shape admits",
     _H_M, _h_comp("Store", "Str"), ("Store",), ""),
    ("a WIDENED accepted shape admits (T injects into Opt[T])",
     _H_M, _h_comp("Store", "Opt[Str]"), ("Store",), ""),
    ("the reverse narrowing is refused",
     _h_comp("Store", "Opt[Str]"), _h_comp("Store", "Str"), ("Store",),
     _h_drift("Str", "Opt[Str]")),
    ("numeric widening: Float accepts an exported Int",
     _h_comp("Store", "Int"), _h_comp("Store", "Float"), ("Store",), ""),
    ("and the reverse does not",
     _h_comp("Store", "Float"), _h_comp("Store", "Int"), ("Store",),
     _h_drift("Int", "Float")),
    ("containers meet elementwise",
     _h_comp("Store", "List[Int]"), _h_comp("Store", "List[Float]"),
     ("Store",), ""),
    ("and elementwise the other way is refused",
     _h_comp("Store", "List[Float]"), _h_comp("Store", "List[Int]"),
     ("Store",), _h_drift("List[Int]", "List[Float]")),
    ("a COLD key — nothing running exported it — is no conflict",
     _h_comp("Store", None), _h_comp("Store", "Int"), ("Store",), ""),
    ("a successor that declares no hand-off opts out, lossily but legally",
     _H_M, _h_comp("Store", None), ("Store",), ""),
    ("the table is keyed by KEY, so another component inherits the state too",
     _H_M, _h_comp("Fresh", "Int"), ("Store",), _h_drift("Int", "Str", "Fresh")),
    # issue #2514: the alias sweep walks every node by field, `handoff` included,
    # so an alias is erased on BOTH sides before either shape is compared: the
    # running one on the wire (`C=k:T` is rendered from the lowered IR) and the
    # incoming one off the component's own annotation
    ("an ALIAS on the running side is erased, so the spellings agree",
     _h_comp("Store", "S", extra="type S = Str\n"), _h_comp("Store", "Str"),
     ("Store",), ""),
    ("an ALIAS on the incoming side is erased too",
     _H_M, _h_comp("Store", "S", extra="type S = Str\n"), ("Store",), ""),
    ("and a drift through an alias is reported in the erased spelling",
     _H_M, _h_comp("Store", "S", extra="type S = Int\n"), ("Store",),
     _h_drift("Int", "Str")),
    ("the implicit same-name replacement reaches it with no `replacing=`",
     _H_M, _h_comp("Store", "Int"), (), _h_drift("Int", "Str")),
)


@pytest.mark.parametrize("name,running,incoming,replacing,expected",
                         _HANDOFF_CORPUS,
                         ids=[c[0] for c in _HANDOFF_CORPUS])
def test_oracle_b_handoff_state_compatibility(admit_ambient, name, running,
                                              incoming, replacing, expected):
    """ORACLE B over the hand-off row: both legs derived from one artifact, and
    the verdict string compared byte for byte."""
    got = _gate_ambient(admit_ambient, incoming, running, replacing=replacing)
    assert got == expected, name
    assert got == _ref_ambient(incoming, running, replacing=replacing), name


#: A hand-off whose state type is a NOMINAL record: the spelling is the same on
#: both sides and only the declaration behind the name differs. The reference
#: resolves each spelling against its own version's declarations
#: (`admission._handoff_compatible`); the wire carries the running spelling
#: alone, so the gate has no running declaration to resolve it against.
_H_NOMINAL_OLD = _h_comp("Store", "St", extra="type St = { a: Int }\n")
_H_NOMINAL_NEW = _h_comp("Store", "St", extra="type St = { a: Int, b: Int }\n")


def test_handoff_nominal_record_unchanged_agrees(admit_ambient):
    """The control for the divergence below: the same record on both sides
    admits on the gate and on the reference."""
    assert _gate_ambient(admit_ambient, _H_NOMINAL_OLD, _H_NOMINAL_OLD,
                         replacing=("Store",)) == ""
    assert _ref_ambient(_H_NOMINAL_OLD, _H_NOMINAL_OLD,
                        replacing=("Store",)) == ""


@pytest.mark.xfail(
    strict=True,
    reason="KNOWN DIVERGENCE: the self-host gate compares hand-off SPELLINGS "
           "only. `C=k:T` carries the running spelling and no declaration, so "
           "a nominal record whose declaration changed under the same name "
           "admits here while the reference refuses it. Closing it needs the "
           "running declarations on the wire (a new row kind) and the "
           "incoming declarations read off the text.")
def test_handoff_nominal_record_changed_is_refused_like_the_reference(
        admit_ambient):
    ref = _ref_ambient(_H_NOMINAL_NEW, _H_NOMINAL_OLD, replacing=("Store",))
    assert ref.startswith("G2|state hand-off on `db` differs"), ref
    assert _gate_ambient(admit_ambient, _H_NOMINAL_NEW, _H_NOMINAL_OLD,
                         replacing=("Store",)) == ref


def test_manifest_wire_renders_the_handoff_row():
    """`C=k:T` rides with its component, after that component's requirement and
    route rows and ahead of the service block: it is a per-component COMPOSITION
    row. The provision and requirement positions are untouched, so the `mnames`
    DFS seed order cannot have moved, and a composition declaring no `handoff`
    renders byte-identically to before."""
    from revl import manifest_wire

    rows = manifest_wire(compile_source(_H_M, "running.rvl")).split(";")
    assert rows[0] == "Store/db/"
    assert rows[1] == "Store=db:Str"
    assert rows.index("!services") == 2
    # a composition with no hand-off renders no such row at all
    bare = manifest_wire(compile_source(_h_comp("Store", None), "running.rvl"))
    assert "=" not in bare, bare


def test_manifest_wire_renders_no_handoff_row_for_a_manifest_dict():
    """The manifest PROJECTION drops `handoff`, so a bare manifest dict cannot
    say what any provider exports — and the wire must not invent it. It renders
    no row, which is exactly the empty hand-off table `_running_handoffs` builds
    from the same input, so the two sides stay in step."""
    from revl import manifest_wire

    ir = compile_source(_H_M, "running.rvl")
    assert "=" not in manifest_wire(ir["manifest"])


def test_the_handoff_row_is_what_closed_it(admit_ambient):
    """NON-VACUITY, the load-bearing half. Strip the `C=k:T` row from the wire
    and the same admission goes back to the answer the gate gave before part 2:
    ADMITTED, with the running state dropped on the swap and nothing said
    anywhere. This is what pins that the row — not something already on the wire
    — is what closed the divergence."""
    from revl import manifest_wire

    ir = compile_source(_H_M, "running.rvl")
    wire = manifest_wire(ir, replacing=("Store",))
    incoming = _h_comp("Store", "Int")
    assert admit_ambient(incoming, wire) == _h_drift("Int", "Str")
    stripped = ";".join(r for r in wire.split(";") if "=" not in r)
    assert stripped != wire
    assert admit_ambient(incoming, stripped) == ""
    # ... while the reference refuses it either way: the divergence was real.
    assert _ref_ambient(incoming, _H_M, replacing=("Store",)) == \
        _h_drift("Int", "Str")


# -- where the hand-off sits in the sink (part 2 against part 3's ordering) ----
#
# `_admit_handoff_replacement` is collected immediately BEFORE
# `_admit_provision_withdrawal`, and both sit after the component loop and ahead
# of the spawn bounds, the attenuation walk and `_link`'s BOOT count. So the
# hand-off drift takes exactly one position in the `(line, seq)` sink, and the
# corpus below measures it from every side: against the withdrawal it is spliced
# beside, against the two families part 3 had to move, and against a component
# refusal that still outranks it on a tie.

#: the running composition of the ordering corpus: the part-1 withdrawal shape
#: (a provider and a retained consumer) plus a STATEFUL provider exporting `Str`.
_H_MO_CACHE = ('component Cache provides c: C {\n'
               '  handoff c: Str\n'
               '  provide c { fn g(k) { return k } }\n'
               '}\n')
_H_MO_M = _W_SVCS + _W_DB + _W_STORE + _H_MO_CACHE

#: `Cache` redeclared accepting a shape the running export does not fit.
_MO_HANDOFF = ('component Cache provides c: C '
               '{ handoff c: Int   provide c { fn g(k) { return k } } }')

_MO_HANDOFF_DRIFT = (
    "G2|state hand-off on `c` differs from the running manifest: `Cache` "
    "accepts `Int`, but `Cache` exports `Str` — the successor cannot hold the "
    "predecessor's state, and dropping it on the swap would be residue")

_H_MO_PAIRS = [
    ("hand-off then withdrawal", [_MO_HANDOFF, _MO_WITHDRAW]),
    ("withdrawal then hand-off", [_MO_WITHDRAW, _MO_HANDOFF]),
    ("hand-off then spawn bound", [_MO_HANDOFF, _MO_SPAWN]),
    ("spawn bound then hand-off", [_MO_SPAWN, _MO_HANDOFF]),
    ("hand-off then two boots", [_MO_HANDOFF, _MO_BOOT]),
    ("two boots then hand-off", [_MO_BOOT, _MO_HANDOFF]),
    ("hand-off then a component G4", [_MO_HANDOFF, _MO_G4]),
    ("a component G4 then hand-off", [_MO_G4, _MO_HANDOFF]),
    ("hand-off, withdrawal and two boots",
     [_MO_HANDOFF, _MO_WITHDRAW, _MO_BOOT]),
    ("a component G4, a spawn bound and a hand-off",
     [_MO_G4, _MO_SPAWN, _MO_HANDOFF]),
]


@pytest.mark.parametrize("layout", ["separate", "glued", "oneline"])
@pytest.mark.parametrize("name,fragments", _H_MO_PAIRS,
                         ids=[n for n, _ in _H_MO_PAIRS])
def test_oracle_b_handoff_refusal_ordering_agrees(admit_ambient, name,
                                                  fragments, layout):
    """ORACLE B over multi-refusal admissions that include a hand-off drift, in
    all three line layouts. Every one of these programs is refused by BOTH sides;
    what is compared is which of its true refusals gets named."""
    src = _mo_src(fragments, layout)
    got = _gate_ambient(admit_ambient, src, _H_MO_M)
    reference = _ref_ambient(src, _H_MO_M)
    assert reference != "", (name, layout)
    assert got == reference, (name, layout)


def test_the_handoff_is_collected_just_ahead_of_the_withdrawal(admit_ambient):
    """NON-VACUITY for the splice position, and the tie that fixes it. On ONE
    line the hand-off wins, because the reference collects it immediately ahead
    of the withdrawal; on separate lines the LINE still decides, whichever way
    round they are written. Both refusals are genuinely present in all three."""
    pair = [_MO_HANDOFF, _MO_WITHDRAW]
    glued = _mo_src(pair, "glued")
    assert _gate_ambient(admit_ambient, glued, _H_MO_M) == _MO_HANDOFF_DRIFT
    assert _ref_ambient(glued, _H_MO_M) == _MO_HANDOFF_DRIFT

    # line order decides when there is no tie, in both directions
    handoff_first = _mo_src([_MO_HANDOFF, _MO_WITHDRAW], "separate")
    assert _gate_ambient(admit_ambient, handoff_first,
                         _H_MO_M) == _MO_HANDOFF_DRIFT
    assert _ref_ambient(handoff_first, _H_MO_M) == _MO_HANDOFF_DRIFT

    withdraw_first = _mo_src([_MO_WITHDRAW, _MO_HANDOFF], "separate")
    assert _gate_ambient(admit_ambient, withdraw_first, _H_MO_M) == _W_LOST_DB
    assert _ref_ambient(withdraw_first, _H_MO_M) == _W_LOST_DB

    # ... and each fragment on its own is what both sides report, so neither
    # expectation above is the vacuous "only one refusal was ever there".
    alone = _mo_src([_MO_HANDOFF], "glued")
    assert _gate_ambient(admit_ambient, alone, _H_MO_M) == _MO_HANDOFF_DRIFT
    assert _ref_ambient(alone, _H_MO_M) == _MO_HANDOFF_DRIFT


def test_a_component_refusal_still_outranks_a_tying_handoff(admit_ambient):
    """NON-VACUITY, the other direction. The COMPONENT LOOP runs ahead of the
    hand-off on both sides, so a component's own G4 wins a tie with one: the
    hand-off did not move to the head of the sink, it took its own place in
    it."""
    src = _mo_src([_MO_HANDOFF, _MO_G4], "glued")
    expected = "G4|call to emission `bus.publish` must be marked `emit` (G4)"
    assert _gate_ambient(admit_ambient, src, _H_MO_M) == expected
    assert _ref_ambient(src, _H_MO_M) == expected


# -- a poisoned component contributes no hand-off verdict (issue #1127) -------
#
# `_admit_handoff_replacement` runs over `live_components`, which
# `src/revl/lower.py` builds by DROPPING every component whose body lowering
# raised (it appends a `poisoned` header stub instead). So on the reference a
# component whose body refuses contributes NO hand-off verdict at all: the body
# refusal is the whole answer, whatever line either sits on.
#
# `handoff_refusals` used to walk every component in the text, poisoned or not,
# and anchored its verdict at the COMPONENT declaration line. `pick_min` orders
# by `(line, seq)`, so it beat any INLINE body refusal, which `body_line`
# anchors at the offending STATEMENT — a strictly later line. Both refusals are
# true of the program, so the divergence was a 419c NAMING one and never a false
# admission; the fix narrows which of the two true refusals gets named and can
# only ever remove a hand-off verdict the component loop has already refused
# over, so it cannot turn a refusal into an admission.
#
# A whole-component AGGREGATE verdict (the G4 emission-reach one) is anchored at
# the component line, tied, and was saved by `seq` — which is why no corpus
# program caught this. The G1 undeclared access below is inline-anchored and has
# been since long before the type layer, so the reproducer predates every recent
# member of the family.

_PC_RUNNING = """service D { fn q(s: Str) -> Int }
component OldStore provides db: D {
  handoff db: Str
  provide db { fn q(s) { let x = s   return 0 } }
}
"""

#: The incoming text: `NewStore` accepts `Int` where the running `OldStore`
#: exports `Str` (a hand-off drift, anchored at the component line) AND refuses
#: inline on an undeclared access (anchored at the `provide` statement, later).
_PC_BOTH = """service D { fn q(s: Str) -> Int }
component NewStore provides db: D {
  handoff db: Int
  provide db { fn q(s) { emit nope.execute(s)   return 0 } }
}
"""

_PC_BODY_REFUSAL = "G1|`nope` is not a declared requirement of NewStore"
_PC_DRIFT = ("G2|state hand-off on `db` differs from the running manifest: "
             "`NewStore` accepts `Int`, but `OldStore` exports `Str` — the "
             "successor cannot hold the predecessor's state, and dropping it "
             "on the swap would be residue")


def _pc_ambient(admit_ambient, src: str) -> tuple[str, str]:
    kw = {"replacing": ("OldStore",)}
    return (_gate_ambient(admit_ambient, src, _PC_RUNNING, **kw),
            _ref_ambient(src, _PC_RUNNING, **kw))


def test_a_poisoned_component_contributes_no_handoff_verdict(admit_ambient):
    """Two TRUE refusals in one program, and the gate must name the one
    `check_and_lower` names: the body refusal, because the reference never
    reaches the hand-off pass for a component it poisoned.

    Before the poisoned set was threaded into `collect_nonlink` the gate
    answered the `G2` hand-off drift here, which is the issue-#1127
    divergence."""
    got, ref = _pc_ambient(admit_ambient, _PC_BOTH)
    assert ref == _PC_BODY_REFUSAL, ref
    assert got == ref, (got, ref)


def test_the_handoff_verdict_is_genuinely_there_to_be_skipped(admit_ambient):
    """NON-VACUITY, both halves.

    Make the hand-off COMPATIBLE and the answer does not move: the body refusal
    was always what both sides name. Repair the BODY instead and the hand-off
    drift is what both sides name, so the verdict the test above suppresses is
    a real one the gate still reports when nothing poisons its component."""
    compatible = _PC_BOTH.replace("handoff db: Int", "handoff db: Str")
    got, ref = _pc_ambient(admit_ambient, compatible)
    assert ref == _PC_BODY_REFUSAL, ref
    assert got == ref, (got, ref)

    sound_body = _PC_BOTH.replace("emit nope.execute(s)   ", "")
    got, ref = _pc_ambient(admit_ambient, sound_body)
    assert ref == _PC_DRIFT, ref
    assert got == ref, (got, ref)


def test_a_sibling_component_still_carries_its_own_handoff_verdict(
        admit_ambient):
    """The skip is PER COMPONENT, not per admission — exactly `live_components`,
    which drops the poisoned entry and keeps the rest.

    `NewStore` drifts on its own key and lowers cleanly, so its hand-off verdict
    survives; `Bad` refuses in its body, later in the file, and is poisoned. The
    drift is what both sides name. A skip that fired for the whole admission
    because SOME component was poisoned would name `Bad`'s `G1` here."""
    src = """service D { fn q(s: Str) -> Int }
service C { fn g(k: Str) -> Str }
component NewStore provides db: D {
  handoff db: Int
  provide db { fn q(s) { let x = s   return 0 } }
}
component Bad provides other: C {
  provide other { fn g(k) { emit nope.execute(k)   return k } }
}
"""
    bad_refusal = "G1|`nope` is not a declared requirement of Bad"
    got, ref = _pc_ambient(admit_ambient, src)
    assert ref == _PC_DRIFT, ref
    assert got == ref, (got, ref)

    # ... and `Bad` is genuinely refused, so the program really does carry two
    # true refusals and the drift won on `(line, seq)` rather than alone.
    assert _ref_ambient(src, _PC_RUNNING,
                        replacing=("OldStore",)) != bad_refusal
    compatible = src.replace("handoff db: Int", "handoff db: Str")
    got, ref = _pc_ambient(admit_ambient, compatible)
    assert ref == bad_refusal, ref
    assert got == ref, (got, ref)


# ======================= calls and signatures (docs/design/457 T2b) ==========
#
# `_tsb_program` draws a module `fn` whose body CALLS things: module `fn`s at
# every arity and both genericities, an `extern` that declares no return, the
# stdlib method table over every receiver family the walk can prove, the host
# stub surface through its constructor roots and through a bound host value, and
# `Map.empty()`. It is a DIFFERENTIAL draw, not an expectation table, compared
# on TAG and MESSAGE.
#
# One divergence CLASS survives, pinned below rather than described in a
# comment: the reference desugars a receiver-first list transform to its free
# function and then refuses that undeclared NAME, which is the G1 name-read
# family no slice has built. The gate refuses later, or not at all — an
# under-refusal. The bound the draw actually holds is absolute.

_TSB_HEAD = """type TsbRow = { h: Str }

fn mono(a: Int, b: Str) -> Int {
  return a
}

fn nores(a: Int) {
  let z = a
}

fn ident(x: T) -> T {
  return x
}

fn pick[T](xs: List[T]) -> T {
  return xs[0]
}

extern pure fn opaque(s: Str) = @py { return None }

"""

_TSB_ARGS = ["1", '"s"', "true", "3.5", "[]", "[1]", '["a"]', "None", "a", "b",
             "c", '{ h: "x" }', "Map.empty()", "0"]
# never a bare `[` at a receiver head: a statement STARTING with one is a parser
# refusal in the reference and a "bail" in this reader, which is the parser's
# surface and not this slice's.
_TSB_RECV = ["a", "b", "c", '"str"', "Map.empty()", "m", "p", "1", "3.5"]
_TSB_METH = ["length", "push", "slice", "charAt", "concat", "indexOf", "split",
             "join", "repeat", "startsWith", "to_int", "to_int32", "to_str",
             "keys", "set", "lookup", "has", "size", "remove", "mod",
             "div_trunc", "checked_mod", "putt", "fetch", "map", "field", "str"]
_TSB_HOSTV = ["new", "drop", "insert", "insert_if_absent", "remove", "get",
              "open", "close", "query", "run", "nope"]
_TSB_TYPES = ["Int", "Int32", "Float", "Str", "Bool", "Opt[Int]", "List[Int]",
              "List[Str]", "Any", "TsbRow", "Map[Str, Int]", "Map[Str, Str]"]


def _tsb_args(rng, n):
    return ", ".join(rng.choice(_TSB_ARGS) for _ in range(n))


def _tsb_call(rng, depth=1):
    k = rng.randrange(8)
    n = rng.randrange(0, 3)
    if k == 0:
        return f"mono({_tsb_args(rng, rng.randrange(0, 4))})"
    if k == 1:
        return f"ident({_tsb_args(rng, 1)})"
    if k == 2:
        return f"pick({_tsb_args(rng, 1)})"
    if k == 3:
        return f"nores({_tsb_args(rng, n)})"
    if k == 4:
        return (f"{rng.choice(_TSB_RECV)}.{rng.choice(_TSB_METH)}"
                f"({_tsb_args(rng, n)})")
    if k == 5:
        root = rng.choice(["Map", "Pool", "Job"])
        return f"{root}.{rng.choice(_TSB_HOSTV)}({_tsb_args(rng, n)})"
    if k == 6:
        return f"m.{rng.choice(_TSB_HOSTV)}({_tsb_args(rng, n)})"
    inner = (_tsb_call(rng, 0) if depth and rng.randrange(3) == 0
             else _tsb_args(rng, 1))
    return f"mono({inner}, {_tsb_args(rng, 1)})"


def _tsb_stmt(rng):
    e = _tsb_call(rng)
    k = rng.randrange(6)
    tag = rng.randrange(99)
    if k == 0:
        return f"let z{tag} = {e}"
    if k == 1:
        return f"let z{tag}: {rng.choice(_TSB_TYPES)} = {e}"
    if k == 2:
        return f"var w{tag} = {e}"
    if k == 3:
        return e
    if k == 4:
        return f"if ({e}) {{ let q{tag} = 1 }}"
    return f"assert {e}"


def _tsb_program(rng) -> str:
    body = "\n  ".join(_tsb_stmt(rng) for _ in range(rng.randrange(1, 4)))
    return (f"{_TSB_HEAD}fn f(a: Int, b: Str, c: List[Int]) -> "
            f"{rng.choice(_TSB_TYPES)} {{\n"
            f'  let m = Map.new()\n  let p = opaque("x")\n'
            f"  {body}\n  return {rng.choice(_TSB_ARGS)}\n}}\n")


# The family this draw once excluded — a receiver-first list transform desugars
# to a free function and the reference refuses that undeclared NAME — is now
# BUILT (the G1 read position, docs/design/457). The list stays here so the
# next slice that needs one has the shape to hand.
#
# Issue #2937: the reference refuses a value whose type nests a widening
# (`let z: Opt[Int] = <Int32 value>`) while checking the position, before the
# value is lowered, so it reports that where the native lowering, which does not
# mirror the refusal yet, reports the first problem inside the value (a builtin
# arity). The gate still must never refuse what the reference admits.
_TSB_LATER_SLICES: tuple[str, ...] = ("only a bare value widens",)

_TSB_TAGS = ("T1", "T2", "TYPE", "HOST-METHOD", "HOST-ARITY", "G1")


@pytest.mark.parametrize("seed", [5, 17, 31])
def test_call_and_signature_fuzz_never_refuses_what_the_reference_admits(
        admit, seed):
    """THE BOUND, over 400 drawn call-carrying fn bodies per seed.

      * the gate NEVER refuses a program the reference admits — absolute, with
        no allowance;
      * where the reference's own refusal is in this slice's vocabulary and
        outside the family a later slice owns, the gate's verdict is the
        reference's TAG AND SENTENCE, byte for byte.
    """
    rng = random.Random(seed)
    drawn = 0
    compared = 0
    for _ in range(400):
        src = _tsb_program(rng)
        try:
            ref_tag, ref_msg = _ref(src)
        except RecursionError:  # pragma: no cover - a deep draw, not a verdict
            continue
        got = admit(src)
        drawn += 1
        assert not (ref_tag == "" and got != ""), \
            f"the reference ADMITS this and the gate refused {got!r}:\n{src}"
        if got == "" or ref_tag not in _TSB_TAGS:
            continue
        if any(m in ref_msg for m in _TSB_LATER_SLICES):
            continue
        compared += 1
        assert got == f"{ref_tag}|{ref_msg}", \
            f"verdict differs from the reference:\n{src}"
    assert drawn >= 350, drawn
    assert compared >= 150, compared


def test_the_stdlib_surface_the_gate_lists_is_the_references_own(ns):
    """`no builtin method` names the WHOLE stdlib surface, sorted, and the two
    tables are edited in different files. Held byte-exact so a method added to
    `_BUILTIN_METHODS` reds here rather than inside a message diff."""
    from revl.lower import _BUILTIN_METHODS
    assert ns["tk_stdlib_surface"]() == ", ".join(sorted(_BUILTIN_METHODS))


def test_the_host_stub_surface_the_gate_lists_is_the_references_own(ns):
    """The same, per host family: the verb list the `has no method` refusal
    quotes, and the declared argument types the arity and argument rules use."""
    from revl.typecheck import _HOST_FAMILIES
    for family, verbs in _HOST_FAMILIES.items():
        assert ns["tk_host_verbs"](family) == sorted(verbs), family
        for verb, params in verbs.items():
            assert ns["tk_host_params"](family, verb) == list(params), \
                f"{family}.{verb}"


def test_a_fn_that_declares_no_return_types_its_call_unknown(admit):
    """A FALSE REJECTION this slice closed, kept as its own case.

    `case_binds` spells a module `fn`'s own name as a function type, and gives a
    returnless `fn` the return `Unit` — which is the IR's spelling. The
    reference's signature table records `None` there (no return type, not the
    unit type), so `assert nores(1)` reads as an UNKNOWN condition and the
    program is admitted. Reading `Unit` back off the function type refused it,
    which is the one direction this gate may not err in. The signature table's
    own `sigr` row is "" and the call types unknown."""
    src = """fn nores(a: Int) {
  let z = a
}

fn f() -> Int {
  assert nores(1)
  return 1
}
"""
    assert _ref(src) == ("", "")
    assert admit(src) == ""


def test_the_call_and_signature_layer_reaches_a_module_fn_body(admit):
    """NON-VACUITY, spelled out: each position the slice opens draws the
    reference's own sentence, and the probe asserts the reference still spells
    it that way."""
    from revl.lower import _BUILTIN_METHODS
    cases = [
        # the arity window
        ("fn g(a: Int) -> Int { return a }\n"
         "fn f() -> Int { return g(1, 2) }\n",
         "T1|`g` takes 1 argument(s), 2 given"),
        # a monomorphic argument
        ("fn g(a: Int) -> Int { return a }\n"
         'fn f() -> Int { return g("s") }\n',
         "T1|argument 1 of `g(...)` expects `Int`, got `Str`"),
        # a generic call site: unify, then the UNIFIED return
        ("fn id(x: T) -> T { return x }\n"
         'fn f() -> Int { return id("s") }\n',
         "T1|this function's return expects `Int`, got `Str`"),
        # an explicit [T] list turns the implicit heuristic off, so `U` is an
        # ordinary undeclared nominal
        ("fn g[T](xs: List[U]) -> T { return xs[0] }\n"
         "fn f() -> Int { return g([1]) }\n",
         "T1|argument 1 of `g(...)` expects `List[U]`, got `List[Int]`"),
        # the builtin argument specs, through `@elem`
        ("fn f(m: Map[Str, Int], k: Str) -> Map[Str, Int] "
         '{ return m.set(k, "one") }\n',
         "T1|builtin `set` argument expects `Int`, got `Str`"),
        # a builtin's receiver family
        ("fn f(s: Str) -> Int { return s.div_trunc(2) }\n",
         "TYPE|builtin `div_trunc` needs a Int receiver, got `Str`"),
        # the multi-family row miss
        ("fn f(b: Bool) -> Str { return b.to_str() }\n",
         "T1|builtin `to_str` has no form for a `Bool` receiver "
         "(its receiver families: Float, Int)"),
        # the host stub surface, reached through a constructor-bound value
        ('fn f() { let m = Map.new()  m.putt("k", "v") }\n',
         "HOST-METHOD|`Map` has no method `putt` (its surface: drop, get, "
         "insert, insert_if_absent, new, remove)"),
        # the host constructor's own argument count
        ('fn f() { let p = Pool.open("dsn") }\n',
         "HOST-ARITY|host builtin `Pool.open` takes 2 arguments, got 1"),
        # the LOWERING refusals: the surface, the arity, the divisor
        ("fn f(m: Map[Str, Int], k: Str) -> Int { return m.fetch(k) ?? 0 }\n",
         "T1|no builtin method `fetch` on values — the stdlib surface is "
         + ", ".join(sorted(_BUILTIN_METHODS)) + " (docs/stdlib-2.0.md)"),
        ("fn f(s: Str) -> Str { return s.charAt() }\n",
         "TYPE|builtin `charAt` takes 1 argument(s), 0 given"),
        ("fn f(n: Int) -> Int { return n.div_euclid(0) }\n",
         "TYPE|`div_euclid` by a literal zero is undefined"),
        # `Map.empty()` takes none
        ('fn f() -> Map[Str, Int] { return Map.empty("k") }\n',
         "TYPE|`Map.empty()` takes no arguments, 1 given"),
    ]
    for src, expected in cases:
        ref_tag, ref_msg = _ref(src)
        assert f"{ref_tag}|{ref_msg}" == expected, f"the probe drifted:\n{src}"
        assert admit(src) == expected, src


def test_index_of_takes_an_optional_start_index(admit):
    """Issue #3512: `indexOf(v, from)` is the one builtin row with an optional
    trailing argument. The twin admits it on a Str and on a List receiver,
    refuses a non-Int start index, a Bytes receiver and a third argument, each
    with the reference's text."""
    for ok in ('fn f(s: Str, i: Int) -> Int { return s.indexOf(".", i + 1) }\n',
               "fn f(xs: List[Int], i: Int) -> Int { return xs.indexOf(1, i) }\n",
               'fn f(s: Str) -> Int { return s.indexOf(".") }\n'):
        assert _ref(ok) == ("", ""), ok
        assert admit(ok) == "", ok
    cases = [
        ('fn f(s: Str) -> Int { return s.indexOf("a", "b") }\n',
         "T1|builtin `indexOf` argument expects `Int`, got `Str`"),
        ("fn f(b: Bytes) -> Int { return b.indexOf(1, 0) }\n",
         "T1|builtin `indexOf` takes a start index only on a Str or List "
         "receiver, got `Bytes`"),
        ('fn f(s: Str) -> Int { return s.indexOf("a", 1, 2) }\n',
         "TYPE|builtin `indexOf` takes 1 or 2 argument(s), 3 given"),
        ("fn f(s: Str) -> Int { return s.indexOf() }\n",
         "TYPE|builtin `indexOf` takes 1 or 2 argument(s), 0 given"),
    ]
    for src, expected in cases:
        ref_tag, ref_msg = _ref(src)
        assert f"{ref_tag}|{ref_msg}" == expected, f"the probe drifted:\n{src}"
        assert admit(src) == expected, src


def test_a_defaulted_parameter_list_is_marked_sigd_so_its_arity_is_not_counted(admit):
    """A signature carrying a DEFAULT (item 187) builds a `sigd` row and its
    arity window is never counted: a call omitting the default must not be
    refused short. `tk_named` answers the named refusal before the count.

    The gate still refuses this program (the reference admits it). Since issue
    #2397 the declaration parses, and the refusal is the named one for a call
    that omits a defaulted argument, whose call-site expansion the self-host
    does not mirror; what is asserted is that the arity count adds nothing to
    it."""
    src = ('fn g(a: Int, b: Str = "s") -> Int { return a }\n'
           "fn f() -> Int { return g(1) }\n")
    assert _ref(src) == ("", "")
    got = admit(src)
    assert got.startswith("UNSUPPORTED|"), got
    assert "self-host compiler" in got, got
    assert "argument(s)" not in got, got


def test_a_fn_spec_is_a_named_refusal_not_a_parse_error_or_a_dropped_fn(ns, admit):
    """Issue #2705: the reference accepts `ensures` on a `fn` and lowers it to a
    generated `prop test`, a section the self-host producer does not emit. The
    gate refuses the program BY NAME, under UNSUPPORTED, where it used to answer
    `BAD|expected { after fn signature` while `lower_to_ir` dropped the fn. The
    controls pin that only the clause is refused: the same fn without it, and
    `ensures` as an ordinary name, are admitted by both stages."""
    spec = "fn f(x: Int) -> Int ensures result == x { return x }\n"
    assert _ref(spec) == ("", "")
    expected = ("UNSUPPORTED|a function spec (`ensures`) is not supported by "
                "the self-host compiler")
    assert admit(spec) == expected
    assert ns["parse_refusal"](spec) == expected
    for control in ("fn f(x: Int) -> Int { return x }\n",
                    "fn ensures(x: Int) -> Int { let ensures = x\n"
                    "  return ensures }\n"):
        assert _ref(control) == ("", ""), control
        assert admit(control) == "", control


def test_the_call_layer_stays_silent_where_it_cannot_prove_the_premise(admit):
    """The companion bound: the shapes this slice must NOT decide, each with the
    reason it cannot. A refusal appearing here is a false rejection waiting to
    happen on real code."""
    quiet = [
        # a name the body REBINDS: the reference reads a local of function type
        # first, and typing a function-value call is the arrow slice's (T2c).
        "fn g(a: Int) -> Int { return a }\n"
        "fn f() -> Int { let h = g\n  return 1 }\n",
        # a receiver whose type is merely not inferred HERE — an arrow's result
        # — is not a receiver PROVABLY without one, so the unpinned-receiver
        # refusal must not reach it.
        "fn f() -> Int { let k = (x: Int) => x\n  let v = k(1)\n  return 1 }\n",
    ]
    for src in quiet:
        assert _ref(src) == ("", ""), \
            f"the probe is not admitted by the reference:\n{src}"
        assert admit(src) == "", src
    # A list transform is SUGAR for a free function, and the reference types the
    # DESUGARED call — so a builtin row must not be consulted for it. The
    # reference's own refusal here is the undeclared `list_map` NAME, which is
    # the G1 family no slice has built; what this slice owes is not to invent a
    # builtin refusal in its place.
    sugar = "fn f(c: List[Int]) -> List[Str] { return c.map(n => n.to_str()) }\n"
    assert _ref(sugar)[0] == "G1", _ref(sugar)
    got = admit(sugar)
    assert "builtin `" not in got and "stdlib method `" not in got, got


# ================================ the fn-body TYPE layer (docs/design/457 T3a)
#
# `_typed_fn_body` draws a module `fn` whose signature and body are built out of
# the spellings the statement layer decides over: every scalar and container
# type in a parameter and a return position, every operator family, literals at
# the `Float` bound, field and index reads, record literals and updates, and the
# statement forms that open a checking position (`let` with and without an
# annotation, assignment and its compound form, `return`, `if`/`while`/`assert`).
#
# It is a DIFFERENTIAL draw, not an expectation table: the reference is the
# ground truth on every input, and the two are compared on TAG and MESSAGE.
#
# Three divergence CLASSES survive by design; they are pinned below as named
# tests rather than described in a comment, so a slice that closes one has to
# come here and delete it. Each is the gate refusing LATER than the reference
# because the reference's earlier refusal belongs to a surface this slice does
# not build — an under-refusal, never a false rejection. The bound the fuzz
# actually holds is absolute: the gate never refuses a program the reference
# admits, and it never refuses with a tag or a sentence the reference does not
# have for that program.

_TFB_TYPES = ["Int", "Int32", "Float", "Str", "Bool", "Opt[Int]", "Opt[Str]",
              "List[Int]", "List[Str]", "Any", "TfbRow", "Map[Str, Int]"]
_TFB_BIN = ["+", "-", "*", "/", "%", "&", "|", "^", "<<", ">>", "==", "!=",
            "<", "<=", ">", ">=", "&&", "||", "??"]
_TFB_UN = ["!", "-", "~"]
_TFB_LITS = ["1", "2", "0", "3.5", "1e999", "1e308", "1.8e308", "0.5", '"s"',
             "true", "false", "null", "[]", "[1]", '["a"]', "{ h: 1 }",
             '{ h: "x" }', "None"]
_TFB_NAMES = ["a", "b", "c"]
_TFB_HEAD = "type TfbRow = { h: Str, name: Str }\n\n"


def _tfb_atom(rng, depth: int) -> str:
    k = rng.randrange(10)
    if depth <= 0 or k < 4:
        return rng.choice(_TFB_LITS + _TFB_NAMES)
    if k == 4:
        field = rng.choice(["h", "name", "length", "kind", "missing"])
        return f"{rng.choice(_TFB_NAMES)}.{field}"
    if k == 5:
        return f"{_tfb_atom(rng, depth - 1)}[{_tfb_atom(rng, depth - 1)}]"
    if k == 6:
        return (f"({_tfb_atom(rng, depth - 1)} {rng.choice(_TFB_BIN)} "
                f"{_tfb_atom(rng, depth - 1)})")
    if k == 7:
        return f"{rng.choice(_TFB_UN)}{_tfb_atom(rng, depth - 1)}"
    if k == 8:
        return ("{ " + f"{rng.choice(_TFB_NAMES)} | h = "
                f"{_tfb_atom(rng, depth - 1)}" + " }")
    verb = rng.choice(["to_str", "to_int", "to_int32", "length", "push"])
    return f"{rng.choice(_TFB_NAMES)}.{verb}()"


def _tfb_stmt(rng) -> str:
    k = rng.randrange(8)
    name = rng.choice(_TFB_NAMES)
    if k == 0:
        return f"let {name} = {_tfb_atom(rng, 2)}"
    if k == 1:
        return f"let {name}: {rng.choice(_TFB_TYPES)} = {_tfb_atom(rng, 2)}"
    if k == 2:
        return f"var {name} = {_tfb_atom(rng, 2)}"
    if k == 3:
        return f"{name} = {_tfb_atom(rng, 2)}"
    if k == 4:
        return f"{name} += {_tfb_atom(rng, 2)}"
    if k == 5:
        return f"if ({_tfb_atom(rng, 2)}) {{ let z = {_tfb_atom(rng, 1)} }}"
    if k == 6:
        return f"assert {_tfb_atom(rng, 2)}"
    return _tfb_atom(rng, 2)


def _typed_fn_body(rng) -> str:
    params = ", ".join(f"{n}: {rng.choice(_TFB_TYPES)}"
                       for n in _TFB_NAMES[:rng.randrange(1, 4)])
    body = "\n  ".join(_tfb_stmt(rng) for _ in range(rng.randrange(1, 5)))
    return (f"{_TFB_HEAD}fn f({params}) -> {rng.choice(_TFB_TYPES)} {{\n"
            f"  {body}\n  return {_tfb_atom(rng, 2)}\n}}\n")


# The reference messages whose family this slice deliberately leaves to a later
# one. A program whose reference refusal starts with one of these may be refused
# LATER by the gate (or not at all); a program whose reference refusal does NOT
# is held to tag and message exactly.
_TFB_LATER_SLICES = (
    # T2b: `builtin_check`'s receiver families and the unknown-receiver
    # HOST-METHOD refusal.
    "builtin `",
    "stdlib method `",
    # item 485: the `List` index bounds pass, which runs over a body before it
    # is lowered and so precedes every verdict here.
    "is out of range for a",
    # the INFER-position record update on a base that is not a record: code-less
    # in the reference and classified OUT of the gate's vocabulary, so spelling
    # it would trade a no-objection for a tag mismatch.
    "record update requires a record type",
    # the ordering family: `<`/`>` on an unorderable operand is code-less too.
    "cannot order `",
    # the NAMED record's field rules, which need the declared field SET the
    # statement layer's environment does not enumerate: the field-existence
    # read, and the two literal/annotation completeness sentences T2a names in
    # `_classify` above. `selfhost/lower.rvl` spells none of the three, so a
    # program whose reference minimum is one of them is refused LATER by the
    # gate (an under-refusal over some other true objection in the same body).
    "has no field `",
    "record literal for `",
    ", but the record has ",
)


# The tags this slice issues. A program whose reference minimum carries a tag
# outside this set is decided by some OTHER phase of the gate, and which of the
# two refusals is the minimum is that phase's ordering question, not this one's.
_TFB_TAGS = ("T1", "T2", "TYPE", "G1")


@pytest.mark.parametrize("seed", [11, 23, 97])
def test_typed_fn_body_fuzz_never_refuses_what_the_reference_admits(admit, seed):
    """THE BOUND, over 400 drawn fn bodies per seed.

    Two claims, in the order they matter:

      * the gate NEVER refuses a program the reference admits. Absolute, with no
        allowance — a false rejection is the one direction a gate may not err in;
      * where both sides' minimum refusal is in this slice's own vocabulary
        (`_TFB_TAGS`) and outside the families a later slice owns
        (`_TFB_LATER_SLICES`), the gate's verdict is the reference's TAG AND
        SENTENCE, byte for byte.

    What is deliberately not claimed: which of several true refusals is the
    minimum when one of them belongs to a surface this slice does not build.
    That is an under-refusal — the gate reports a LATER refusal, both of them
    real — and the census tracks it as a tag or message mismatch rather than a
    bypass."""
    rng = random.Random(seed)
    drawn = 0
    compared = 0
    for _ in range(400):
        src = _typed_fn_body(rng)
        try:
            ref_tag, ref_msg = _ref(src)
        except RecursionError:  # pragma: no cover - a deep draw, not a verdict
            continue
        got = admit(src)
        drawn += 1
        assert not (ref_tag == "" and got != ""), \
            f"the reference ADMITS this and the gate refused {got!r}:\n{src}"
        if got == "" or ref_tag not in _TFB_TAGS:
            continue
        if any(m in ref_msg for m in _TFB_LATER_SLICES):
            continue
        compared += 1
        assert got == f"{ref_tag}|{ref_msg}", \
            f"verdict differs from the reference:\n{src}"
    # non-vacuity: the draw really does reach the layer under test
    assert drawn >= 350, drawn
    assert compared >= 50, compared


def test_the_type_layer_reaches_a_module_fn_body(admit):
    """NON-VACUITY, spelled out: each statement position the slice opens draws
    the reference's own sentence."""
    cases = [
        ("fn f(n: Int) -> Int32 {\n  return n\n}\n",
         "T1|this function's return expects `Int32`, got `Int`"),
        ("fn f(a: Int32, b: Int) -> Int {\n  return a + b\n}\n",
         "T1|`+` does not mix `Int32` and `Int`"),
        ("fn f(s: Str) -> Str {\n  let c = s[0]\n  return c\n}\n",
         "T1|`Str` has no index operator — `[...]` indexes a `List` only"),
        ("fn f() -> Int {\n  var n = 1\n  n += 1e999\n  return n\n}\n",
         "TYPE|Float literal is infinite: it is outside the range of a "
         "64-bit float"),
        ("fn f(s: Str) -> Int {\n  assert s\n  return 0\n}\n",
         "T1|`assert` condition expects `Bool`, got `Str`"),
        ("fn f(s: Str) -> Int {\n  while (s) { let z = 1 }\n  return 0\n}\n",
         "T1|`while` condition expects `Bool`, got `Str`"),
        ("fn f(xs: List[Int]) -> Int {\n  for (x of xs) { let z = ~x }\n"
         "  return 0\n}\n",
         "T1|`~` requires an `Int32` operand, got `Int`"),
        ("fn f() -> List[Int] {\n  return [\"a\"]\n}\n",
         "T1|element of `List[Int]` expects `Int`, got `Str`"),
    ]
    for src, expected in cases:
        assert admit(src) == expected, src
        _agree(admit, src)


def test_the_type_layer_stays_silent_where_it_cannot_decide(admit):
    """The other half of the bound, as named cases: each of these is a program
    the reference ADMITS whose shape the walk approximates, and the walk must
    say nothing about any of them."""
    admitted = [
        # a structural record literal flowing into a NOMINAL record — resolved
        # through the declared-type table this walk does not carry
        "type R = { h: Str }\n\nfn f() -> R {\n  return { h: \"x\" }\n}\n",
        # a container of them, which the bracket-only argument split used to
        # read as a two-argument `List`
        "type R = { h: Str }\n\nfn f() -> List[R] {\n"
        "  return [{ h: \"x\" }]\n}\n",
        # calling an async-typed value yields the UNWRAPPED `T` (item 92 §2)
        "fn run(start: Str, step: (Str) -> Async[Str]) -> Str {\n"
        "  let a = step(start)\n  return a\n}\n",
        # a generic callee's declared return is unified at the call site, which
        # is the signature slice's; the parameter's own name is not the answer
        "fn ident(x: T) -> T {\n  return x\n}\n"
        "fn use_it() -> Str {\n  return ident(\"hello\")\n}\n",
        # the accumulator idiom: a bottom-typed binding learns its element type
        # at the first reassignment
        "fn f() -> Map[Str, Int] {\n  var m = Map.empty()\n"
        "  m = m.set(\"k\", 1)\n  return m\n}\n",
        # a `Float` literal at the very edge of binary64 is finite
        "fn f() -> Float {\n  return 1.7976931348623157e308\n}\n",
    ]
    for src in admitted:
        assert _ref(src) == ("", ""), f"the reference refuses this now:\n{src}"
        assert admit(src) == "", src




# ==================== name resolution (docs/design/457, the G1 read position) =
#
# `_lower_pure_expr`'s `ExprVar` arm. `_nr_program` draws a module `fn` whose
# body READS names from four disjoint pools — the fn's own binders, the module's
# declarations, the callable universe (`Map`/`Pool`/`Job`/`Stream`,
# `Some`/`None`/`Ok`/`Err`, `endorse`), and names nothing declares — at every
# position the lowering walk descends through: a bare read, a call callee, a
# call argument, a field target, an index, an interpolation, a ternary arm, a
# list element, a record field and a receiver-first list transform.
#
# It is a DIFFERENTIAL draw compared on TAG and MESSAGE, not an expectation
# table, and the absolute half of the bound (never refuse what the reference
# admits) is what the mixture of declared and undeclared pools is for.

_NR_HEAD = """type NrRow = { h: Str }
type NrShape = NrCircle | NrSquare(Int)

fn nr_helper(n: Int) -> Int {
  return n
}

extern pure fn nr_ext(s: Str) -> Str = @py { return s }

"""

# Names the reference resolves: the fn's binders, the module's declarations and
# the callable universe. Nothing drawn from here may EVER be refused.
_NR_DECLARED = ["a", "b", "c", "loc", "nr_helper", "nr_ext", "Map", "Pool",
                "Job", "Stream", "Some", "None", "Ok", "Err", "endorse",
                "NrCircle", "NrSquare"]
# Names nothing declares. The item-384 redirect table is deliberately absent:
# those draw the reference's own sentence, not G1, and the token scanner that
# ports them runs ahead of this walk.
_NR_UNDECLARED = ["zz", "nobody", "missing", "nr_absent", "qqq", "list_map"]


def _nr_name(rng):
    return rng.choice(_NR_DECLARED if rng.randrange(3) else _NR_UNDECLARED)


def _nr_expr(rng, depth=1):
    n = _nr_name(rng)
    k = rng.randrange(10 if depth else 1)
    if k == 0:
        return n
    if k == 1:
        return f"{n}({_nr_expr(rng, 0)})"
    if k == 2:
        return f"nr_helper({_nr_expr(rng, 0)})"
    if k == 3:
        return f"{n}.h"
    if k == 4:
        return f"{n}[0]"
    if k == 5:
        return f"`x${{{_nr_expr(rng, 0)}}}y`"
    if k == 6:
        return f"(a > 0 ? {_nr_expr(rng, 0)} : {_nr_expr(rng, 0)})"
    if k == 7:
        return f"[{_nr_expr(rng, 0)}]"
    if k == 8:
        return "{ h: " + _nr_expr(rng, 0) + " }"
    return f"{n}.{rng.choice(['map', 'filter', 'reduce'])}(nr_helper)"


def _nr_stmt(rng):
    e = _nr_expr(rng)
    tag = rng.randrange(99)
    k = rng.randrange(6)
    if k == 0:
        return f"let s{tag} = {e}"
    if k == 1:
        return f"var v{tag} = {e}"
    if k == 2:
        return e
    if k == 3:
        return f"if (a > 0) {{ let w{tag} = {e} }}"
    if k == 4:
        return f"while (false) {{ let u{tag} = {e} }}"
    return f"for (it{tag} of c) {{ let y{tag} = {e} }}"


def _nr_program(rng) -> str:
    body = "\n  ".join(_nr_stmt(rng) for _ in range(rng.randrange(1, 4)))
    return (f"{_NR_HEAD}fn f(a: Int, b: Str, c: List[Int]) -> Int {{\n"
            f"  let loc = a\n"
            f"  {body}\n  return a\n}}\n")


# The families whose EARLIER reference refusal this slice does not build, so a
# program carrying one may be refused later by the gate, or not at all.
_NR_LATER_SLICES = (
    # T2d: a match arm's payload binding, which the lowering walk does not enter
    "is not a case of",
    # item 485: the List index bounds pass runs over a body before it is lowered
    "is out of range for a",
    # the NAMED record's field-existence rule (the declared field SET)
    "has no field `",
    # the ordering family, code-less in the reference
    "cannot order `",
    # the ADT CONSTRUCTOR's payload rule (`typecheck.py`, `_case_call`): the
    # signature layer (docs/design/457 T2b) builds module-`fn` and host
    # signatures, and a case constructor's is not one of them. The reference
    # raises it while typing the call, which is ahead of the lowering walk this
    # slice runs in, so the gate reports a LATER refusal instead.
    "payload expects",
    # the same constructor's payload COUNT (issue #2447): `NrCircle(x)` calls
    # a nullary case with an argument. The gate does not count case arguments
    # yet (tests/test_selfhost_compile.py::CASE_ARITY_NATIVE_VERDICTS), so it
    # reports a LATER refusal, as for `payload expects`.
    "payload argument",
    # a callable NAME read as a VALUE. `nr_helper` and `nr_ext` resolve here —
    # that is this slice's whole claim — but neither the signature rows nor the
    # `fn`-token scan gives such a read a function TYPE, so a refusal that
    # SPELLS one (`got `(Str) -> Str``) is one the type layer could not reach.
    # Owned by the signature slice, which decides what a name's type is; matched
    # on the arrow because that is the only thing the missing type appears as.
    ") -> ",
    # the TERNARY branch-agreement rule (`typecheck.py`): the two arms of
    # `cond ? A : B` must share a type. The draw is `_nr_expr`'s `k == 6`, and
    # against `_NR_HEAD`'s `type NrShape = NrCircle | NrSquare(Int)` an arm that
    # is the bare case `NrCircle` beside one that is `c: List[Int]` always
    # disagrees. The reference raises it while TYPING the statement, ahead of the
    # lowering walk this slice runs in, so a program carrying one is refused by
    # the gate at a LATER statement — the name read inside a following statement,
    # which is a true refusal of the same program and not a gate error. Owned by
    # the type layer, like `payload expects` above.
    "ternary branches disagree",
    # the call-callee rule (`typecheck.py`, `_infer_ast`'s ExprCall arm): a
    # call whose callee's type is definitely not a function — the draw is
    # `_nr_expr` calling a parameter (`a(list_map)`, `c(nobody)`). The
    # reference raises it while TYPING the call, ahead of the lowering walk
    # this slice runs in, so the gate reports a LATER refusal instead — the
    # undeclared name read inside the argument, a true refusal of the same
    # program and not a gate error. Owned by the type layer, like
    # `payload expects` above; the self-hosted checker names the same
    # divergence in tests/test_selfhost_checker.py.
    "the callee of this call has type",
)

_NR_TAGS = ("G1", "T1", "T2", "TYPE", "HOST-METHOD", "HOST-ARITY")


@pytest.mark.parametrize("seed", [3, 19, 41])
def test_name_resolution_fuzz_agrees_on_tag_and_message(admit, seed):
    """THE BOUND, over 400 drawn name-reading fn bodies per seed.

      * the gate NEVER refuses a program the reference admits — absolute, with
        no allowance. Two thirds of every drawn name comes from the DECLARED
        pool, so this half of the claim is the one that carries the risk;
      * where the reference's own refusal is in this slice's vocabulary and
        outside a later slice's family, the gate's verdict is the reference's
        TAG AND SENTENCE, byte for byte.
    """
    rng = random.Random(seed)
    drawn = 0
    compared = 0
    g1 = 0
    for _ in range(400):
        src = _nr_program(rng)
        try:
            ref_tag, ref_msg = _ref(src)
        except RecursionError:  # pragma: no cover - a deep draw, not a verdict
            continue
        got = admit(src)
        drawn += 1
        assert not (ref_tag == "" and got != ""), \
            f"the reference ADMITS this and the gate refused {got!r}:\n{src}"
        if got == "" or ref_tag not in _NR_TAGS:
            continue
        if any(m in ref_msg for m in _NR_LATER_SLICES):
            continue
        compared += 1
        if ref_tag == "G1":
            g1 += 1
        assert got == f"{ref_tag}|{ref_msg}", \
            f"verdict differs from the reference:\n{src}"
    assert drawn >= 350, drawn
    assert compared >= 150, compared
    assert g1 >= 50, g1


def test_the_name_resolution_rule_reaches_every_lowered_position(admit):
    """Each position the lowering walk descends through, as a named case. A
    reader that stopped short of one of these would leave the family half
    built, and the fuzz above would only report it as a rate.

    Every row asserts the REFERENCE first, so a body whose reference refusal is
    some other rule cannot pass as a witness for this one. The interpolation row
    is a `let` and not a `return` for exactly that reason: a `Str` template in a
    `-> Int` fn draws the return-type mismatch, which the reference raises while
    TYPING the statement and so ahead of the name it would otherwise resolve."""
    head = "type NrRow = { h: Str }\n\nfn g(n: Int) -> Int { return n }\n\n"
    bodies = [
        "  return zz",
        "  return zz(1)",
        "  return g(zz)",
        "  return zz.h",
        "  return zz[0]",
        '  let t = `a${zz}b`  return 1',
        "  return (a > 0 ? zz : 1)",
        "  let xs = [zz]  return 1",
        "  let r = { h: zz }  return 1",
        "  let y = -zz  return 1",
        "  let y = zz + 1  return 1",
        "  if (a > 0) { let y = zz }  return 1",
        "  while (false) { let y = zz }  return 1",
        "  for (v of [1]) { let y = zz }  return 1",
        "  var m = 1  m = zz  return 1",
        "  assert zz  return 1",
    ]
    for body in bodies:
        src = f"{head}fn f(a: Int) -> Int {{\n{body}\n}}\n"
        assert _ref(src) == ("G1", "`zz` is not declared in this function"), src
        assert admit(src) == "G1|`zz` is not declared in this function", src
        _agree(admit, src)


def test_an_adt_case_resolves_by_its_payload_and_its_position(admit):
    """The ADT-case half of the read rule, which the differential fuzz above
    found and this pins by name.

    The reference's `ExprVar` arm lets a case name stand as a VALUE only where
    `_tagged_case` reports no payload and an ADT that is neither `Result` nor
    `Opt`; anything else falls through to `callables`, which no case name joins.
    The CALL position is looser — `_lower_pure_expr`'s `ExprCall` arm builds an
    `adt` node for any unshadowed case — so the same name is declared as a
    constructor and undeclared as a value."""
    head = "type NrShape = NrCircle | NrSquare(Int)\n\n"
    refused = [
        "  let x = NrSquare\n  return 1",
        "  let x = NrSquare.h\n  return 1",
        "  return (true ? 1 : NrSquare)",
    ]
    for body in refused:
        src = f"{head}fn f() -> Int {{\n{body}\n}}\n"
        assert _ref(src) == ("G1",
                             "`NrSquare` is not declared in this function"), src
        assert admit(src) == "G1|`NrSquare` is not declared in this function", src
    admitted = [
        # the NULLARY case as a value, and the payload-carrying one CALLED
        f"{head}fn f() -> NrShape {{\n  return NrCircle\n}}\n",
        f"{head}fn f() -> NrShape {{\n  return NrSquare(1)\n}}\n",
        # `Ok`/`Err` are `Result` cases, so neither stands bare as a value —
        # but both are in `_BUILTIN_CONSTRUCTORS`, which is why they resolve
        "fn f() -> Int {\n  let x = Ok\n  let y = Ok(1)\n  return 1\n}\n",
        # a parameter SHADOWS a case of the same spelling (issue #320)
        "type S = A | B(Int)\n\nfn f(B: Int) -> Int {\n  return B\n}\n",
    ]
    for src in admitted:
        assert _ref(src) == ("", ""), f"the reference refuses this now:\n{src}"
        assert admit(src) == "", src


def test_the_name_resolution_rule_stays_silent_where_it_cannot_decide(admit):
    """The other half of the bound as named cases: programs the reference
    ADMITS whose shape this rule approximates, and says nothing about."""
    admitted = [
        # a nullary ADT case is a VALUE, not an unresolved name
        "type Shape = Circle | Square\n\nfn f() -> Shape {\n  return Circle\n}\n",
        # a module `fn` read as a function VALUE, not called
        "fn g(n: Int) -> Int { return n }\n"
        "fn f() -> Int {\n  let h = g\n  return h(1)\n}\n",
        # an `extern`'s name, which no signature row of this reader spells in
        # full when the declaration carries a witness or a slot
        'extern pure fn e(s: Str) -> Str = @py { return s }\n'
        'fn f() -> Str {\n  return e("x")\n}\n',
        # the loop binder is live inside the body and gone after it
        "fn f(xs: List[Int]) -> Int {\n  var t = 0\n"
        "  for (x of xs) { t += x }\n  return t\n}\n",
        # a `let` may mention its own name: the reference binds it in `scope`
        # before it lowers the initialiser
        "fn f(n: Int) -> Int {\n  let n2 = n\n  return n2\n}\n",
        # `endorse` and the host roots
        'fn f() -> Int {\n  let m = Map.new()\n  let p = Map.empty()\n'
        '  return 1\n}\n',
    ]
    for src in admitted:
        assert _ref(src) == ("", ""), f"the reference refuses this now:\n{src}"
        assert admit(src) == "", src


# ============ the provide-method / component TYPE layer (docs/design/457)
#
# The half the fn-body slice above deliberately left empty: a component body and
# a provide-method body resolve their names through the component's own header —
# the requirement handles, the service signature, the config fields, the
# activation locals — and none of those was in the type environment, so every
# expression in one was answered with silence.
#
# The corpus documents this closes, each drawing the reference's own sentence:
_PROVIDE_FIXTURES = [
    # the service is the source of truth for a provider's signature (A6): a
    # restated parameter annotation is compared against the declaration
    ("t7_provide_param_annotation_mismatch",
     "T1|parameter `sql` of `query` (from service `Db`) expects `Str`, "
     "got `Int`"),
    # ... and a provider must produce what its service promises
    ("t16_provide_method_missing_return",
     "T1|`get` implements `Store.get`, which returns `Str`, but this body "
     "never returns a value"),
    # the method's own body, typed from the service signature and its
    # annotated locals
    ("t30_field_read_on_any_provide_method",
     "T1|field read `.kind` on a value of type `Any` — an erased value has "
     "no known fields"),
    ("t31_index_non_int_provide_method", "T1|index expects `Int`, got `Str`"),
    # a call through a requirement handle, held to the declared signature
    ("t1_service_arg_type",
     "T1|`db.query` argument `sql` expects `Str`, got `Int`"),
    # ... with the activation local typed from the operation it binds
    ("t4_field_arg_type",
     "T1|`s.take` argument `s` expects `Str`, got `Int`"),
    # the config block's own rule
    ("t3_config_default_type",
     "T1|config field `n` default expects `Int`, got `Str`"),
]


@pytest.mark.parametrize("name,expected", _PROVIDE_FIXTURES)
def test_the_provide_method_documents_draw_the_reference_sentence(
        admit, name, expected):
    src = _fixture(name)
    tag, msg = _ref(src)
    assert f"{tag}|{msg}" == expected, "the reference moved: " + name
    assert admit(src) == expected, name


# ------------------------------------------- issue #2544: the non-function call
#
# `refuse_call_on_non_function` is a TYPECHECK rule: a call on a binder whose
# declared type is definitely not a function, while a same-named module
# `fn`/extern or ADT case exists, would name that callable and silently drop
# the binding. The self-host's `tk_call` decides it in the reference's position
# (`tk_non_function_call`) and spells the reference's sentence byte for byte.
#
# The rule shares a binder with item 445's `_refuse_callable_shadowing`, which
# raises its G6 sentence BEFORE the type layer. The reference's scan is complete,
# so for every binder form except a provide method's PARAMETERS (its parameter
# list is names, not typed nodes) the G6 sentence is the one both compilers must
# spell. The self-host's token scan of a module `fn` body deliberately stands
# down on a `=>`, and it does not walk component-method or test scopes, so the
# typecheck rule must not claim the module-`fn`/extern half in those strata: the
# guard keys that half on the `mp` marker `mth_param_tys` writes, and only the
# CASE half (which item 445 does not consider) is decided everywhere.
#
# `_NR_LATER_SLICES` used to carry this family by name while the gate admitted
# the shape. It no longer does; these are the rows that keep the port honest.
_2544_REFUSED_PROGRAMS = [
    # the issue's reproducer: a `Str` parameter called as if it were the
    # same-named module `fn`
    ("provide_fn", "\n".join([
        "fn tag(s: Str) -> Str { return s }",
        "service Cache {",
        "  fn f(tag: Str) -> Str",
        "}",
        "component C provides cache: Cache {",
        "  provide cache {",
        '    fn f(tag) = tag("x")',
        "  }",
        "}",
    ]) + "\n"),
    # the same shape in a brace body: the rule is the call's, not the body form's
    ("provide_block", "\n".join([
        "fn tag(s: Str) -> Str { return s }",
        "service Cache {",
        "  fn f(tag: Str) -> Str",
        "}",
        "component C provides cache: Cache {",
        "  provide cache {",
        '    fn f(tag) { return tag("x") }',
        "  }",
        "}",
    ]) + "\n"),
    # an extern is the same collision: the guard keys on the binder's type, not
    # on which module callable the name would reach
    ("provide_extern", "\n".join([
        "extern pure fn stamp(s: Str) -> Str = @py { return s }",
        "service Cache {",
        "  fn f(stamp: Str) -> Str",
        "}",
        "component C provides cache: Cache {",
        "  provide cache {",
        '    fn f(stamp) = stamp("x")',
        "  }",
        "}",
    ]) + "\n"),
    # the case half: a `Str` parameter can never construct `Mk`
    ("provide_case", "\n".join([
        "type T = Mk(Str)",
        "service M {",
        "  fn go(Mk: Str) -> T",
        "}",
        "component C provides m: M {",
        "  provide m {",
        '    fn go(Mk) = Mk("x")',
        "  }",
        "}",
    ]) + "\n"),
]

# The refusals the guard must NOT make, each because the reference admits it:
# the #1823 callable-valued carve-out, the open callable heads, and the
# callable-existence limit.
_2544_ADMITTED_PROGRAMS = [
    # a function-valued parameter IS the callee, even beside a module `fn`
    ("fn_valued", "fn f(x: Int) -> Int { return x }\n"
                  "service M { fn go(f: (Int) -> Int, n: Int) -> Int }\n"
                  "component C provides m: M {\n"
                  "  provide m { fn go(f, n) = f(n) }\n"
                  "}\n"),
    # ... in the generic spelling too
    ("Fn_valued", "fn f(x: Int) -> Int { return x }\n"
                  "service M { fn go(f: Fn[Int, Int], n: Int) -> Int }\n"
                  "component C provides m: M {\n"
                  "  provide m { fn go(f, n) = f(n) }\n"
                  "}\n"),
    # a non-function binder with no same-named module callable names no
    # fall-through, so the ordinary checks own the call
    ("no_callee", "service M { fn go(s: Str) -> Str }\n"
                  "component C provides m: M { provide m { fn go(s) = s(\"x\") } }\n"),
    # a shared name that is never CALLED is the common, unambiguous shape
    ("never_called", "fn tag(s: Str) -> Str { return s }\n"
                     "service M { fn go(tag: Str) -> Str }\n"
                     "component C provides m: M {\n"
                     "  provide m { fn go(tag) = \"x\" }\n"
                     "}\n"),
    # `Never` is the uninhabited bottom: the call is vacuous, not a fall-through
    ("never_ty", "fn nv(x: Int) -> Int { return x }\n"
                 "service M { fn go(nv: Never, n: Int) -> Int }\n"
                 "component C provides m: M {\n"
                 "  provide m { fn go(nv, n) = nv(1) }\n"
                 "}\n"),
    # `Any` is erased dynamic, not known non-function
    ("any_ty", "fn f(x: Int) -> Int { return x }\n"
               "service M { fn go(f: Any) -> Any }\n"
               "component C provides m: M {\n"
               "  provide m { fn go(f) = f(1) }\n"
               "}\n"),
]

# The strata where item 445's G6 sentence is the reference's answer, so the
# #2544 guard must not spell its T1 sentence there. The reference's scan is
# complete; this gate's token scan bails on the `=>` and leaves a component
# undecided when a candidate name occurs outside its brace-bodied provide
# methods, so its no-objection is the allowed direction.
_2544_G6_OWNED_PROGRAMS = [
    # a module `fn` body with an arrow: the `=>` fence stands the G6 scan down
    ("fn_arrow_fence", "fn tag(s: Str) -> Str { return s }\n"
                       "fn f(tag: Str) -> Str {\n"
                       "  let g: (Int) -> Int = (n: Int) => n\n"
                       '  return tag("x")\n'
                       "}\n"),
    # a method PARAMETER whose name is also bound by a sibling method's `let`:
    # the reference's component-wide scan answers G6 at the `let`, so the guard
    # must stand down even though the parameter is the missed binder
    ("parameter_and_sibling_let",
     "fn tag(s: Str) -> Str { return s }\n"
     "service Cache { fn f(tag: Str) -> Str }\n"
     "component C provides cache: Cache {\n"
     "  provide cache {\n"
     '    fn f(tag) = tag("x")\n'
     "    fn g(key) {\n"
     '      let tag = "y"\n'
     "      return key\n"
     "    }\n"
     "  }\n"
     "}\n"),
]

# The G6-first strata this gate's token scan DOES cover: the guard must leave
# them to item 445 and the verdicts agree byte for byte.
_2544_G6_AGREED_PROGRAMS = [
    # an annotated local in a module `fn` body, no `=>` to stand the scan down
    ("fn_annotated_let", "fn tag(s: Str) -> Str { return s }\n"
                         "fn f(g: Int) -> Str {\n"
                         '  let tag: Str = "z"\n'
                         '  return tag("x")\n'
                         "}\n"),
    ("fn_plain_let", "fn tag(s: Str) -> Str { return s }\n"
                     "fn f(g: Int) -> Str {\n"
                     '  let tag = "z"\n'
                     '  return tag("x")\n'
                     "}\n"),
    # a provide-method LOCAL: every occurrence of the name is inside a
    # brace-bodied provide method, so the component walk decides it
    ("method_let", "fn tag(s: Str) -> Str { return s }\n"
                   "service Cache { fn f(key: Str) -> Str }\n"
                   "component C provides cache: Cache {\n"
                   "  provide cache {\n"
                   "    fn f(key) {\n"
                   '      let tag = "x"\n'
                   "      return tag(key)\n"
                   "    }\n"
                   "  }\n"
                   "}\n"),
    # a test block's local, read the way a module `fn` body is
    ("test_local", "fn tag(s: Str) -> Str { return s }\n"
                   'test "t" {\n'
                   '  let tag = "x"\n'
                   '  assert tag("y") == "y"\n'
                   "}\n"),
]


@pytest.mark.parametrize("case", _2544_REFUSED_PROGRAMS,
                         ids=[n for n, _ in _2544_REFUSED_PROGRAMS])
def test_a_call_on_a_non_function_binder_agrees_byte_for_byte(admit, case):
    """Issue #2544's remaining slice: the reference's own sentence, byte for
    byte, now that `selfhost/lower.rvl` decides `refuse_call_on_non_function`.

    Each row asserts the reference's tag first, so a program whose reference
    refusal is some other rule cannot pass as a witness for this one. A gate
    that still admitted the shape fails `_agree` on the message, which is what
    the dropped `_NR_LATER_SLICES` allowance used to hide."""
    _, src = case
    assert _ref(src)[0] == "T1", src
    _agree(admit, src)


@pytest.mark.parametrize("case", _2544_ADMITTED_PROGRAMS,
                         ids=[n for n, _ in _2544_ADMITTED_PROGRAMS])
def test_the_non_function_call_guard_stays_admitted_where_the_reference_does(
        admit, case):
    """The guard's limits, on the gate side: the #1823 carve-out, the open
    callable heads, and the callable-existence rule. A guard that judged the
    binder without its callable types refuses the two function-valued rows; one
    that judged `not a function` without the open heads refuses the `Never` and
    `Any` rows; one that ignored the call position refuses `never_called`; and
    one without the callable-existence limit refuses `no_callee`."""
    _, src = case
    assert _ref(src) == ("", ""), src
    _agree(admit, src)


# Known gap, G6: a call inside a template interpolation is one template token
# to the gate's scan, so it is not seen. The reference names the first test's
# `other` (line 5); the gate reads that test as clean and names the second
# test's `pick` (line 10). Both refuse with G6; only the reported declaration
# differs. The row pins the refusal on both sides and records the difference,
# so a fix that closes the gap, or one that turns it into an admit, shows here.
_G6_INTERPOLATED_CALL = """
fn pick(fallback: Str) -> Str { return fallback }
fn other(fallback: Str) -> Str { return fallback }
test "first in source" {
  let a = "b"
  let other = a
  assert `${other("b")}` == "b"
}
test "second in source" {
  let first = pick("b")
  let pick = first
  assert pick == "b"
}
"""


def test_a_call_inside_an_interpolation_is_a_known_g6_line_gap(admit):
    tag, msg = _ref(_G6_INTERPOLATED_CALL)
    assert tag == "G6" and msg.startswith("`other` is bound here"), (tag, msg)
    got = admit(_G6_INTERPOLATED_CALL)
    assert got.startswith("G6|`pick` is bound here"), (
        f"gate {got!r}: the known gap names `pick`; both sides must refuse G6")


@pytest.mark.parametrize("case", _2544_G6_OWNED_PROGRAMS,
                         ids=[n for n, _ in _2544_G6_OWNED_PROGRAMS])
def test_the_non_function_guard_leaves_the_item_445_strata_to_the_reference(
        admit, case):
    """The G6-first strata, pinned against the first cut of this port, which
    decided a same-named module `fn`/extern here and spelled the T1 sentence
    where the reference spells G6. The gate's own no-objection on these scopes
    is the under-refusal it already had; the assertion is that the sentence a
    reader sees is never a claim the other compiler contradicts."""
    _, src = case
    assert _ref(src)[0] == "G6", src
    got = admit(src)
    assert got == "", f"gate spells {got!r} where the reference spells G6:\n{src}"


@pytest.mark.parametrize("case", _2544_G6_AGREED_PROGRAMS,
                         ids=[n for n, _ in _2544_G6_AGREED_PROGRAMS])
def test_the_non_function_guard_leaves_the_item_445_scanned_fns_to_g6(
        admit, case):
    """The G6 strata the gate's token scan DOES cover. The item-445 verdict is
    reached before the type layer and must stay there: a guard placed ahead of
    it, or one that did not exclude these binder forms, would replace a G6 the
    reference spells with a T1 it does not."""
    _, src = case
    assert _ref(src)[0] == "G6", src
    _agree(admit, src)


# --------------------------------------------------- the differential fuzz
#
# `_provide_program` draws a component around ONE service: the operation's
# parameter and return types, the method's own (optional) restatement of them,
# a body of the statement forms a provide method takes, and an activation body
# that calls through a requirement handle. It is a differential draw — the
# reference is the ground truth on every input and the two are compared on TAG
# and MESSAGE.

_PV_TYPES = ["Int", "Int32", "Float", "Str", "Bool", "Opt[Int]", "List[Int]",
             "Any", "PvRow", "Map[Str, Int]"]
# `k` and `v` are the drawn method's own parameters. A config field is NOT in
# the pool: the reference spells one `config.<name>`, and a bare `cfg` is an
# undeclared name the wiring walk refuses, which would make the draw measure G1.
_PV_LITS = ["1", "0", "3.5", '"s"', "true", "[]", "[1]", '{ h: "x", n: 1 }',
            "None", "k", "v"]
_PV_CFG_DEFAULTS = ["1", '"s"', "true", "3.5"]
_PV_HEAD = ("type PvRow = { h: Str, n: Int }\n"
            "extern pure fn pv_any(s: Str) -> Any\n"
            "  = @py { return s }\n"
            "  = @ts { return s }\n"
            "extern emission fn down_log(m: Str) -> Int\n"
            "  = @py { return 0 }\n"
            "  = @ts { return 0 }\n\n")


def _pv_expr(rng) -> str:
    k = rng.randrange(8)
    if k < 3:
        return rng.choice(_PV_LITS)
    if k == 3:
        return f"{rng.choice(_PV_LITS)}.{rng.choice(['h', 'n', 'missing'])}"
    if k == 4:
        return f"{rng.choice(_PV_LITS)}[{rng.choice(_PV_LITS)}]"
    if k == 5:
        op = rng.choice(["+", "-", "*", "==", "<", "&&", "??"])
        return f"({rng.choice(_PV_LITS)} {op} {rng.choice(_PV_LITS)})"
    if k == 6:
        return f"pv_any({rng.choice(_PV_LITS)})"
    return f"{rng.choice(['!', '-', '~'])}{rng.choice(_PV_LITS)}"


def _pv_stmt(rng, n: int) -> str:
    """One statement of a provide-method body. The forms are the ones the
    reference's parser takes THERE — a bare expression and an `assert` are
    statements in a `fn` body and parse errors in a provide method, so drawing
    one would measure the parser rather than the type layer.

    Each binding gets a FRESH name. A repeated one is a `_check_rebind` G6, and
    a body carrying both that and a type refusal measures the ORDERING question
    pinned in `test_a_wiring_refusal_outranks_an_earlier_type_one` rather than
    the type layer this draw is for."""
    k = rng.randrange(4)
    if k == 0:
        return f"let w{n} = {_pv_expr(rng)}"
    if k == 1:
        return f"let w{n}: {rng.choice(_PV_TYPES)} = {_pv_expr(rng)}"
    if k == 2:
        return f"let w{n} = emit down_log({_pv_expr(rng)})"
    return f"return {_pv_expr(rng)}"


def _provide_program(rng) -> str:
    pty, vty, rty = (rng.choice(_PV_TYPES) for _ in range(3))
    ann = "" if rng.randrange(2) else f": {rng.choice(_PV_TYPES)}"
    ret = "" if rng.randrange(2) else f" -> {rng.choice(_PV_TYPES)}"
    body = "\n      ".join(_pv_stmt(rng, n)
                           for n in range(rng.randrange(1, 4)))
    setup = ""
    if rng.randrange(2):
        setup = (f"  let got = effect up.read({rng.choice(_PV_LITS)})"
                 f" undo up.read(\"x\")\n")
    return (
        f"{_PV_HEAD}"
        f"service PvUp {{ fn read(a: {rng.choice(_PV_TYPES)}) -> "
        f"{rng.choice(_PV_TYPES)} }}\n"
        f"service PvDown {{ fn put(k: {pty}, v: {vty}) -> {rty} }}\n\n"
        f"component PvC requires up: PvUp provides down: PvDown {{\n"
        f"  config {{ cfg: {rng.choice(_PV_TYPES)} = "
        f"{rng.choice(_PV_CFG_DEFAULTS)} }}\n"
        f"{setup}"
        f"  provide down {{\n"
        f"    fn put(k{ann}, v){ret} {{\n"
        f"      {body}\n"
        f"    }}\n"
        f"  }}\n}}\n")


# The reference messages whose family the provide-method slice leaves to a later
# one, exactly as `_TFB_LATER_SLICES` does for the fn-body one.
_PV_LATER_SLICES = _TFB_LATER_SLICES + (
    # T2b: the unified signature of a generic / builtin receiver, and the
    # arity and existence halves of the A6 provision rules the gate steps over
    "is not a method of service",
    "params but service",
    # the missing-return rule's sibling, which needs the control-flow shape
    # `span_may_return` deliberately refuses to guess at
    "control can reach the end",
    # G1/G6 name discipline over a component body, decided by the wiring walk
    "is not declared in",
    "is already bound in",
    # the CHECK-position record rules over a component body (T2c/T3b)
    "record update",
)

_PV_TAGS = ("T1", "T2", "TYPE")


@pytest.mark.parametrize("seed", [5, 41, 83])
def test_provide_program_fuzz_never_refuses_what_the_reference_admits(
        admit, seed):
    """THE BOUND over 300 drawn components per seed, in the order the two claims
    matter:

      * the gate NEVER refuses a program the reference admits. Absolute, no
        allowance — a false rejection is the one direction a gate may not err in;
      * where both sides' minimum refusal is in this slice's vocabulary
        (`_PV_TAGS`) and outside the families a later slice owns, the gate's
        verdict is the reference's TAG AND SENTENCE, byte for byte."""
    rng = random.Random(seed)
    drawn = 0
    compared = 0
    for _ in range(300):
        src = _provide_program(rng)
        try:
            ref_tag, ref_msg = _ref(src)
        except RecursionError:  # pragma: no cover - a deep draw, not a verdict
            continue
        got = admit(src)
        drawn += 1
        assert not (ref_tag == "" and got != ""), \
            f"the reference ADMITS this and the gate refused {got!r}:\n{src}"
        if got == "" or ref_tag not in _PV_TAGS:
            continue
        if any(m in ref_msg for m in _PV_LATER_SLICES):
            continue
        compared += 1
        assert got == f"{ref_tag}|{ref_msg}", \
            f"verdict differs from the reference:\n{src}"
    assert drawn >= 280, drawn
    assert compared >= 20, compared


def test_a_transparent_alias_is_not_a_type_of_its_own(admit):
    """THE REGRESSION THE FUZZ COULD NOT DRAW, in both bodies and at every
    declaration site the slice reads.

    `type Idx = Int` is ERASED by the reference before it compares anything, so
    `xs[i]` with `i: Idx` is an `Int` index and is admitted. A gate that reads
    the alias as a type of its own refuses all eight of these — a false
    rejection, and one that reaches every rule at once rather than a single
    position. The fuzz draws only declared spellings, so it never wrote an
    alias and never saw it; these are hand-written for that reason.

    Until alias erasure lands (it is its own slice), a spelling mentioning a
    DECLARED name whose shape this walk does not carry decides nothing. The
    `decl <Name>` row is what bounds that to the alias question — see
    `test_an_undeclared_type_name_is_still_decided` for the other side of it."""
    admitted = [
        # a service parameter, reaching the method body's index rule
        "type Idx = Int\nservice S { fn at(xs: List[Int], i: Idx) -> Int }\n"
        "component C provides s: S {\n"
        "  provide s { fn at(xs, i) { return xs[i] } }\n}\n",
        # the A6 parameter-annotation rule: the alias and its expansion are the
        # same type to the reference
        "type Idx = Int\nservice S { fn at(i: Idx) -> Int }\n"
        "component C provides s: S { provide s { fn at(i: Int) = i } }\n",
        # ... and the return-annotation twin
        "type Idx = Int\nservice S { fn at(i: Int) -> Idx }\n"
        "component C provides s: S { provide s { fn at(i: Int) -> Int = i } }\n",
        # a requirement call's argument
        "type Idx = Int\nservice S { fn at(i: Idx) -> Idx }\n"
        "component C requires s: S {\n"
        "  let n = effect s.at(3) undo s.at(4)\n}\n",
        # a config field's declared type
        "type Idx = Int\nservice S { fn ping() -> Int }\n"
        "component C provides s: S {\n  config { n: Idx = 3 }\n"
        "  provide s { fn ping() = 0 }\n}\n",
        # the module-`fn` twin, on the surface the fn-body slice reads
        "type Idx = Int\nfn f(i: Idx, xs: List[Int]) -> Int {\n"
        "  return xs[i]\n}\n",
        # a condition position, where the alias hides a `Bool`
        "type Flag = Bool\nfn f(b: Flag) -> Int {\n  assert b\n  return 0\n}\n",
        # ... and through a declared record's FIELD type
        "type Row = { id: Idx }\ntype Idx = Int\n"
        "fn f(r: Row, xs: List[Int]) -> Int {\n  return xs[r.id]\n}\n",
    ]
    for src in admitted:
        assert _ref(src) == ("", ""), f"the reference refuses this now:\n{src}"
        assert admit(src) == "", src


def test_the_provide_method_layer_reaches_each_position(admit):
    """NON-VACUITY, spelled out: each name family the environment carries draws
    the reference's own sentence, and a body that names NOTHING is untouched."""
    cases = [
        # the method parameter, at the service's declared type
        ("service S { fn put(k: Str) -> Int }\n"
         "component C provides s: S {\n"
         "  provide s { fn put(k) { return k } }\n}\n",
         "T1|`put` returns expects `Int`, got `Str`"),
        # the annotated local
        # a body binding, at the INFER position the reference runs there (an
        # ANNOTATED one is not a checking position in a provide method — the
        # reference records the annotation and compares nothing)
        ("service S { fn put(k: Str) -> Int }\n"
         "component C provides s: S {\n"
         "  provide s { fn put(k) {\n    let n = k + 1\n    return 0\n"
         "  } }\n}\n",
         "T1|operand of string `+` expects `Str`, got `Int`"),
        # the activation local, typed from the operation it binds
        ("type Row = { id: Int }\n"
         "service S { fn get() -> Row\n  fn take(s: Str) -> Int }\n"
         "component C requires s: S {\n"
         "  let r = effect s.get() undo s.get()\n"
         "  let z = effect s.take(r.id) undo s.get()\n}\n",
         "T1|`s.take` argument `s` expects `Str`, got `Int`"),
        # the config default
        ("service S { fn ping() -> Int }\n"
         "component C provides s: S {\n  config { n: Bool = 1 }\n"
         "  provide s { fn ping() = 0 } }\n",
         "T1|config field `n` default expects `Bool`, got `Int`"),
    ]
    for src, expected in cases:
        ref_tag, ref_msg = _ref(src)
        assert f"{ref_tag}|{ref_msg}" == expected, "the reference moved: " + src
        assert admit(src) == expected, src


def test_a_wiring_refusal_outranks_an_earlier_type_one(admit):
    """THE ORDERING CLASS THIS SLICE DOES NOT CLOSE, pinned rather than
    described, so a slice that closes it has to come here and delete it.

    The reference lowers a provide-method body STATEMENT BY STATEMENT and both
    rules fire during that walk — `_check_rebind` on a binding that collides
    with a name already in scope, and `_sweep`'s type oracle on the value — so
    on a body carrying both the EARLIER SOURCE LINE wins. This gate runs the
    wiring walk (G1/G4/A1/G6) over the whole body first and the type layer after
    it, the placement the fn-body statement layer chose, so a wiring refusal is
    reported even when a type refusal stands on an earlier line.

    It is an under-refusal, never a false rejection: both refusals are true of
    the program and the gate names the later one. Closing it is the ordering
    question item 419c owns — interleaving the two walks per statement rather
    than running them in sequence.
    """
    src = ("service S { fn put(k: Str) -> Int }\n"
           "component C provides s: S {\n"
           "  provide s {\n"
           "    fn put(k) {\n"
           "      let w = ~[]\n"          # the TYPE refusal, line 5
           "      let w = 2\n"            # the REBIND, line 6
           "      let z = undeclared\n"   # the G1 that makes the walk refuse
           "    }\n  }\n}\n")
    ref_tag, ref_msg = _ref(src)
    assert (ref_tag, ref_msg) == (
        "T1", "`~` requires an `Int32` operand, got `List[Never]`"), ref_msg
    assert admit(src) == "G6|`w` is already bound in `put`"
    # ... and with the wiring refusal gone the gate reports the reference's own
    # verdict, so the divergence is the ORDERING and not a missing rule.
    clean = src.replace("      let z = undeclared\n", "")
    assert _ref(clean) == (ref_tag, ref_msg)
    assert admit(clean) == f"{ref_tag}|{ref_msg}"


def test_an_undeclared_type_name_is_still_decided(admit):
    """THE OTHER SIDE of the alias launder, so the narrowing is a decision
    rather than a leftover.

    A name the document never DECLARES is not an alias: the reference has no
    type for it either and refuses the document for that. Laundering it as well
    would trade a divergent refusal for a no-objection on a program the
    reference refuses — the bypass direction — so it keeps the reading it has.
    The two sides disagree on WHICH refusal (the reference reaches the undeclared
    type first), which is a message mismatch and not a bypass; both refuse."""
    src = ("fn put(m: Map[Str, Int], k: Str) -> Ma[Str, Int] {\n"
           "  return m.set(k, \"one\")\n}\n")
    ref_tag, ref_msg = _ref(src)
    assert ref_tag == "T1" and ref_msg != ""
    assert admit(src).startswith("T1|"), "an undeclared head must still decide"


def test_a_bare_return_in_a_provide_method_is_not_typed(admit):
    """The component-body twin of the module-`fn` rule (`fb_walk`'s `bare` op):
    a `return` that writes no value is a `return` for a totality question and
    NOT an expression to type.

    The second case is the one the statement reader makes possible. Its
    expression grammar does not stop at the end of a line, so `return` alone,
    followed by a statement that begins with an identifier, would read that next
    statement as this return's operand and hold the body to ITS type — a refusal
    the reference never issues, on a program it admits.

    The reference's own bare-return refusal ("`m` returns `Int` but this
    `return` carries no value") is the totality slice's and is not spelled here;
    leaving it is a no-objection, the direction this gate may take."""
    admitted = [
        # an operation that declares no result: a bare `return` is ordinary
        "service S { fn put(k: Str) }\n"
        "component C provides s: S {\n"
        "  provide s { fn put(k) { return } }\n}\n",
        # ... and the next line is not the return's operand
        "service S { fn put(k: Str) }\n"
        "component C provides s: S {\n"
        "  let store = effect Map.new() undo store.drop()\n"
        "  provide s {\n    fn put(k) {\n      return\n"
        "      store.insert(k, \"v\")\n    }\n  }\n}\n",
    ]
    for src in admitted:
        assert _ref(src) == ("", ""), f"the reference refuses this now:\n{src}"
        assert admit(src) == "", src
    # ... while a return that DOES carry a value is still checked against the
    # service's declared result, so the fence is not a hole.
    typed = ("service S { fn put(k: Str) -> Int }\n"
             "component C provides s: S {\n"
             "  provide s { fn put(k) { return k } }\n}\n")
    assert admit(typed) == "T1|`put` returns expects `Int`, got `Str`"


# ---- issue #1897: `verified` in a provide method, the LINE and the sink -----
#
# The census compares tag and message. These hold the line as well: the method
# refusal is collected per component at the statement's line, as the reference's
# component loop collects it, and the parse-stage one rides alone (line 0 on the
# gate's wire, as every parse refusal does).
_VERIFIED_CORPUS = ROOT / "tests" / "fixtures" / "verified_method_effect"


@pytest.mark.parametrize("stem", ["t1_plain_site_undo", "t1_let_bound"])
def test_verified_method_refusal_carries_the_statement_line(admit_all, stem):
    src = (_VERIFIED_CORPUS / f"{stem}.rvl").read_text(encoding="utf-8")
    ref = _ref_all(src)
    assert ref == [(8, "T1")], ref
    assert admit_all(src) == (
        "8|T1|`verified effect` in a provide-method body is only allowed on a "
        "witnessed effect (issue #1897)")


def test_verified_parse_refusal_rides_alone(admit_all):
    src = (_VERIFIED_CORPUS / "t1_emit.rvl").read_text(encoding="utf-8")
    assert _ref_all(src) == [(7, "T1")]
    assert admit_all(src) == "0|T1|expected `effect` after `verified`, found 'emit'"


def test_verified_method_refusal_is_collected_beside_another_component(admit_all):
    src = '''service W { fn put(k: Str) }
service R { fn get() -> Str }
component C provides w: W {
  let store = effect Map.new() undo store.drop()
  provide w { fn put(k) {
      verified effect store.insert(k, "1") undo store.remove(k)
  } }
}
component D provides r: R {
  provide r { fn get() = db.get() }
}
'''
    assert _ref_all(src) == [(6, "T1"), (10, "G1")]
    # `admit_all` joins rows with a literal backslash-n. Only the tags of the
    # second row are compared: D's arrow-body G1 line is not this rule's.
    rows = [r.split("|", 2) for r in admit_all(src).split("\\n")]
    assert rows[0][:2] == ["6", "T1"], rows
    assert [r[1] for r in rows] == ["T1", "G1"], rows


# ================================================================ issue #3107
#
# Two spellings the reference parser admits and the gate's declaration reader
# used to refuse at a parse stage: a shorthand module `fn` body
# (`fn f(x: Int) -> Int = x + 1`) at `expected { after fn signature`, and a
# `verified fn` at `unexpected declaration`. A gate test could be written in
# neither form, because the parse stopped before every later stage, the match
# totality check included. Both are read now, and the verdict comes from the
# stage the reference reaches.
# ---- issue #3342: a `handoff <key>: Map[K, V]` types the component's one Map --
def _handoff_map_3342(put_ty: str = "Str", state: str | None = "Map[Str, Int]",
                      get_ret: str = "Int", get_body: str = 'm.get("k") ?? 0',
                      extra: str = "",
                      plus_body: str = '(m.get("k") ?? 0) + 1') -> str:
    handoff = f"  handoff k: {state}\n" if state else ""
    return (f"service K {{ emission fn put(v: {put_ty})\n"
            f"  fn get() -> {get_ret}\n  fn plus() -> Int }}\n"
            f"component C provides k: K {{\n{handoff}"
            "  let m = effect Map.new() undo m.drop()\n"
            f"{extra}  provide k {{\n"
            '    fn put(v) { effect m.insert("k", v) undo m.remove("k") }\n'
            f"    fn get() = {get_body}\n"
            f"    fn plus() = {plus_body}\n  }}\n}}\n")

GATE_3107_ADMITTED = [
    ("shorthand", "fn twice(x: Int) -> Int = x * 2\n"),
    ("shorthand_cache_pure", "fn sq(x: Int) -> Int cache pure = x * x\n"),
    ("verified", "verified fn twice(x: Int) -> Int { return x * 2 }\n"),
    ("verified_shorthand", "verified fn twice(x: Int) -> Int = x * 2\n"),
    ("pub_verified", "pub verified fn twice(x: Int) -> Int = x * 2\n"),
    ("verified_after_a_type", "type Row = { id: Int }\n"
                              "verified fn id_of(r: Row) -> Int { return r.id }\n"),
    ("verified_before_an_ordinary_fn",
     "verified fn one() -> Int { return 1 }\n"
     "fn two() -> Int { return 2 }\n"),
]

_HANDOFF_MAP_3342 = [
    ("wrong_value", _handoff_map_3342(), "T1"),
    ("wrong_read", _handoff_map_3342(put_ty="Int", get_ret="Str",
                                     get_body='m.get("k") ?? "none"'), "T1"),
    ("wrong_key", _handoff_map_3342(put_ty="Int", state="Map[Int, Int]",
                                    get_body="m.get(1) ?? 0"), "T1"),
    ("wrong_get_key", _handoff_map_3342(put_ty="Int",
                                        get_body="m.get(1) ?? 0"), "T1"),
    ("activation_insert", _handoff_map_3342(
        put_ty="Int",
        extra='  effect m.insert("seed", "x") undo m.remove("seed")\n'), "T1"),
    ("declared", _handoff_map_3342(put_ty="Int"), ""),
    ("no_handoff", _handoff_map_3342(state=None), ""),
    ("two_maps", _handoff_map_3342(
        extra="  let n = effect Map.new() undo n.drop()\n"), ""),
    # K and V are checked with qualifiers erased, as every other type is
    ("secret_value", _handoff_map_3342(
        put_ty="Secret[Str]", state="Map[Str, Secret[Str]]",
        get_ret="Int", get_body="0", plus_body="1"), ""),
    ("plain_into_secret", _handoff_map_3342(
        put_ty="Int", state="Map[Str, Secret[Str]]",
        get_ret="Opt[Secret[Str]]", get_body='m.get("k")', plus_body="1"), "T1"),
]


@pytest.mark.parametrize("name,src", GATE_3107_ADMITTED,
                         ids=[n for n, _ in GATE_3107_ADMITTED])
def test_the_two_reference_spellings_are_admitted(admit, name, src):
    assert _ref(src) == ("", ""), name
    assert admit(src) == "", name


def test_a_shorthand_fn_body_reaches_the_match_totality_check(admit):
    # The issue's motivating shape: the parse no longer stands where the
    # missing-case verdict belongs.
    src = ("type Color = Red | Green\n"
           "fn pick(c: Color) -> Int = match c { Red => 1 }\n")
    assert _ref(src)[0] == "T1"
    _agree(admit, src)


def test_a_verified_fn_reaches_the_match_totality_check(admit):
    src = ("type Color = Red | Green\n"
           "verified fn pick(c: Color) -> Int {\n"
           "  return match c { Red => 1 }\n}\n")
    assert _ref(src)[0] == "T1"
    _agree(admit, src)


def test_a_shorthand_fn_body_is_checked_at_the_return_position(admit):
    # the desugared `return` is the body's one check position: the reference
    # holds it to the declared return, and the gate must reach the same T1.
    src = 'fn f(x: Int) -> Int = "s"\n'
    assert _ref(src)[0] == "T1"
    _agree(admit, src)


# Issue #2981's gate regression cases (`PROVIDED_VARIANT_CASES_2981` and the
# `event` field case) were written with the long `{ ... }` body because the
# gate's parser refused both spellings above. That pin (#3063's
# `GATE_PARSER_REFUSALS_ISSUE_3107`) is deleted now that both are read, and the
# cases are held to the reference in each spelling they can express:
#   * `verified`: every module `fn` of the long case, marked `verified`.
#   * `shorthand`: every module `fn` whose body is one `return match`, as
#     `= match ...`. `body_annotation`'s `helper` keeps its `{ ... }` body: the
#     `let` with the annotation is the point of the case, and a shorthand body
#     is one expression, so it cannot hold one.
#   * `provide_block` is in neither: its `fn settle(answer) = match ...` is
#     already the shorthand spelling, and the reference's parser refuses
#     `verified` on a `provide` block method (`expected fn, found 'verified'`).
GATE_2981_SHORTHAND: dict[str, str] = {
    "fn_parameter": """fn settle(a: Aggregate[Str]) -> Str = match a {
  Split(d) => "no",
  Inquorate(d) => "no",
}
""",
    "record_field": """type Box = { a: Aggregate[Str] }

fn settle(b: Box) -> Str = match b.a {
  Split(d) => "no",
  Inquorate(d) => "no",
}
""",
    "transparent_alias": """type Agg = Aggregate[Str]

fn settle(a: Agg) -> Str = match a {
  Split(d) => "no",
  Inquorate(d) => "no",
}
""",
    "answer_complete": """fn settle(a: Answer[Str]) -> Str = match a {
  Says(v) => v,
  Abstains => "no",
}
""",
    "bare_head_beside_applied": """fn other(a: Aggregate[Str]) -> Str = match a {
  Agreed(v) => v,
  Split(d) => "no",
  Inquorate(d) => "no",
}

fn settle(a: Aggregate) -> Str = match a {
  Split(d) => "no",
  Inquorate(d) => "no",
}
""",
    "bare_head_alone": """fn settle(a: Aggregate) -> Str = match a {
  Split(d) => "no",
  Inquorate(d) => "no",
}
""",
    "body_annotation": """fn settle(a: Aggregate) -> Str = match a {
  Split(d) => "no",
  Inquorate(d) => "no",
}

fn helper() -> Str {
  let xs: List[Aggregate[Str]] = []
  return "no"
}
""",
    "aggregate_complete": """fn settle(a: Aggregate[Str]) -> Str = match a {
  Agreed(v) => v,
  Split(d) => "no",
  Inquorate(d) => "no",
}
""",
}

GATE_2981_EVENT_FIELD_SHORTHAND = """event Voted(key: id) { id: Str, a: Aggregate[Str] }

fn settle(v: Voted) -> Str = match v.a {
  Split(d) => "no",
  Inquorate(d) => "no",
}
"""


def _verified_2981(src: str) -> str:
    return re.sub(r"^fn ", "verified fn ", src, flags=re.M)


GATE_2981_IN_3107_SPELLINGS = (
    [(f"shorthand-{n}", s) for n, s in GATE_2981_SHORTHAND.items()]
    + [(f"verified-{n}", _verified_2981(s))
       for n, s in PROVIDED_VARIANT_CASES_2981 if n != "provide_block"])


@pytest.mark.parametrize("name,src", GATE_2981_IN_3107_SPELLINGS,
                         ids=[n for n, _ in GATE_2981_IN_3107_SPELLINGS])
def test_provided_variant_exhaustiveness_in_the_3107_spellings(admit, name, src):
    # the spelling is really there, so a case cannot fall back to the long body
    spelled = "verified fn settle(" if name.startswith("verified-") else ") -> Str = match "
    assert spelled in src, name
    _agree(admit, src)


@pytest.mark.parametrize("src", [
    GATE_2981_EVENT_FIELD_SHORTHAND,
    _verified_2981(PROVIDED_VARIANT_EVENT_FIELD_2981),
], ids=["shorthand", "verified"])
def test_provided_variant_event_field_in_the_3107_spellings(admit, src):
    # since #3396 both refuse with the same G4 wire: `_agree` holds.
    _assert_event_field_verdicts_2981(admit, src)


def test_verified_totality_matches_the_reference(admit):
    # `_check_verified_totality` refuses any `verified fn` in a direct or mutual
    # recursion cycle, at the declaration line, with its own sentence and G7.
    # The shorthand spelling rides the SAME graph: its desugared return is what
    # records the edge, so the cycle is seen there too.
    direct = ("verified fn recurse(n: Int) -> Int {\n"
              "  return recurse(n - 1)\n}\n")
    mutual = ("verified fn a(n: Int) -> Int {\n  return b(n)\n}\n"
              "fn b(n: Int) -> Int {\n  return a(n)\n}\n")
    direct_short = "verified fn recurse(n: Int) -> Int = recurse(n - 1)\n"
    mutual_short = ("verified fn a(n: Int) -> Int = b(n)\n"
                    "fn b(n: Int) -> Int = a(n)\n")
    plain = "fn recurse(n: Int) -> Int {\n  return recurse(n - 1)\n}\n"
    # `_fn_call_graph` walks an `assert` and a pattern `let` too, which the
    # statement reader behind `FnD.callees` skips: each of these was admitted
    # by the gate until the edges came from a reader of every statement kind.
    in_assert = ("verified fn f(n: Int) -> Int {\n"
                 "  assert f(n) > 0\n  return 0\n}\n")
    assert_in_if = ("verified fn f(n: Int) -> Int {\n"
                    "  if (n > 0) { assert f(n) > 0 }\n  return 0\n}\n")
    mutual_assert = ("verified fn a(n: Int) -> Int {\n"
                     "  assert b(n) > 0\n  return 0\n}\n"
                     "fn b(n: Int) -> Int { return a(n) }\n")
    pattern_let = ("type P = { a: Int }\n"
                   "verified fn f(n: Int) -> P {\n"
                   "  let { a } = f(n)\n  return { a: a }\n}\n")
    for src in (direct, mutual, direct_short, mutual_short, in_assert,
                assert_in_if, mutual_assert, pattern_let):
        ref_tag, ref_msg = _ref(src)
        assert ref_tag == "G7", (ref_tag, ref_msg)
        assert admit(src) == "G7|" + ref_msg, src
    assert _ref(plain) == ("", "")
    assert admit(plain) == ""


@pytest.mark.parametrize("src", [
    "verified fn f(g: (Int) -> Async[Int]) -> Int { return 1 }\n",
    "pub verified fn f(g: (Int) -> Async[Int]) -> Int = 1\n",
], ids=["verified", "pub_verified_shorthand"])
def test_a_verified_fn_takes_no_async_function_parameter(admit, src):
    # `_validate_declared_types` passes `allow_async_param=not fn.verified`: the
    # one position that admits an async function type is closed to a verified
    # fn, under A1 and the type-wellformedness sentence.
    assert _ref(src)[0] == "A1"
    _agree(admit, src)
    plain = src.replace("pub verified ", "").replace("verified ", "")
    assert _ref(plain) == ("", "")
    assert admit(plain) == ""


# The parse-stage refusals around the two spellings, in the reference's words.
# Like `PARSE_REFUSED_PROGRAMS` they classify as "OUT:" in the oracle and BAD
# in the gate, so only the message is compared. `= emit x` is refused by
# `_lower_pure_expr` rather than the parser, with the same shape.
GATE_3107_SPELLED = [
    ("eq_nothing", "fn f(x: Int) -> Int =\n"),
    ("eq_block", "fn f(x: Int) -> Int = { let y = x\n return y }\n"),
    ("eq_await", "fn f(x: Int) -> Int = await x\n"),
    ("eq_emit", "fn f(x: Int) -> Int = emit x\n"),
    ("eq_nested_emit", "fn f(x: Int) -> Int = 1 + emit x\n"),
    ("cache_unknown_class", "fn f(x: Int) -> Int cache forever = x\n"),
    ("cache_number", "fn f(x: Int) -> Int cache 5 = x\n"),
    ("verified_type", "verified type T = { a: Int }\n"),
    ("verified_alone", "verified\n"),
    ("verified_number", "verified 5\n"),
]


@pytest.mark.parametrize("name,src", GATE_3107_SPELLED,
                         ids=[n for n, _ in GATE_3107_SPELLED])
def test_the_spellings_around_3107_are_refused_in_the_reference_words(
        admit, name, src):
    ref_tag, ref_msg = _ref(src)
    assert ref_tag == "OUT:" + ref_msg, (name, ref_tag)
    assert admit(src) == "BAD|" + ref_msg, name


# Programs the reference ADMITS and the gate refuses, named so the difference
# cannot read as agreement. The convention is `NATIVE_GATE_GAPS` and
# `GENERIC_VARIANT_LOUD_REFUSALS` in tests/test_selfhost_compile.py: each entry
# is pinned to the gate's exact verdict, fails the day either side changes, and
# is DELETED rather than reworded when the gate follows the reference.
#   * `match_arm_recursion`: `_fn_call_graph` does not enter a `match`, so the
#     reference sees no edge there; the gate's edge walk (`calls_in`) does.
#   * `templ_recursion`: the same for an interpolation: `collect_expr` does not
#     enter a template's parts, `calls_in` does.
#   * `optchain_recursion`: the same for a `?.` chain: `collect_expr` does not
#     enter its receiver, `calls_in` does.
#   * `endorse_before_verified`, `verified_before_endorse`: the gate does not
#     read the `endorse[...]` declaration slot in either position.
#   * `endorse_expression_in_verified`: the gate's expression reader cannot read
#     an `endorse[...](...)` expression, so the verified fn's edge set may be
#     short and the totality question is left open, loudly.
#   * `endorse_expression_in_callee`: the same, in a callee of the verified fn:
#     the gate's expression reader cannot read an `endorse[...](...)` expression
#     there either, so the verified fn's edge set may be short.
GATE_3107_LOUD_REFUSALS: dict[str, tuple[str, str]] = {
    "match_arm_recursion": (
        "type C = Red | Green\n"
        "verified fn f(c: C) -> Int = match c { Red => f(Green), Green => 0 }\n",
        "G7|verified fn `f` is not total: it participates in direct or mutual "
        "recursion (verified totality, syntax-2.0 §7)"),
    "templ_recursion": (
        "verified fn f(n: Int) -> Str = `${f(n)}`\n",
        "G7|verified fn `f` is not total: it participates in direct or mutual "
        "recursion (verified totality, syntax-2.0 §7)"),
    "optchain_recursion": (
        "type R = { a: R? }\n"
        "verified fn f(r: R?) -> R? = f(r)?.a\n",
        "G7|verified fn `f` is not total: it participates in direct or mutual "
        "recursion (verified totality, syntax-2.0 §7)"),
    "endorse_before_verified": (
        "endorse[web] verified fn f(n: Int) -> Int = n\n",
        "BAD|expected a top-level declaration, found 'endorse'"),
    "verified_before_endorse": (
        "verified endorse[web] fn f(n: Int) -> Int = n\n",
        "BAD|unexpected declaration"),
    "endorse_expression_in_verified": (
        "verified fn f(n: Int) -> Int {\n"
        "  let s = endorse[web](n, reason = \"ok\")\n  return n\n}\n",
        "UNSUPPORTED|the totality of verified fn `f` is not checked by the "
        "self-host gate: a statement of fn `f` is one its call-graph reader "
        "does not read"),
    "endorse_expression_in_callee": (
        "verified fn f(n: Int) -> Int { return g(n) }\n"
        "fn g(n: Int) -> Int {\n"
        "  let s = endorse[web](n, reason = \"ok\")\n  return n\n}\n",
        "UNSUPPORTED|the totality of verified fn `f` is not checked by the "
        "self-host gate: a statement of fn `g` is one its call-graph reader "
        "does not read"),
}


@pytest.mark.parametrize("name", sorted(GATE_3107_LOUD_REFUSALS))
def test_a_known_3107_loud_refusal_is_still_open(admit, name):
    src, pinned = GATE_3107_LOUD_REFUSALS[name]
    assert _ref(src) == ("", ""), f"{name}: the reference no longer admits it"
    got = admit(src)
    assert got == pinned, (
        f"{name}: recorded as {pinned!r}, now {got!r}. If the gate now admits "
        f"it, DELETE the entry; if the refusal merely changed shape, read it "
        f"before rewriting it.")


_3212_LET_PROGRAMS = [
    ("an Opt value under a Str annotation", "Str", "maybe(u)"),
    ("an Int under a Str annotation", "Str", "5"),
    ("a correct annotation", "Str", "u"),
]


@pytest.mark.parametrize("case", _3212_LET_PROGRAMS,
                         ids=[n for n, _, _ in _3212_LET_PROGRAMS])
def test_an_annotated_provide_method_let_is_checked_as_the_reference_checks_it(
        admit, case):
    """Issue #3212: the reference checks the value of an annotated `let` in a
    provide method against its annotation, so the gate does too, with the
    reference's sentence."""
    _, ann, value = case
    src = (
        "extern pure fn maybe(a: Str) -> Opt[Str] = @py { return None }\n"
        "service Ops { fn go(u: Str) -> Int }\n"
        "component Agent provides ops: Ops {\n"
        "  provide ops {\n"
        "    fn go(u: Str) {\n"
        f"      let s: {ann} = {value}\n"
        "      return 0\n"
        "    }\n"
        "  }\n"
        "}\n")
    _agree(admit, src)
@pytest.mark.parametrize("case", _HANDOFF_MAP_3342,
                         ids=[n for n, _, _ in _HANDOFF_MAP_3342])
def test_handoff_typed_map_agrees_3342(admit, case):
    name, src, tag = case
    assert _ref(src)[0] == tag, f"corpus bug: {name}"
    _agree(admit, src)


# ---------------------------------------------------------------- issue #3439
#
# A type written on an acquisition binding is held to what the acquisition
# makes (`lower._check_effect_annotation`, `ea_verdict` in the gate). Before
# the change the reference refused every annotation at parse while the gate
# typed the binding by it: `: Map` was admitted by the gate and refused by the
# reference, `: Str` drew a gate T1 on `m.drop()`.

def _ea_counter(bind: str) -> str:
    return ("service Counter { fn value() -> Int }\n"
            "component Worker provides counter: Counter {\n"
            f"  {bind}\n"
            "  provide counter { fn value() -> Int { return 0 } }\n"
            "}\n")


_EA_SPAWN = ("service Task { fn go() -> Int }\n"
             "service Sup { fn run() -> Int }\n"
             "component Worker provides task: Task "
             "{ provide task { fn go() { return 0 } } }\n")
_EA_SPAWN_ACT = _EA_SPAWN + (
    "component Supervisor provides sup: Sup {\n"
    "  let wANN = effect spawn Worker with { } undo w.dispose()\n"
    "  provide sup { fn run() { return 0 } }\n"
    "}\n")
_EA_SPAWN_METHOD = _EA_SPAWN + (
    "component Supervisor provides sup: Sup {\n"
    "  provide sup { fn run() { let wANN = effect spawn Worker with { } "
    "undo w.dispose()\n"
    "                           return 0 } }\n"
    "}\n")
_EA_SUBSCRIBE = (
    "service Sink { emission fn write(v: Str) -> Int }\n"
    "component C requires sink: Sink {\n"
    "  let src = effect Stream.source() undo src.close()\n"
    "  let subANN = subscribe src undo sub.close()\n"
    "  every o in sub { emit sink.write(o) }\n"
    "}\n")
_EA_SUBSCRIBE_REQ = (
    "event Ord(key: id) { id: Str, n: Int }\n"
    "service Sink { emission fn write(v: Str) -> Int }\n"
    "component C requires feed: Stream[Ord], other: Stream[Ord], sink: Sink {\n"
    "  let subANN = subscribe HEAD undo sub.close()\n"
    "  every o in sub { emit sink.write(o.id) }\n"
    "}\n")
_EA_CAS = (
    "service Shelf { fn put(k: Str, v: Str) -> Bool }\n"
    "component Store provides sh: Shelf {\n"
    "  let m = effect Map.new() undo m.drop()\n"
    "  provide sh { fn put(k, v) {\n"
    "    let okANN = effect m.insert_if_absent(k, v) undo m.remove(k)\n"
    "    return ok\n"
    "  } }\n"
    "}\n")

_EA_EXTERN = (
    "type Handle = { fd: Int }\n"
    "extern acquire fn open_h(n: Int) -> Handle undo release_h(result) "
    "= @py { return {\"fd\": n} }\n"
    "extern local fn release_h(h: Handle) -> Unit = @py { return None }\n"
    "service Counter { fn value() -> Int }\n"
    "component Worker provides counter: Counter {\n"
    "  let hANN = effect open_h(1) undo release_h(h)\n"
    "  provide counter { fn value() -> Int { return 0 } }\n"
    "}\n")


_EA_REQ = (
    "type S = Str\n"
    "service Kv { fn get(k: Str) -> RET }\n"
    "service Counter { fn value() -> Int }\n"
    "component Worker requires kv: Kv provides counter: Counter {\n"
    "  let rANN = effect kv.get(\"a\") undo kv.get(\"b\")\n"
    "  provide counter { fn value() -> Int { return 0 } }\n"
    "}\n")


def _ea(template: str, ann: str) -> str:
    return template.replace("ANN", ann)


_EA = "EFFECT_ANNOTATION"
_EFFECT_ANNOTATION_3439 = [
    ("map family", _ea_counter("let m: Map = effect Map.new() undo m.drop()"), ""),
    ("pool family",
     _ea_counter('let p: Pool = effect Pool.open("db", 4) undo p.close()'), ""),
    ("wrong family", _ea_counter("let m: Str = effect Map.new() undo m.drop()"), _EA),
    ("another host family",
     _ea_counter('let p: Job = effect Pool.open("db", 4) undo p.close()'), _EA),
    ("type arguments on a host map",
     _ea_counter("let m: Map[Str, Int] = effect Map.new() undo m.drop()"), _EA),
    ("the block form",
     _ea_counter("let m: Str = effect {\n    let n = 1\n    Map.new()\n"
                 "  } undo m.drop()"), _EA),
    ("spawn names the component", _ea(_EA_SPAWN_ACT, ": Worker"), ""),
    ("spawn wrong family", _ea(_EA_SPAWN_ACT, ": Task"), _EA),
    ("spawn with type arguments", _ea(_EA_SPAWN_ACT, ": Worker[Int]"), _EA),
    ("method spawn names the component", _ea(_EA_SPAWN_METHOD, ": Worker"), ""),
    ("method spawn wrong family", _ea(_EA_SPAWN_METHOD, ": Task"), _EA),
    ("subscription as a stream", _ea(_EA_SUBSCRIBE, ": Stream"), ""),
    ("subscription as its internal family", _ea(_EA_SUBSCRIBE, ": Subscription"),
     _EA),
    ("subscription with an unknown element",
     _ea(_EA_SUBSCRIBE, ": Stream[Str, Active]"), _EA),
    ("required stream, its element",
     _ea(_EA_SUBSCRIBE_REQ, ": Stream[Ord, Active]").replace("HEAD", "feed.take(5)"), ""),
    ("required stream through filter, its element",
     _ea(_EA_SUBSCRIBE_REQ, ": Stream[Ord, Active]")
     .replace("HEAD", "feed.filter(o => o.n > 1)"), ""),
    ("required stream, written without spaces",
     _ea(_EA_SUBSCRIBE_REQ, ": Stream[Ord,Active]").replace("HEAD", "feed.take(5)"), ""),
    ("required stream, another element",
     _ea(_EA_SUBSCRIBE_REQ, ": Stream[Str, Active]").replace("HEAD", "feed.take(5)"), _EA),
    ("required stream, no state index",
     _ea(_EA_SUBSCRIBE_REQ, ": Stream[Ord]").replace("HEAD", "feed.take(5)"), _EA),
    ("required stream, internal family",
     _ea(_EA_SUBSCRIBE_REQ, ": Subscription").replace("HEAD", "feed.take(5)"), _EA),
    ("required stream through map, element unknown",
     _ea(_EA_SUBSCRIBE_REQ, ": Stream[Ord, Active]").replace("HEAD", "feed.map(o => o.id)"),
     _EA),
    ("compare-and-set result", _ea(_EA_CAS, ": Bool"), ""),
    ("compare-and-set wrong result", _ea(_EA_CAS, ": Int"), _EA),
    ("an extern's declared return", _ea(_EA_EXTERN, ": Handle"), ""),
    ("not an extern's declared return", _ea(_EA_EXTERN, ": Str"), _EA),
    # the reference compares the annotation with its aliases erased
    ("an alias of an extern's return",
     "type H = Handle\n" + _ea(_EA_EXTERN, ": H"), ""),
    ("an alias of a requirement's return",
     _ea(_EA_REQ, ": S").replace("RET", "Str"), ""),
    ("a requirement returning an alias",
     _ea(_EA_REQ, ": Str").replace("RET", "S"), ""),
    ("a requirement returning an alias, another type",
     _ea(_EA_REQ, ": Int").replace("RET", "S"), _EA),
    # the family is the call's head, whatever the verb
    ("a job started with a verb off its surface",
     _ea_counter('let j: Job = effect Job.start("x") undo j.run("y")'), ""),
]


@pytest.mark.parametrize("case", _EFFECT_ANNOTATION_3439,
                         ids=[n for n, _, _ in _EFFECT_ANNOTATION_3439])
def test_effect_annotation_agrees_3439(admit, case):
    name, src, tag = case
    assert _ref(src)[0] == tag, f"corpus bug: {name}"
    _agree(admit, src)


# ---------------------------------------------------------------- issue #3406
#
# Two parse-stage gaps between the gate and the reference. A spec scan over a
# whole service (or provide block) named the spec refusal even when the reference
# stopped earlier on an unrelated parse error; and every `extern local` was
# refused, though the reference admits one.

def _same_parse_refusal(admit, src: str) -> None:
    """The reference refuses at parse (a code-less error) and the gate answers
    BAD with the same sentence."""
    ref_tag, ref_msg = _ref(src)
    assert ref_tag.startswith("OUT:"), ref_tag
    assert admit(src) == "BAD|" + ref_msg


_SPEC_SVC_OK = ("service Ops {\n  fn a(x: Int) -> Int\n"
                "  fn f(x: Int) -> Int ensures result == x\n}\n")
_SPEC_SVC_UNTYPED = ("service Ops {\n  fn a(x Int) -> Int\n"
                     "  fn f(x: Int) -> Int ensures result == x\n}\n")
_SPEC_SVC_BAD_RET = ("service Ops {\n  fn a(x: Int) ->\n"
                     "  fn f(x: Int) -> Int ensures result == x\n}\n")
_SPEC_PROV = ("service Ops { fn m(x: Int) -> Int }\n"
              "component C provides ops: Ops { provide ops {\n"
              "{first}\n"
              "  fn m(x: Int) -> Int ensures result == x { return x }\n"
              "} }\n")


def test_a_service_spec_is_named_only_when_no_earlier_operation_is_malformed(admit):
    """The spec message is the reference's FIRST refusal only when every
    operation before the one carrying `ensures` parses. An earlier operation
    with an untyped parameter or a broken return type stops the reference there,
    so the gate must not name the spec; it still refuses the program."""
    spec = "a spec (`ensures`) is only supported on a top-level `fn`, not on a service operation"
    ref_tag, ref_msg = _ref(_SPEC_SVC_OK)
    assert ref_msg == spec, ref_msg
    _same_parse_refusal(admit, _SPEC_SVC_OK)
    _same_parse_refusal(
        admit, "service Ops {\n  fn f(x: Int) -> Int ensures result == x\n}\n")
    for src in (_SPEC_SVC_UNTYPED, _SPEC_SVC_BAD_RET):
        ref_msg = _ref(src)[1]
        assert ref_msg and ref_msg != spec, ref_msg
        got = admit(src)
        assert got.startswith("BAD|"), got
        assert spec not in got, got


def test_a_provided_method_spec_is_named_only_when_no_earlier_method_is_malformed(admit):
    spec = "a spec (`ensures`) is only supported on a top-level `fn`, not on a provided method"
    ok = _SPEC_PROV.replace("{first}", "  fn m(x: Int) -> Int { return x }")
    untyped = _SPEC_PROV.replace("{first}", "  fn m(x) { return x }")
    bad = _SPEC_PROV.replace("{first}", "  fn m(x: ) -> Int { return x }")
    for src in (ok, untyped):
        assert _ref(src)[1] == spec
        _same_parse_refusal(admit, src)
    ref_msg = _ref(bad)[1]
    assert ref_msg and ref_msg != spec, ref_msg
    got = admit(bad)
    assert got.startswith("BAD|") and spec not in got, got


_LOCAL = 'extern local fn record(p: Str) -> Unit = @py { return None }\n'
_LOCAL_SETTLED = ('extern pure fn settled() -> Unit = @py { return None }\n')
_LOCAL_JOURNAL = ('service Journal { fn append(n: Str) -> Unit }\n'
                  'component W provides j: Journal {\n'
                  '  provide j { fn append(n) = record("r") }\n}\n')

_LOCAL_ADMITTED = [
    ("a local extern alone", _LOCAL),
    ("an async local extern",
     'extern local async fn record(p: Str) -> Unit = @py { return None }\n'),
    ("an async local extern called from a fn",
     'extern local async fn record(p: Str) -> Unit = @py { return None }\n'
     "fn go(x: Str) -> Unit { return record(x) }\n"),
    ("a fn calling it", _LOCAL + "fn go(x: Str) -> Unit { return record(x) }\n"),
    ("a provide method calling it", _LOCAL + _LOCAL_JOURNAL),
    ("a cached pure fn that does not reach it",
     _LOCAL + "fn go(x: Str) -> Int cache pure { return 1 }\n"),
    ("`local` as an ordinary name",
     "fn local(x: Int) -> Int { return x }\n"
     "fn g() -> Int { let local = 1\n return local }\n"),
]


@pytest.mark.parametrize("name,src", _LOCAL_ADMITTED,
                         ids=[n for n, _ in _LOCAL_ADMITTED])
def test_an_extern_local_is_admitted_as_the_reference_admits_it(admit, name, src):
    assert _ref(src) == ("", ""), name
    assert admit(src) == "", name


_LOCAL_REFUSED = [
    ("undo", _LOCAL_SETTLED
     + 'extern local fn record(p: Str) -> Unit undo settled()'
       ' = @py { return None }\n'),
    ("compensate", _LOCAL_SETTLED
     + 'extern local fn record(p: Str) -> Unit compensate settled()'
       ' = @py { return None }\n'),
    ("an effect of its plain call with no undo",
     _LOCAL + "service Journal { fn append(n: Str) -> Int }\n"
     "component W provides j: Journal {\n"
     '  provide j { fn append(n) { effect record("r")\n return 1 } }\n}\n'),
    ("a cached pure fn reaching an async one",
     'extern local async fn record(p: Str) -> Unit = @py { return None }\n'
     "fn go(x: Str) -> Unit cache pure { return record(x) }\n"),
    ("an undo-less effect of an async one",
     'extern local async fn record(p: Str) -> Unit = @py { return None }\n'
     "service Journal { fn append(n: Str) -> Int }\n"
     "component W provides j: Journal {\n"
     '  provide j { fn append(n) { effect record("r")\n return 1 } }\n}\n'),
    ("a call with the wrong argument type",
     _LOCAL + "fn go() -> Unit { return record(1) }\n"),
    ("a call whose result is read as an Int",
     _LOCAL + 'fn go() -> Int { return record("x") }\n'),
    ("a cached pure fn reaching it as a value",
     _LOCAL + "fn go(x: Str) -> Int cache pure { let f = record\n return 1 }\n"),
    ("a cached pure fn reaching it directly",
     _LOCAL + "fn go(x: Str) -> Unit cache pure { record(x) }\n"),
    ("a cached pure fn reaching it through a helper",
     _LOCAL + "fn g(x: Str) -> Unit { record(x) }\n"
     "fn go(x: Str) -> Unit cache pure { g(x) }\n"),
]


@pytest.mark.parametrize("name,src", _LOCAL_REFUSED,
                         ids=[n for n, _ in _LOCAL_REFUSED])
def test_an_extern_local_refusal_agrees_with_the_reference(admit, name, src):
    assert _ref(src)[0] != "", name
    _agree(admit, src)


def test_a_spec_on_a_local_extern_is_named_as_on_any_extern(admit):
    _same_parse_refusal(admit, "extern local fn record(p: Str) -> Unit ensures true\n")


@pytest.mark.parametrize("tail", [
    "-> Unit requires approval",
    "-> Unit cache pure",
])
def test_a_local_extern_header_clause_the_reference_refuses_stays_refused(admit, tail):
    src = f"extern local fn record(p: Str) {tail} = @py {{ return None }}\n"
    assert _ref(src)[0] != ""
    assert admit(src) != ""


@pytest.mark.parametrize("modifier", ["deferred", "idempotent", "[fs]"])
def test_a_local_extern_with_a_modifier_the_reference_refuses_stays_refused(admit, modifier):
    """The reference refuses `deferred`, `idempotent` and a capability scope on
    a `local` extern. The gate does not judge those blocks, so it keeps refusing
    the declaration at the parse rather than admit what the reference refuses."""
    sep = "" if modifier.startswith("[") else " "
    src = (f"extern local{sep}{modifier} fn record(p: Str) -> Unit"
           " = @py { return None }\n")
    assert _ref(src)[0] != ""
    assert admit(src) != ""


def test_a_reach_that_omits_the_scope_is_a_known_open_gate_gap(admit):
    """Issue #3613 (the reference's #2971, PR #3329): a `reaches [...]` clause
    that omits the extern's own declared `emission[X]`/`witnessed[X]` scope
    narrows the declaration against itself — the unsound direction — and the
    reference refuses it with `cap_order.covers_set` naming the omitted scope.
    The gate now runs the same fold (`cap_covers_set`) and spells the same
    sentence, so this formerly open gate gap agrees; the covering spellings
    (`reaches [fs, net]`, `reaches [*]`, no clause at all) stay admitted on both
    sides."""
    refused = [
        'extern emission[fs] fn w(p: Str) -> Int reaches [net] = @py { return 1 }\n',
        'extern witnessed[fs] fn s(p: Str) -> Int reaches [net] = @py { return 1 }\n',
        'extern emission[fs] fn w(p: Str) -> Int reaches [] = @py { return 1 }\n',
    ]
    for src in refused:
        assert _ref(src)[0] == "G4", src
        _agree(admit, src)
    admitted = [
        'extern emission[fs] fn w(p: Str) -> Int reaches [fs, net] = @py { return 1 }\n',
        'extern emission[fs] fn w(p: Str) -> Int reaches [*] = @py { return 1 }\n',
        'extern emission[fs] fn w(p: Str) -> Int = @py { return 1 }\n',
    ]
    for src in admitted:
        assert _ref(src) == ("", ""), src
        _agree(admit, src)
