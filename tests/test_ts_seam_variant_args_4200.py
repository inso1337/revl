"""A variant argument from a ts component reaches its provider as a variant
(issue #4200).

WHAT WAS WRONG. The wire form of a variant or a `Result` is
`{"$kind", "$value"}` (docs/interop-bridge.md, "Canonical value encoding").
`bridge.ts` encoded a reply that way and an argument not: it sent this tier's
own `{kind, value}` object. A py provider took it for a record, so `match` ran
its wildcard arm and the call answered a wrong value with no error. rust and go
providers failed the call.

WHAT HAPPENS NOW. `encodeAs` encodes each argument by its declared parameter
type, as `decodeAs` decodes one. The type decides and not the shape, so a record
whose fields are named `kind` and `value` still crosses as a record. The codec
is pinned in backends/typescript/tests/seam_variant.test.ts; these run real
placements, two processes and a UDS seam. With `REVL_REQUIRE_TIERS` naming a
tier, a missing runtime FAILS instead of skipping.

NOT HERE, because the provider fails for a py consumer too, which has always
sent the documented form: a java provider (its real runner does not decode a
variant argument, its stub runner cannot compile a variant `match`), and on go a
variant inside a record, an `Opt` of a variant and a `Result`.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: the program of the issue, unchanged
ISSUE = """
type Acc = Pro(Int) | Sta
service S { fn del(a: Acc) -> Int }
service Ops { fn send(k: Int) -> Int }
component P provides s: S {
  provide s { fn del(a) { return match a { Pro(v) => v, _ => 0 - 1 } } }
}
component C requires s: S provides ops: Ops {
  provide ops { fn send(k) { return s.del(Pro(k)) } }
}
"""

APP = """
type Acc = Pro(Int) | Sta
type Deep = Wrap(Acc) | Flat(Str)
type Tag = { kind: Str, value: Int }
type Holder = { acc: Acc, tag: Tag }
fn num(a: Acc) -> Int { return match a { Pro(v) => v, Sta => 0 - 2 } }
service S {
  fn one(a: Acc) -> Int
  fn deep(d: Deep) -> Int
  fn held(h: Holder) -> Int
  fn listed(xs: List[Acc]) -> Int
  fn tagged(t: Tag) -> Str
}
component P provides s: S {
  provide s {
    fn one(a) { return num(a) }
    fn deep(d) { return match d { Wrap(a) => num(a), Flat(t) => 0 - 3 } }
    fn held(h) { return num(h.acc) + h.tag.value }
    fn listed(xs) { return num(xs[0]) + num(xs[1]) }
    fn tagged(t) { return t.kind }
  }
}
service Ops {
  fn payload(k: Int) -> Int
  fn nullary(k: Int) -> Int
  fn nested(k: Int) -> Int
  fn flat(k: Int) -> Int
  fn held(k: Int) -> Int
  fn listed(k: Int) -> Int
  fn tagged(k: Int) -> Str
}
component C requires s: S provides ops: Ops {
  provide ops {
    fn payload(k) { return s.one(Pro(k)) }
    fn nullary(k) { return s.one(Sta) }
    fn nested(k) { return s.deep(Wrap(Pro(k))) }
    fn flat(k) { return s.deep(Flat("x")) }
    fn held(k) { return s.held({ acc: Pro(k), tag: { kind: "Sta", value: 10 } }) }
    fn listed(k) { return s.listed([Sta, Pro(k)]) }
    fn tagged(k) { return s.tagged({ kind: "Pro", value: k }) }
  }
}
"""

#: probe -> the answer
EXPECTED = {
    "ops.payload(3)": "3",
    "ops.payload(9007199254740993)": "9007199254740993",
    "ops.nullary(3)": "-2",
    "ops.nested(3)": "3",
    "ops.flat(3)": "-3",
    "ops.held(3)": "13",
    "ops.listed(3)": "1",
    "ops.tagged(3)": "Pro",
}

OPT_APP = """
type Acc = Pro(Int) | Sta
type Maybe = { acc: Opt[Acc] }
fn num(a: Acc) -> Int { return match a { Pro(v) => v, Sta => 0 - 2 } }
fn optnum(o: Opt[Acc]) -> Int { return match o { Some(a) => num(a), None => 0 - 4 } }
service S {
  fn opted(o: Opt[Acc]) -> Int
  fn maybe(m: Maybe) -> Int
}
component P provides s: S {
  provide s {
    fn opted(o) { return optnum(o) }
    fn maybe(m) { return optnum(m.acc) }
  }
}
service Ops {
  fn some(k: Int) -> Int
  fn nullary(k: Int) -> Int
  fn none(k: Int) -> Int
  fn fieldsome(k: Int) -> Int
  fn fieldnone(k: Int) -> Int
}
component C requires s: S provides ops: Ops {
  provide ops {
    fn some(k) { return s.opted(Some(Pro(k))) }
    fn nullary(k) { return s.opted(Some(Sta)) }
    fn none(k) { return s.opted(None) }
    fn fieldsome(k) { return s.maybe({ acc: Some(Pro(k)) }) }
    fn fieldnone(k) { return s.maybe({ acc: None }) }
  }
}
"""

OPT_EXPECTED = {
    "ops.some(3)": "3",
    "ops.nullary(3)": "-2",
    "ops.none(3)": "-4",
    "ops.fieldsome(3)": "3",
    "ops.fieldnone(3)": "-4",
}

RESULT_APP = """
type Acc = Pro(Int) | Sta
fn num(a: Acc) -> Int { return match a { Pro(v) => v, Sta => 0 - 2 } }
fn resnum(r: Result[Acc, Str]) -> Int { return match r { Ok(a) => num(a), Err(e) => 0 - 5 } }
service S { fn res(r: Result[Acc, Str]) -> Int }
component P provides s: S {
  provide s { fn res(r) { return resnum(r) } }
}
service Ops {
  fn ok(k: Int) -> Int
  fn oknullary(k: Int) -> Int
  fn err(k: Int) -> Int
}
component C requires s: S provides ops: Ops {
  provide ops {
    fn ok(k) { return s.res(Ok(Pro(k))) }
    fn oknullary(k) { return s.res(Ok(Sta)) }
    fn err(k) { return s.res(Err("refused")) }
  }
}
"""

RESULT_EXPECTED = {"ops.ok(3)": "3", "ops.oknullary(3)": "-2", "ops.err(3)": "-5"}

_REQUIRED = {t.strip() for t in os.environ.get("REVL_REQUIRE_TIERS", "").split(",") if t.strip()}


def _need(tier: str, reason: str | None) -> None:
    if reason is None:
        return
    if tier in _REQUIRED:
        pytest.fail(f"REVL_REQUIRE_TIERS names {tier}, but {reason}")
    pytest.skip(reason)


def _need_provider(tier: str) -> None:
    reason = None
    if shutil.which("node") is None:
        reason = "node is not on PATH"
    elif not (ROOT / "backends" / "typescript" / "node_modules" / "cordis").is_dir():
        reason = "cordis-ts is not installed (cd backends/typescript && npm ci)"
    _need("ts", reason)
    if tier == "py":
        _need("py", None if importlib.util.find_spec("cordis") is not None
              else "the cordis-py runtime is not installed (sh backends/python/setup.sh)")
    if tier in ("rust", "go"):
        tool = {"rust": "cargo", "go": "go"}[tier]
        _need(tier, None if shutil.which(tool) else f"{tool} is not on PATH")


def _run(tmp_path: Path, app: str, provider: str, probes,
         consumer: str = "ts") -> tuple[dict[str, str], str]:
    (tmp_path / "app.rvl").write_text(app, encoding="utf-8")
    listed = ", ".join(f'"{p}"' for p in probes)
    (tmp_path / "app.toml").write_text(
        f'[processes.prov]\nbackend = "{provider}"\ncomponents = ["P"]\n\n'
        f'[processes.cons]\nbackend = "{consumer}"\ncomponents = ["C"]\n'
        f"probe = [{listed}]\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "revl", "run", "app.rvl", "--placement", "app.toml",
         "--once"], capture_output=True, text=True, timeout=600, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    text = proc.stdout + proc.stderr
    out = {}
    for line in text.splitlines():
        m = re.match(r"^\[\w+\] probe\s*\|\s*(.+?)\s*\|\s*(.*)$", line)
        if m:
            value = m.group(2)
            out[m.group(1)] = (value[3:] if value.startswith("=> ") else value).strip("'\"")
    return out, text


#: a qualifier stays in a field's or a payload's declared type; an extern builds
#: the value, so nothing but the bridge converts it
QUALIFIED_APP = """
type Acc = Pro(Int) | Sta
type Kept = { o: Untrusted[Opt[Acc]], u: Secret[Acc] }
type Hid = Hide(Secret[Acc]) | Open
extern pure fn mk(k: Int) -> Kept
  = @py { return {"o": None, "u": Pro(k)} }
  = @ts { return { o: undefined, u: { kind: "Pro", value: k } } as any }
extern pure fn hid(k: Int) -> Hid
  = @py { return Hide(Pro(k)) }
  = @ts { return { kind: "Hide", value: { kind: "Pro", value: k } } as any }
fn yes(n: Int) -> Int { if (n == 3) { return 1 } else { return 0 - 1 } }
service S {
  fn o(a: Kept) -> Int
  fn u(a: Kept) -> Int
  fn h(a: Hid) -> Int
}
service Ops {
  fn o(k: Int) -> Int
  fn u(k: Int) -> Int
  fn h(k: Int) -> Int
}
component P provides s: S {
  provide s {
    fn o(a) { return match a.o { Some(v) => 0 - 1, None => 1 } }
    fn u(a) { return match a.u { Pro(v) => yes(v), Sta => 0 - 1 } }
    fn h(a) { return match a { Hide(x) => match x { Pro(v) => yes(v), Sta => 0 - 1 }, Open => 0 - 1 } }
  }
}
component C requires s: S provides ops: Ops {
  provide ops {
    fn o(k) { return s.o(mk(k)) }
    fn u(k) { return s.u(mk(k)) }
    fn h(k) { return s.h(hid(k)) }
  }
}
"""

QUALIFIED_EXPECTED = {"ops.o(3)": "1", "ops.u(3)": "1", "ops.h(3)": "1"}


PROVIDERS = ["py", "ts", "rust", "go"]
#: go fails these for every consumer tier (see the module docstring)
GO_UNSERVED = {"ops.held(3)"}
NOT_GO = [p for p in PROVIDERS if p != "go"]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_issue_program_answers_the_payload(tmp_path, provider):
    _need_provider(provider)
    out, text = _run(tmp_path, ISSUE, provider, ["ops.send(3)"])
    assert out == {"ops.send(3)": "3"}, text[-3000:]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_variant_argument_crosses_in_every_position(tmp_path, provider):
    _need_provider(provider)
    want = {p: v for p, v in EXPECTED.items() if provider != "go" or p not in GO_UNSERVED}
    out, text = _run(tmp_path, APP, provider, want)
    assert out == want, text[-3000:]


@pytest.mark.parametrize("provider", NOT_GO)
def test_an_opt_of_a_variant_crosses(tmp_path, provider):
    _need_provider(provider)
    out, text = _run(tmp_path, OPT_APP, provider, OPT_EXPECTED)
    assert out == OPT_EXPECTED, text[-3000:]


@pytest.mark.parametrize("provider", NOT_GO)
def test_a_result_argument_crosses(tmp_path, provider):
    _need_provider(provider)
    out, text = _run(tmp_path, RESULT_APP, provider, RESULT_EXPECTED)
    assert out == RESULT_EXPECTED, text[-3000:]


@pytest.mark.parametrize("provider, consumer", [("py", "ts"), ("ts", "ts"), ("ts", "py")])
def test_a_variant_under_a_qualifier_crosses(tmp_path, provider, consumer):
    """`Secret[Acc]`, `Untrusted[Opt[Acc]]`: encoded and decoded as the base type."""
    _need_provider("py" if "py" in (provider, consumer) else provider)
    out, text = _run(tmp_path, QUALIFIED_APP, provider, QUALIFIED_EXPECTED, consumer)
    assert out == QUALIFIED_EXPECTED, text[-3000:]
