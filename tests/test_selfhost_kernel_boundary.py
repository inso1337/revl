"""selfhost/kernel_boundary.rvl against src/revl/kernel_boundary.py (issue #84,
wave 2).

The self-host file is compiled by the reference, emitted through the python
backend and run; every function it ports is asked the same question as the
reference and must give the same answer, refusals included.

Inputs:

* the enumerations themselves, compared field by field;
* a pool of capabilities in and around the two reserved namespaces (members,
  unenumerated tokens, near-miss spellings, parameterized members, the
  unnameable `*`, derived `svc:` elements), folded as every subset of up to
  two elements and as seeded larger sets, under both profiles and several
  undeclared sets;
* the calls the reference compiler itself makes while compiling programs that
  reach each kernel and evaluator member, recorded and replayed;
* `model_reach` records in every shape the reference reads: undeclared,
  missing keys, another component, unreadable spellings;
* the tracked-file listing over this checkout and over damaged listings.

A fold element crosses as its token and canonical spelling, which is all the
reference's folds read of a `Cap`. Reading a stored spelling
(`cap_order.parse_stored_cap`) stays with the capability order, so the adapter
below makes that one call and hands the port its result.

The negative corpus is every input the reference refuses: each one must be
refused by the port with the same member, guarantee code and element, and no
input the reference refuses may come back empty.
"""

from __future__ import annotations

import hashlib
import itertools
import random
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import cap_order  # noqa: E402
from revl import kernel_boundary as ref  # noqa: E402
from revl.admit_profile import AdmissionProfile  # noqa: E402
from revl.compiler import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402

import test_selfhost_compile as compile_oracle  # noqa: E402


@pytest.fixture(scope="module")
def native() -> dict:
    return compile_oracle._exec_selfhost("selfhost/kernel_boundary.rvl")


# ------------------------------------------------------------------ adapters

def elem(cap) -> dict:
    """A `Cap` as the port reads it: its token and canonical spelling."""
    return {"token": cap.token, "text": cap.to_str()}


def elems(caps) -> list:
    return [elem(c) for c in caps]


def member(m) -> dict:
    return {"token": m.token, "guarantee": m.guarantee, "paths": list(m.paths),
            "why": m.why}


def hits(pairs) -> list:
    return [{"member": member(m), "element": elem(c)} for m, c in pairs]


def stored(text: str) -> dict:
    """`cap_order.parse_stored_cap`, the one call that stays with the order."""
    try:
        cap = cap_order.parse_stored_cap(text)
    except cap_order.CapError:
        return {"ok": False, "token": "", "text": ""}
    return {"ok": True, "token": cap.token, "text": cap.to_str()}


def reach_rows(manifest) -> list:
    """`manifest["model_reach"]` as typed records, one per reference row."""
    out = []
    for row in (manifest or {}).get("model_reach") or []:
        name = row.get("component")
        out.append({
            "named": isinstance(name, str),
            "comp": name if isinstance(name, str) else "",
            "reach_declared": bool(row.get("reach_declared", False)),
            "effective": [stored(t) for t in row.get("effective") or []],
        })
    return out


# ------------------------------------------------------------------ the pool

def _cap(text: str):
    return cap_order.parse_stored_cap(text)


KERNEL_TOKENS = [c.token for c in ref.KERNEL_CAPS]
EVALUATOR_TOKENS = [c.token for c in ref.EVALUATOR_CAPS]

POOL = [_cap(t) for t in KERNEL_TOKENS + EVALUATOR_TOKENS] + [
    cap_order.Cap("*", ()),
    _cap("kernel"), _cap("kernel.not_enumerated"), _cap("kernel.taint.deeper"),
    _cap("kernel."), _cap("kernelx"), _cap("kernel_x.taint"), _cap("Kernel.taint"),
    _cap("xkernel.taint"), _cap("kerne"), _cap("k"),
    _cap("evaluator"), _cap("evaluator.something_new"), _cap("evaluators.reward"),
    _cap("Evaluator.reward"), _cap("evaluator.reward.deeper"),
    _cap('kernel.taint(path="/x")'), _cap('kernel.retention(host="h")'),
    _cap('kernel.admission(path="/a/b",host="h")'),
    _cap('kernel.not_enumerated(path="/x")'),
    _cap('evaluator.reward(path="/x")'), _cap('evaluator.zzz(host="h")'),
    _cap("kernel.gate(calls=3)"), _cap("kernel.census(host=config.where)"),
    _cap("svc:Kv"), _cap("svc:Boundary"), _cap("svc:kernel"), _cap("svc:kernel.taint"),
    _cap("key:fs"), _cap("kv.write"), _cap("fs.read"),
    _cap('fs.write(path="/tmp")'), _cap('fs.write(path="/tmp/a")'),
    _cap('network.call(host="a.example.test")'),
]

UNDECLARED_SETS = [
    (), ("svc:Kv",), ("svc:Kv", "svc:Boundary", "svc:kernel"), ("svc:Other",),
    ("kernel.taint",), ("kv.write", "evaluator.reward"), ("*",),
]


def _effective_sets() -> list:
    out = [[]]
    out += [[c] for c in POOL]
    out += [list(pair) for pair in itertools.permutations(POOL, 2)][::3]
    rng = random.Random(544)
    for _ in range(400):
        out.append(rng.sample(POOL, rng.randint(3, 12)))
    out.append(list(POOL))
    out.append(list(reversed(POOL)))
    return out


EFFECTIVE_SETS = _effective_sets()


# ------------------------------------------------------------ the enumerations

class TestEnumerationOracle:
    def test_namespaces(self, native):
        assert native["kernel_namespace"]() == ref.KERNEL_NAMESPACE
        assert native["evaluator_namespace"]() == ref.EVALUATOR_NAMESPACE

    def test_evaluator_rows(self, native):
        assert native["evaluator_rows"]() == [
            {"path": path, "refusals": list(refusals)}
            for path, refusals in ref._EVALUATOR]
        assert native["evaluator_paths"]() == list(ref.EVALUATOR_PATHS)
        assert native["kernel_paths"]() == list(ref.KERNEL_PATHS)

    @pytest.mark.parametrize("name", [
        "kernel", "authority", "held_out", "", "kernal", "Kernel", "held-out",
        "kernel ", "authority,kernel", "*"])
    def test_evaluator_fence(self, native, name):
        assert native["evaluator_fence"](name) == list(ref.evaluator_fence(name))

    def test_held_sets(self, native):
        assert native["kernel_caps"]() == [member(c) for c in ref.KERNEL_CAPS]
        assert native["evaluator_caps"]() == [member(c) for c in ref.EVALUATOR_CAPS]
        assert native["retention"]() == member(ref.RETENTION)
        assert native["kernel_held"]() == elems(ref.kernel_held())
        assert native["evaluator_held"]() == elems(ref.evaluator_held())
        assert native["star"]() == elem(cap_order.Cap("*", ()))

    def test_membership_and_namespace(self, native):
        tokens = sorted({c.token for c in POOL} | {
            "", ".", "kernel..", " kernel", "kernel ", "evaluator.", "KERNEL",
            "kernel\n.taint", "kern\u00e9l.taint", "\u212aernel.taint"})
        diffs = []
        for token in tokens:
            if native["is_kernel_token"](token) != ref.is_kernel_token(token):
                diffs.append(("is_kernel_token", token))
            if native["is_evaluator_token"](token) != ref.is_evaluator_token(token):
                diffs.append(("is_evaluator_token", token))
            if native["kernel_has"](token) != (token in ref.BY_TOKEN):
                diffs.append(("kernel_has", token))
            if native["evaluator_has"](token) != (token in ref.EVALUATOR_BY_TOKEN):
                diffs.append(("evaluator_has", token))
        assert diffs == []


# ------------------------------------------------------------------ the folds

class TestFoldOracle:
    def test_tokens_disjoint_is_the_order_s_own_rule(self, native):
        diffs = [(a.to_str(), b.to_str())
                 for a in POOL for b in POOL
                 if native["tokens_disjoint"](a.token, b.token)
                 != cap_order.disjoint(a, b)]
        assert diffs == []

    def test_is_undeclared(self, native):
        diffs = [(c.to_str(), undeclared)
                 for c in POOL for undeclared in UNDECLARED_SETS
                 if native["is_undeclared"](elem(c), list(undeclared))
                 != ref._undeclared(c, undeclared)]
        assert diffs == []

    def test_sorted_elems(self, native):
        for effective in EFFECTIVE_SETS[::5]:
            want = sorted(effective, key=lambda c: c.to_str())
            assert native["sorted_elems"](elems(effective)) == elems(want)

    def test_offending(self, native):
        checked = refused = 0
        for effective in EFFECTIVE_SETS:
            given = elems(effective)
            for untrusted in (True, False):
                for undeclared in UNDECLARED_SETS:
                    want = ref.offending(
                        effective, undeclared_reaches_kernel=untrusted,
                        undeclared=undeclared)
                    got = native["offending"](given, untrusted, list(undeclared))
                    assert got == hits(want), (
                        [c.to_str() for c in effective], untrusted, undeclared)
                    checked += 1
                    refused += bool(want)
        assert checked == len(EFFECTIVE_SETS) * 2 * len(UNDECLARED_SETS)
        assert refused > 1000 and checked - refused > 1000

    def test_unenumerated(self, native):
        refused = 0
        for effective in EFFECTIVE_SETS:
            want = ref.unenumerated(effective)
            assert native["unenumerated"](elems(effective)) == elems(want)
            refused += bool(want)
        assert refused > 100

    def test_evaluator_offending(self, native):
        refused = 0
        for effective in EFFECTIVE_SETS:
            want = ref.evaluator_offending(effective)
            assert native["evaluator_offending"](elems(effective)) == hits(want)
            refused += bool(want)
        assert refused > 100

    def test_unenumerated_evaluator(self, native):
        refused = 0
        for effective in EFFECTIVE_SETS:
            want = ref.unenumerated_evaluator(effective)
            assert native["unenumerated_evaluator"](elems(effective)) == elems(want)
            refused += bool(want)
        assert refused > 100


# ------------------------------------------------------------ the negative corpus

#: (effective, untrusted, undeclared, the guarantee codes the refusal cites).
#: Every row is refused by the reference; the port must refuse it the same way.
NEGATIVE = [
    (["kernel.admission"], False, (), ["G8"]),
    (["kernel.attest"], False, (), ["G8"]),
    (["kernel.taint"], False, (), ["G9"]),
    (["kernel.retention"], False, (), ["G-RETAIN"]),
    (["kernel.gate"], False, (), ["G8"]),
    (["kernel.census"], False, (), ["G8"]),
    (["kernel.formal"], False, (), ["G8"]),
    (["kernel.taint", "kernel.retention", "kv.write"], True, (), ["G9", "G-RETAIN"]),
    (['kernel.retention(host="h")'], False, (), ["G-RETAIN"]),
    (["*"], True, (), ["G8", "G8", "G9", "G-RETAIN", "G8", "G8", "G8"]),
    (["kv.write", "*"], True, (), ["G8", "G8", "G9", "G-RETAIN", "G8", "G8", "G8"]),
    (["svc:Kv"], True, ("svc:Kv",), ["G8", "G8", "G9", "G-RETAIN", "G8", "G8", "G8"]),
    (["svc:Kv", "kernel.taint"], False, ("svc:Kv",), ["G9"]),
]

#: Elements the unenumerated scans refuse (G8 in the reference's caller).
NEGATIVE_STRAY = ["kernel", "kernel.not_enumerated", "kernel.taint.deeper",
                  'kernel.not_enumerated(path="/x")', "kernel."]
NEGATIVE_STRAY_EVALUATOR = ["evaluator", "evaluator.something_new",
                            "evaluator.reward.deeper", 'evaluator.zzz(host="h")']


class TestNegativeCorpus:
    @pytest.mark.parametrize("texts,untrusted,undeclared,codes", NEGATIVE)
    def test_a_refused_fold_is_refused_with_the_same_code(
            self, native, texts, untrusted, undeclared, codes):
        effective = [cap_order.Cap("*", ()) if t == "*" else _cap(t) for t in texts]
        want = ref.offending(effective, undeclared_reaches_kernel=untrusted,
                             undeclared=undeclared)
        assert [m.guarantee for m, _ in want] == codes
        got = native["offending"](elems(effective), untrusted, list(undeclared))
        assert [h["member"]["guarantee"] for h in got] == codes
        assert got == hits(want)

    @pytest.mark.parametrize("token", EVALUATOR_TOKENS)
    def test_a_declared_evaluator_reach_is_refused(self, native, token):
        effective = [_cap("kv.write"), _cap(token)]
        want = ref.evaluator_offending(effective)
        assert [m.token for m, _ in want] == [token]
        got = native["evaluator_offending"](elems(effective))
        assert [h["member"]["guarantee"] for h in got] == ["G8"]
        assert got == hits(want)

    @pytest.mark.parametrize("text", NEGATIVE_STRAY)
    def test_an_unenumerated_kernel_claim_is_refused(self, native, text):
        effective = [_cap("kv.write"), _cap(text)]
        assert [c.to_str() for c in ref.unenumerated(effective)] == [text]
        assert native["unenumerated"](elems(effective)) == [elem(_cap(text))]

    @pytest.mark.parametrize("text", NEGATIVE_STRAY_EVALUATOR)
    def test_an_unenumerated_evaluator_claim_is_refused(self, native, text):
        effective = [_cap("kv.write"), _cap(text)]
        assert [c.to_str() for c in ref.unenumerated_evaluator(effective)] == [text]
        assert native["unenumerated_evaluator"](elems(effective)) == [elem(_cap(text))]

    def test_nothing_the_reference_refuses_is_admitted(self, native):
        """One verdict per input and per check: refused or not. Equality of the
        full answers is asserted above; this states the direction that matters
        on its own, so a narrowing of those assertions cannot hide it."""
        admitted = []
        for effective in EFFECTIVE_SETS:
            given = elems(effective)
            for untrusted in (True, False):
                for undeclared in UNDECLARED_SETS:
                    if ref.offending(effective, undeclared_reaches_kernel=untrusted,
                                     undeclared=undeclared) \
                            and not native["offending"](given, untrusted,
                                                        list(undeclared)):
                        admitted.append(("offending", given, untrusted, undeclared))
            for name in ("unenumerated", "evaluator_offending",
                         "unenumerated_evaluator"):
                if getattr(ref, name)(effective) and not native[name](given):
                    admitted.append((name, given))
        assert admitted == []


# ------------------------------------------------------- the compiler's own calls

_TASK = "service Task { emission fn go() -> Int }\n"


def _reaching(emission: str) -> str:
    """A component that crosses one boundary declared `emission`."""
    return _TASK + f"""
service Boundary {{
  {emission} fn cross(row: Str) -> Int
}}

component Candidate requires b: Boundary provides task: Task {{
  provide task {{
    fn go() {{
      emit b.cross("x")
      return 0
    }}
  }}
}}
"""


PROGRAMS = {token: _reaching(f"emission[{token}]") for token in
            KERNEL_TOKENS + EVALUATOR_TOKENS + [
                "kernel.not_enumerated", "evaluator.something_new", "kv.write"]}
PROGRAMS["bare emission"] = _reaching("emission")


class TestCompilerCalls:
    def test_the_reference_s_own_calls_replay_through_the_port(
            self, native, monkeypatch):
        calls = []

        def spy(name):
            real = getattr(ref, name)

            def wrapped(*args, **kwargs):
                result = real(*args, **kwargs)
                calls.append((name, args, kwargs, result))
                return result
            return wrapped

        for name in ("offending", "unenumerated", "evaluator_offending",
                     "unenumerated_evaluator", "effective_from_model_reach"):
            monkeypatch.setattr(ref, name, spy(name))

        refusals = {}
        for label, source in PROGRAMS.items():
            for side, profile in (
                    ("trusted", None),
                    ("untrusted", AdmissionProfile.untrusted_author(
                        {"Boundary", "Task"}))):
                try:
                    if profile is None:
                        compile_source(source, "candidate.rvl")
                    else:
                        compile_source(source, "candidate.rvl", profile=profile)
                except RevlError as error:
                    refusals[(label, side)] = error.code
        monkeypatch.undo()

        # every member program is refused on both sides, under its own code
        for cap in ref.KERNEL_CAPS:
            assert refusals[(cap.token, "trusted")] == cap.guarantee
            assert refusals[(cap.token, "untrusted")] == cap.guarantee
        for token in EVALUATOR_TOKENS + ["kernel.not_enumerated",
                                         "evaluator.something_new"]:
            assert refusals[(token, "trusted")] == "G8"
        assert ("kv.write", "trusted") not in refusals
        assert ("kv.write", "untrusted") not in refusals
        assert ("bare emission", "trusted") not in refusals
        assert refusals[("bare emission", "untrusted")] == "G8"

        seen = {name: 0 for name in ("offending", "unenumerated",
                                     "evaluator_offending",
                                     "unenumerated_evaluator",
                                     "effective_from_model_reach")}
        refused = 0
        for name, args, kwargs, result in calls:
            seen[name] += 1
            if name == "effective_from_model_reach":
                component, manifest = args
                assert native[name](component, reach_rows(manifest)) == elems(result)
                continue
            effective = list(args[0])
            given = elems(effective)
            if name == "offending":
                got = native[name](given, kwargs["undeclared_reaches_kernel"],
                                   sorted(kwargs["undeclared"]))
                assert got == hits(result)
            elif name == "evaluator_offending":
                assert native[name](given) == hits(result)
            else:
                assert native[name](given) == elems(result)
            refused += bool(result)
        assert all(count > 0 for count in seen.values()), seen
        assert refused >= len(KERNEL_TOKENS) * 2 + len(EVALUATOR_TOKENS)


# ------------------------------------------------------------------ model reach

def _row(**overrides) -> dict:
    row = {"component": "Candidate", "action": "classify", "origin": "public",
           "role": "planner", "residence": "off_device", "holds": ["kv.write"],
           "reaches": ["kv.write"], "effective": ["kv.write"], "attenuated": [],
           "reach_declared": True}
    row.update(overrides)
    return row


def _without(row: dict, key: str) -> dict:
    return {k: v for k, v in row.items() if k != key}


STORED_TEXTS = [
    "kv.write", "kernel.taint", 'kernel.taint(path="/x")', "evaluator.reward",
    'fs.write(path="/tmp",host="h")', "fs.write(calls=3)", "fs.write(nope=1)",
    'fs.write(custom="v")', "fs.write(path=config.root)", "fs.write(host=host)",
    "*", "kernel", "svc:Kv",
    # unreadable: each one is a CapError in the reference
    "", "fs.write(", "fs.write(path)", 'fs.write(path="/a"', "fs.write(path=1.5)",
    '*(path="/x")', 'fs.write(path="/a",path="/b")', "(x=1)", "fs.write(calls=-)",
    'fs.write(calls=1,requests=2)', "fs.write(path=@)",
]

MANIFESTS = [
    None, {}, {"model_reach": None}, {"model_reach": []},
    {"model_reach": [_row()]},
    {"model_reach": [_row(reach_declared=False, reaches=[], effective=[])]},
    {"model_reach": [_row(reach_declared=False)]},
    {"model_reach": [_without(_row(), "reach_declared")]},
    {"model_reach": [_row(reach_declared=None)]},
    {"model_reach": [_row(reach_declared=0)]},
    {"model_reach": [_row(reach_declared=1)]},
    {"model_reach": [_row(reach_declared="")]},
    {"model_reach": [_row(reach_declared="false")]},
    {"model_reach": [_row(component="Other", reach_declared=False)]},
    {"model_reach": [_without(_row(reach_declared=False), "component")]},
    {"model_reach": [_row(component=None, reach_declared=False)]},
    {"model_reach": [_row(component="", reach_declared=False)]},
    {"model_reach": [_row(component="candidate", reach_declared=False)]},
    {"model_reach": [_without(_row(), "effective")]},
    {"model_reach": [_row(effective=None)]},
    {"model_reach": [_row(effective=[])]},
    {"model_reach": [_row(effective=STORED_TEXTS)]},
    {"model_reach": [_row(effective=[t]) for t in STORED_TEXTS]},
    {"model_reach": [
        _row(effective=["kv.write", "kernel.taint"]),
        _row(component="Other", effective=["kernel.gate"]),
        _row(reach_declared=False, effective=["kv.write"]),
        _row(effective=["fs.write(", "evaluator.reward"])]},
]


class TestModelReachOracle:
    def test_stored_texts_cover_both_readings(self):
        read = [stored(t)["ok"] for t in STORED_TEXTS]
        assert read.count(True) >= 10 and read.count(False) >= 10

    @pytest.mark.parametrize("component", ["Candidate", "Other", "", "candidate"])
    def test_effective_from_model_reach(self, native, component):
        stars = 0
        for manifest in MANIFESTS:
            want = ref.effective_from_model_reach(component, manifest)
            got = native["effective_from_model_reach"](component, reach_rows(manifest))
            assert got == elems(want), manifest
            stars += sum(1 for c in want if c.token == "*")
        if component == "Candidate":
            assert stars >= 20

    def test_an_unread_or_undeclared_reach_is_refused_downstream(self, native):
        """The refusal path end to end: a record the reference turns into `*`
        is refused by the kernel fold for an untrusted candidate, on both
        sides of the port."""
        refused = 0
        for manifest in MANIFESTS:
            want = ref.effective_from_model_reach("Candidate", manifest)
            if not any(c.token == "*" for c in want):
                continue
            got = native["effective_from_model_reach"]("Candidate",
                                                       reach_rows(manifest))
            ref_hits = ref.offending(want, undeclared_reaches_kernel=True)
            assert len(ref_hits) == len(ref.KERNEL_CAPS)
            assert native["offending"](got, True, []) == hits(ref_hits)
            refused += 1
        assert refused >= 8


# ------------------------------------------------------------ the protocol digest

def _ls_files(root, paths):
    return subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", *paths],
                          capture_output=True, timeout=120)


def _reference_files(root, paths):
    """The reference's listing, or its refusal as (exception name, text)."""
    try:
        return ref._evaluator_files(root, paths), None
    except (RuntimeError, FileNotFoundError) as error:
        return None, (type(error).__name__, str(error))


def _port_files(native, root, paths):
    proc = _ls_files(root, paths)
    return native["evaluator_files"](
        str(root), list(paths), proc.returncode,
        proc.stdout.decode("utf-8", "surrogateescape"),
        proc.stderr.decode("utf-8", "replace"))


def _staged(tmp_path, files: dict) -> Path:
    root = tmp_path / "checkout"
    root.mkdir()
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    commit = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(commit + ["commit", "-q", "-m", "stage", "--no-verify"],
                   check=True)
    return root


STAGED = {
    "formal/a.lean": b"theorem a\n",
    "formal/deep/b.lean": b"",
    "formal2/c.lean": b"near miss of a prefix\n",
    "tools/score.py": b"x = 1\n",
    "tools/score.py.bak": b"\xff\xfe not utf-8 \x00 bytes\n",
    "src/caf\u00e9/\U0001f600.txt": "non-ascii path\n".encode("utf-8"),
    "src/z.txt": b"z",
}

PATH_LISTS = [
    ("formal",), ("formal/",), ("formal//",), ("formal", "tools/score.py"),
    ("tools/score.py", "formal"), ("src",), ("src/caf\u00e9",),
    ("formal/a.lean", "formal/deep"),
    # refused: each names no tracked file
    ("form",), ("formal", "tools/score"), ("tools/score.py/",), ("missing.py",),
    ("formal", "formal3"), ("FORMAL",), ("formal/deep/b.lean/x",), ("",),
    # refused on the segment boundary: a listed file starts with the path's
    # characters and is neither the path nor under it
    ("tools/score.py", "tools/score"), ("formal2", "form"),
]


class TestProtocolDigestOracle:
    def test_an_empty_path_list_is_refused(self, native):
        with pytest.raises(ValueError) as excinfo:
            ref.protocol_digest(ROOT, ())
        got = native["protocol_paths"]([])
        assert (got["ok"], got["kind"], got["message"], got["files"]) == (
            False, "ValueError", str(excinfo.value), [])
        got = native["protocol_paths"](list(ref.EVALUATOR_PATHS))
        assert (got["ok"], got["kind"], got["message"]) == (True, "", "")

    @pytest.mark.parametrize("paths", PATH_LISTS)
    def test_staged_listing(self, native, tmp_path, paths):
        root = _staged(tmp_path, STAGED)
        want, refusal = _reference_files(root, paths)
        got = _port_files(native, root, paths)
        if refusal is None:
            assert (got["ok"], got["kind"], got["message"]) == (True, "", "")
            assert got["files"] == want
        else:
            assert (got["ok"], got["kind"], got["message"], got["files"]) == (
                False, refusal[0], refusal[1], [])

    def test_staged_listing_refuses_what_the_reference_refuses(self, native, tmp_path):
        root = _staged(tmp_path, STAGED)
        verdicts = [(_reference_files(root, paths)[1] is None,
                     _port_files(native, root, paths)["ok"]) for paths in PATH_LISTS]
        assert [a for a, _ in verdicts] == [b for _, b in verdicts]
        assert [a for a, _ in verdicts].count(False) == 10

    def test_this_checkout_s_evaluator_listing(self, native):
        for paths in (ref.EVALUATOR_PATHS, ref.KERNEL_PATHS,
                      ref.evaluator_fence("authority"),
                      ref.evaluator_fence("held_out"),
                      ref.EVALUATOR_PATHS + ("tools/not_an_evaluator.py",)):
            want, refusal = _reference_files(ROOT, paths)
            got = _port_files(native, ROOT, paths)
            if refusal is None:
                assert got["ok"] and got["files"] == want
            else:
                assert (got["ok"], got["kind"], got["message"]) == (
                    False, refusal[0], refusal[1])

    def test_a_failed_listing_is_refused(self, native, tmp_path):
        outside = tmp_path / "not-a-checkout"
        outside.mkdir()
        want, refusal = _reference_files(outside, ("formal",))
        assert want is None and refusal[0] == "RuntimeError"
        got = _port_files(native, outside, ("formal",))
        assert (got["ok"], got["kind"], got["message"], got["files"]) == (
            False, "RuntimeError", refusal[1], [])

    @pytest.mark.parametrize("returncode", [-9, -15, -1, 1, 128, 255])
    def test_a_listing_that_did_not_exit_zero_is_refused(
            self, native, monkeypatch, returncode):
        """Any non-zero exit refuses, whatever was printed. A listing ended by
        a signal has a negative code and can leave a complete-looking stdout."""
        stdout = b"formal/a.lean\0formal/deep/b.lean\0"
        stderr = b" terminated \n"
        ended = subprocess.CompletedProcess(["git"], returncode, stdout, stderr)
        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: ended)
        want, refusal = _reference_files("/r", ("formal",))
        monkeypatch.undo()
        assert want is None and refusal[0] == "RuntimeError"
        got = native["evaluator_files"]("/r", ["formal"], returncode,
                                        stdout.decode("utf-8"),
                                        stderr.decode("utf-8"))
        assert (got["ok"], got["kind"], got["message"], got["files"]) == (
            False, "RuntimeError", refusal[1], [])

    def test_the_same_listing_is_read_when_it_exits_zero(self, native, monkeypatch):
        stdout = b"formal/a.lean\0formal/deep/b.lean\0"
        ended = subprocess.CompletedProcess(["git"], 0, stdout, b" terminated \n")
        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: ended)
        want, refusal = _reference_files("/r", ("formal",))
        monkeypatch.undo()
        assert refusal is None
        got = native["evaluator_files"]("/r", ["formal"], 0, stdout.decode("utf-8"),
                                        " terminated \n")
        assert (got["ok"], got["files"]) == (True, want)

    @pytest.mark.parametrize("stderr", [
        "", "fatal: x", "  fatal: x \n", "\n\t fatal\u00a0", "\u2003wide\u3000",
        "\x1c\x1d\x1e\x1ffs\x85", "\ufeffbom kept\u200b", "inner  space kept",
        " \n ", "\u2028\u2029para\u205f\u202f\u1680"])
    def test_failed_listing_text(self, native, stderr):
        got = native["evaluator_files"]("/r", ["formal"], 1, "", stderr)
        assert got["message"] == (
            "protocol_digest: git ls-files failed in /r: " + stderr.strip())
        assert native["py_strip"](stderr) == stderr.strip()

    @pytest.mark.skipif(unicodedata.unidata_version != "15.0.0",
                        reason="the whitespace set is pinned to Unicode 15.0")
    def test_py_space_is_str_isspace(self, native):
        diffs = [hex(cp) for cp in range(0x110000)
                 if native["py_space"](cp) != chr(cp).isspace()]
        assert diffs == []

    def test_digest_over_the_port_s_listing_and_frames(self, native, tmp_path):
        """The digest rebuilt from the port's listing and frames, with only
        the file reads and the sha256 on the host, equals the reference's."""
        root = _staged(tmp_path, STAGED)
        for paths in (("formal",), ("formal", "tools/score.py", "src"),
                      ("tools/score.py.bak",), ("src/caf\u00e9",)):
            listing = _port_files(native, root, paths)
            assert listing["ok"]
            hasher = hashlib.sha256()
            for rel in listing["files"]:
                data = (root / rel).read_bytes()
                frame = native["digest_frame"](rel, len(data))
                hasher.update(frame.encode("utf-8", "surrogateescape"))
                hasher.update(data)
            assert native["digest_label"](hasher.hexdigest()) == \
                ref.protocol_digest(root, paths)
