"""Issue #3838: a provide method may bind the `Result` of a witnessed write.

A `witnessed` extern returns `Result[W, E]`: why the write failed, or the
witness its declared inverse replays. In a provide-method body the call was
admitted only as a statement, so the method could not tell its caller whether
the write happened. The bound form (`let r = effect write(name, text)`) is now
admitted there: the bind names the checked `Result`, and the declared inverse
is registered on `Ok` only, into the activation frame's accumulator, as the
statement form does.

The two failures this must not open are a `Result` that reaches the caller
with no inverse registered behind an `Ok`, and an inverse registered behind an
`Err`. Both are held here at the emitted text and against the live runtime.
"""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
_BACKEND = ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from revl.compiler import compile_files, compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "effect_statement_rules"

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the registration is proven against a live cordis-py composition; "
           "install it with `sh backends/python/setup.sh`",
)

_DECLS = """
type E = { code: Str }
extern pure fn unput(k: Str) -> Unit = @py { return } = @ts { return }
extern witnessed[store] fn put_w(k: Str) -> Result[Str, E] undo unput(result)
  = @py { return Ok(k) }
  = @ts { return { kind: "Ok", value: k } }
"""


def _program(service: str, body: str, setup: str = "", decls: str = "") -> str:
    return (f"{_DECLS}{decls}\nservice W {{ {service} }}\n"
            f"component C provides w: W {{\n{setup}"
            f"  provide w {{ fn put(k) {{\n{body}\n  }} }}\n}}\n")


BOUND = _program("emission fn put(k: Str) -> Result[Str, E]",
                 "      let r = effect put_w(k)\n      return r")


def _fixture(name: str) -> dict:
    path = FIXTURES / name
    return compile_source(path.read_text(encoding="utf-8"), name)


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as info:
        compile_source(src, "bound_3838.rvl")
    return info.value


def _method_steps(ir: dict) -> list:
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("step") in ("effect", "let-effect"):
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for component in ir["components"]:
        for item in component["body"]:
            if "methods" in item:
                walk(item["methods"])
    return found


# ---------------------------------------------------------------------------
# the bound form is admitted, as the statement form's step plus a bind
# ---------------------------------------------------------------------------

def test_bound_witnessed_call_lowers_to_a_bound_step_with_no_site_undo():
    (step,) = _method_steps(_fixture("ok_witnessed_let_effect_in_method.rvl"))
    assert step["step"] == "let-effect"
    assert step["bind"] == "r"
    assert step["acquire"]["kind"] == "fn"
    assert step["acquire"]["name"] == "put_w"
    # the accumulator owns the inverse: the step carries none of its own
    assert "undo" not in step


def test_bound_witnessed_call_in_an_if_arm_can_be_matched():
    (step,) = _method_steps(_fixture("ok_witnessed_let_effect_in_method_if.rvl"))
    assert step["step"] == "let-effect" and "undo" not in step


def test_the_stdlib_write_can_be_bound_and_returned():
    path = str(ROOT / "store_3838.rvl")
    ir = compile_files([path], sources={path: FS_STORE})
    (step,) = _method_steps(ir)
    assert step["acquire"]["name"] == "write" and step["bind"] == "r"
    externs = {e["name"]: e for e in ir["externs"]}
    assert externs["write"]["class"] == "witnessed"


def test_the_bind_is_the_externs_declared_result():
    # a checked value: returning it where the service promises something else
    # is the ordinary return refusal, at the declared `Result`
    err = _refusal(_program("emission fn put(k: Str) -> Bool",
                            "      let r = effect put_w(k)\n      return r"))
    assert err.code == "T1"
    assert "expects `Bool`, got `Result[Str, E]`" in err.message


# ---------------------------------------------------------------------------
# nothing else is admitted with it
# ---------------------------------------------------------------------------

def test_a_non_witnessed_acquire_is_still_refused():
    path = FIXTURES / "g4_acquire_let_effect_in_method.rvl"
    with pytest.raises(RevlError) as info:
        compile_source(path.read_text(encoding="utf-8"), path.name)
    err = info.value
    assert err.code == "G4"
    assert err.message == \
        "only `spawn` may be acquired inside a provide-method body"
    # the hint names what may be bound there, the witnessed call included
    assert "`witnessed`" in err.hint
    assert "let r = effect write(name, text)" in err.hint


def test_a_site_undo_on_the_bound_form_is_refused():
    err = _refusal(_program(
        "emission fn put(k: Str) -> Result[Str, E]",
        "      let r = effect put_w(k) undo unput(k)\n      return r"))
    assert err.code == "G4"
    assert err.message == \
        "witnessed extern `put_w` cannot declare a site `undo`"


def test_the_service_operation_must_still_be_declared_emission():
    err = _refusal(_program("fn put(k: Str) -> Result[Str, E]",
                            "      let r = effect put_w(k)\n      return r"))
    assert err.code == "G4"
    assert "`W.put` is declared plain" in err.message


def test_a_resource_argument_is_still_refused_in_the_bound_form():
    decls = """
type Conn = opaque
extern pure fn close_c(c: Conn) -> Unit = @py { return }
extern acquire fn open_c() -> Conn undo close_c(result) = @py { return object() }
extern witnessed[store] fn put_c(c: Conn, k: Str) -> Result[Str, E]
  undo unput(result) = @py { return Ok(k) }
"""
    err = _refusal(_program(
        "emission fn put(k: Str) -> Result[Str, E]",
        "      let r = effect put_c(conn, k)\n      return r",
        setup="  let conn = effect open_c() undo close_c(conn)\n",
        decls=decls))
    assert err.code == "G7"
    assert "cannot be passed to a witnessed effect's argument list" in err.message


# Refusals the lift sits behind. They hold before and after it; they are here
# so a later widening of the lift cannot move them unnoticed.
_KEPT = {
    "loop": (
        "emission fn put(k: Str) -> Bool",
        "      for (x of [k]) {\n        let r = effect put_w(x)\n      }\n"
        "      return true",
        "not allowed inside a provide-method `while`/`for` body"),
    "verified": (
        "emission fn put(k: Str) -> Result[Str, E]",
        "      let r = verified effect put_w(k)\n      return r",
        "`verified effect` in a provide-method body is only allowed on a "
        "witnessed effect"),
    "nested": (
        "emission fn put(k: Str) -> Result[Str, E]",
        "      let r = effect put_w(match put_w(k) { Ok(v) => v, Err(_) => k })\n"
        "      return r",
        "witnessed extern `put_w` cannot be called in a value position"),
}


@pytest.mark.parametrize("case", sorted(_KEPT))
def test_refusals_around_the_bound_form_are_kept(case):
    service, body, expected = _KEPT[case]
    assert expected in _refusal(_program(service, body)).message


# ---------------------------------------------------------------------------
# the #3515 hints name the bound form
# ---------------------------------------------------------------------------

_ACQUIRE_RESULT = """
extern pure fn settled() -> Unit = @py { return } = @ts { return }
extern acquire fn remove_file(name: Str) -> Result[Bool, Str] undo settled()
  = @py { return Ok(True) }
  = @ts { return { kind: "Ok", value: true } }
"""

_UNDO_PARAMS = """
extern acquire fn put_text(name: Str, text: Str) -> Unit undo settled()
  = @py { return None } = @ts { return }
extern pure fn settled() -> Unit = @py { return } = @ts { return }
extern acquire fn remove_file(name: Str, before: Str) -> Unit undo put_text(name, before)
  = @py { return None } = @ts { return }
"""


@pytest.mark.parametrize("src", [_ACQUIRE_RESULT, _UNDO_PARAMS],
                         ids=["acquire-result", "undo-params"])
def test_the_witnessed_hints_name_the_bound_form(src):
    err = _refusal(src)
    assert err.code == "G4"
    assert "`witnessed`" in err.hint
    assert "let r = effect write(name, text)" in err.hint
    assert "provide method" in err.hint


# ---------------------------------------------------------------------------
# what each tier renders: the registration sits behind `Ok` and before the bind
# ---------------------------------------------------------------------------

def _load(backend: str):
    spec = importlib.util.spec_from_file_location(
        f"revl_3838_{backend}_emit", ROOT / "backends" / backend / "emit.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / "backends" / backend))
    spec.loader.exec_module(module)
    return module


def _lines_between(text: str, first: str, last: str) -> list:
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if first in line)
    end = next(i for i in range(start, len(lines)) if last in lines[i])
    return lines[start:end + 1]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def test_python_registers_behind_ok_and_before_the_bind():
    text = _load("python").emit(compile_source(BOUND, "bound_3838.rvl"))
    call, guard, register, bind = _lines_between(
        text, "= put_w(k)", "r = _revl_wit")
    assert "isinstance(" in guard and ", Ok)" in guard
    assert "_revl_frame.transactional_method(" in register
    assert "unput(result)" in register
    # the registration is INSIDE the `Ok` guard; the bind is after it, at the
    # call's own level, so it is reached on `Err` with nothing registered
    assert _indent(register) > _indent(guard) == _indent(call) == _indent(bind)


def test_typescript_registers_behind_ok_and_before_the_bind():
    text = _load("typescript").emit(compile_source(BOUND, "bound_3838.rvl"))
    block = _lines_between(text, "= put_w(", "const r = $revl_wit")
    call, guard, register, close, bind = block
    assert ".kind === 'Ok'" in guard
    assert "transactionalMethod(" in register and "unput(result)" in register
    assert close.strip() == "}"
    assert _indent(register) > _indent(guard) == _indent(call) == _indent(bind)


@pytest.mark.parametrize("backend", ["go", "rust", "wasm"])
def test_a_tier_that_cannot_register_refuses_to_emit(backend):
    # no tier renders the bound form as a plain call: the three that do not
    # carry a method-time transactional bind refuse the step outright
    module = _load(backend)
    with pytest.raises(Exception) as info:
        module.emit(compile_source(_TIERS, "bound_3838.rvl"))
    assert type(info.value).__name__ == "EmitError"
    said = str(info.value)
    # the refusal names the form and where it does render, and does not say
    # the statement form, which this tier renders, is out of reach
    assert "a witnessed effect bound to a name in a provide method" in said
    assert "`let r = effect put_w(...)`" in said
    assert "the py, ts and java tiers render it" in said
    assert "renders the statement form (`effect put_w(...)`)" in said
    assert "method-time effects are not lowerable" not in said


@pytest.mark.parametrize("backend", ["go", "rust"])
def test_a_tier_that_refuses_the_bind_renders_the_statement_form(backend):
    # the control for the refusal's last clause. The wasm tier's statement
    # form needs `@wasm` bodies over Int cells, and is pinned where those
    # live (backends/wasm/test_provide_method_witnessed.py)
    module = _load(backend)
    source = _TIERS.replace(
        "-> Result[Str, E] }\ncomponent", "-> Bool }\ncomponent").replace(
        "      let r = effect put_w(k)\n      return r\n",
        "      effect put_w(k)\n      return true\n")
    assert "let r" not in source and "-> Bool }" in source
    assert module.emit(compile_source(source, "stmt_3838.rvl"))


_TIERS = """
type E = { code: Str }
extern pure fn unput(k: Str) -> Unit
  = @py { return } = @ts { return } = @rs { } = @go { }
extern witnessed[store] fn put_w(k: Str) -> Result[Str, E] undo unput(result)
  = @py { return Ok(k) }
  = @ts { return { kind: "Ok", value: k } }
  = @rs { Ok(k) }
  = @go { return RevlOk(k) }

service W { emission fn put(k: Str) -> Result[Str, E] }
component C provides w: W {
  provide w { fn put(k) {
      let r = effect put_w(k)
      return r
  } }
}
"""


# ---------------------------------------------------------------------------
# the bind carries the call's taint: a secret or untrusted witness stays one
# ---------------------------------------------------------------------------

# `lease` is the witnessed extern; `lease_e` is the same declaration as an
# ordinary emission, whose `let` the taint walk has always judged.
_TAINT = """
type E = { code: Str }
extern pure fn unlease(s: Secret[Str]) -> Unit = @py { return }
extern witnessed[store] fn lease(k: Str) -> Result[Secret[Str], E]
  undo unlease(result) = @py { return Ok(k) }
extern emission[store] fn lease_e(k: Str) -> Result[Secret[Str], E]
  = @py { return Ok(k) }
extern emission fn log(line: Str) -> Unit = @py { return }
extern pure fn unpull(s: Str) -> Unit = @py { return }
extern witnessed[web] fn pull(u: Str) -> Result[Untrusted[Str], E]
  undo unpull(result) = @py { return Ok(u) }
extern emission[web] fn pull_e(u: Str) -> Result[Untrusted[Str], E]
  = @py { return Ok(u) }
extern emission[shell] fn run(cmd: Trusted[Str]) -> Int = @py { return 0 }
"""

# name -> (the operation's declared return, the method body after the bind)
_TAINT_USES = {
    "returned": ("Result[Str, E]", "return r"),
    "matched to a Bool": (
        "Bool", "return match r { Ok(_) => true, Err(_) => false }"),
    "logged": (
        "Bool",
        'emit log(match r { Ok(v) => v, Err(_) => "none" })\n'
        "      return true"),
    "left unread": ("Bool", "return true"),
}


def _tainted(call: str, returns: str, use: str) -> str:
    return (f"{_TAINT}\nservice W {{ emission fn get(k: Str) -> {returns} }}\n"
            "component C provides w: W {\n"
            "  provide w { fn get(k) {\n"
            f"      let r = {call}\n      {use}\n"
            "  } }\n}\n")


def _verdict(src: str):
    try:
        compile_source(src, "taint_3838.rvl")
    except RevlError as err:
        return (err.code, err.category, err.line)
    return None


def test_a_secret_witness_bound_in_a_method_does_not_cross_the_return():
    err = _refusal(_tainted("effect lease(k)", *_TAINT_USES["returned"]))
    assert (err.code, err.category) == ("G-SECRET-FLOW", "taint-secret-flow")
    assert "a provide-method return across the service / MCP bridge" in str(err)


def test_a_secret_witness_bound_in_a_method_does_not_reach_a_log():
    err = _refusal(_tainted("effect lease(k)", *_TAINT_USES["logged"]))
    assert (err.code, err.category) == ("G-SECRET-FLOW", "taint-secret-flow")
    assert "argument 1 of `log`" in str(err)


def test_an_untrusted_witness_bound_in_a_method_does_not_reach_a_trusted_sink():
    use = ('let n = emit run(match r { Ok(v) => v, Err(_) => "true" })\n'
           "      return n")
    err = _refusal(_tainted("effect pull(k)", "Int", use))
    assert (err.code, err.category) == ("G9", "taint-flow")
    assert "untrusted value (web)" in str(err)
    assert "argument 1 of `run`" in str(err)


def test_an_untrusted_witness_that_reaches_no_sink_is_admitted():
    use = 'let n = emit run("true")\n      return n'
    assert _verdict(_tainted("effect pull(k)", "Int", use)) is None


@pytest.mark.parametrize("use", sorted(_TAINT_USES))
def test_a_secret_bind_is_judged_as_a_let_of_the_same_call_is(use):
    # the bind is a value like any other: every use draws the verdict the
    # ordinary emission `let` draws, on the same line
    returns, body = _TAINT_USES[use]
    bound = _verdict(_tainted("effect lease(k)", returns, body))
    plain = _verdict(_tainted("emit lease_e(k)", returns, body))
    assert bound == plain
    assert (bound is None) == (use == "left unread")


def test_an_untrusted_bind_is_judged_as_a_let_of_the_same_call_is():
    use = ('let n = emit run(match r { Ok(v) => v, Err(_) => "true" })\n'
           "      return n")
    bound = _verdict(_tainted("effect pull(k)", "Int", use))
    assert bound is not None
    assert bound == _verdict(_tainted("emit pull_e(k)", "Int", use))


def test_a_secret_witness_bound_in_an_activation_body_does_not_reach_a_log():
    # the activation body admitted the bound form before this issue, and its
    # bind read back clean in the same way
    src = (f"{_TAINT}\nservice W {{ emission fn get(k: Str) -> Bool }}\n"
           "component C provides w: W {\n"
           '  let r = effect lease("k")\n'
           '  emit log(match r { Ok(v) => v, Err(_) => "none" })\n'
           "  provide w { fn get(k) {\n      return true\n  } }\n}\n")
    err = _refusal(src)
    assert (err.code, err.category) == ("G-SECRET-FLOW", "taint-secret-flow")
    assert "argument 1 of `log`" in str(err)


def test_a_compare_and_set_bind_keeps_the_verdict_it_had():
    # the arm taints the witnessed bind only. A bracketed bind (a handle, or
    # the Bool of a compare-and-set) carries a site `undo` and is walked as
    # before, so this program is decided as it was before the issue
    src = ("extern emission[web] fn fetch(u: Str) -> Untrusted[Str]"
           " = @py { return u }\n"
           "extern emission[shell] fn arm(on: Trusted[Bool]) -> Int"
           " = @py { return 0 }\n"
           "service W { emission fn put(k: Str) -> Int }\n"
           "component C provides w: W {\n"
           "  let store = effect Map.new() undo store.drop()\n"
           "  provide w { fn put(k) {\n"
           "      let v = emit fetch(k)\n"
           "      let ok = effect store.insert_if_absent(v, \"1\")"
           " undo store.remove(v)\n"
           "      let n = emit arm(ok)\n"
           "      return n\n"
           "  } }\n}\n")
    assert _verdict(src) is None


# ---------------------------------------------------------------------------
# the live runtime: `Ok` registers one inverse, `Err` registers none
# ---------------------------------------------------------------------------

# `mark` creates the file and refuses when it is already there (a failed write
# that touched nothing). Its inverse removes the file and leaves a marker, so
# a test can tell an inverse that ran from one that was never registered.
_MARK = """
type Mark = { path: Str }
type MarkError = { code: Str }
extern pure fn settled() -> Unit = @py { return }
extern acquire fn unmark(w: Mark) -> Unit undo settled() = @py {
    import os
    with open(w['path'] + '.undone', 'a', encoding='utf-8') as f:
        f.write('u')
    if os.path.exists(w['path']):
        os.remove(w['path'])
    return
}
extern witnessed[fs] fn mark(p: Str) -> Result[Mark, MarkError] undo unmark(result) = @py {
    import os
    if os.path.exists(p):
        return Err({'code': 'EEXIST'})
    with open(p, 'w', encoding='utf-8') as f:
        f.write('made')
    return Ok({'path': p})
}
service Ops { emission fn touch(p: Str) -> Result[Mark, MarkError] }
component Agent provides ops: Ops {
  provide ops {
    fn touch(p) {
      let r = effect mark(p)
      return r
    }
  }
}
"""


def _session():
    from revl.mcp.session import Session
    session = Session()
    session.load(compile_source(_MARK, "mark_3838.rvl"))
    return session


def _frame(session):
    driver = session._driver
    ((_name, fiber),) = driver.fibers.items()
    frame = driver.runtime._frame_for_ctx(fiber.ctx)
    assert frame is not None
    return frame


def _touch(session, path):
    return session.call("ops", "touch", [str(path)], raw=True)["result"]


@needs_cordis
def test_ok_reaches_the_caller_with_one_inverse_registered(tmp_path):
    target = tmp_path / "a.txt"
    session = _session()
    frame = _frame(session)
    assert frame._transactional == []

    result = _touch(session, target)

    assert type(result).__name__ == "Ok"
    assert result.value == {"path": str(target)}
    assert target.read_text(encoding="utf-8") == "made"
    (entry,) = frame._transactional
    assert not entry.discharged and not entry.replayed
    session.unload()


@needs_cordis
def test_ok_is_undone_on_abort(tmp_path):
    target = tmp_path / "a.txt"
    session = _session()
    frame = _frame(session)
    _touch(session, target)
    (entry,) = frame._transactional

    frame.abort()
    report = session.unload()

    assert not target.exists(), "the abort did not replay the declared inverse"
    assert (tmp_path / "a.txt.undone").read_text(encoding="utf-8") == "u"
    assert entry.replayed and not entry.discharged
    assert report["noResidue"], report["checks"]


@needs_cordis
def test_ok_is_kept_on_a_clean_unload(tmp_path):
    target = tmp_path / "a.txt"
    session = _session()
    frame = _frame(session)
    _touch(session, target)
    (entry,) = frame._transactional

    session.unload()

    assert target.read_text(encoding="utf-8") == "made"
    assert not (tmp_path / "a.txt.undone").exists()
    assert entry.discharged and not entry.replayed


@needs_cordis
def test_err_reaches_the_caller_and_registers_no_inverse(tmp_path):
    target = tmp_path / "kept.txt"
    target.write_text("keep", encoding="utf-8")
    session = _session()
    frame = _frame(session)

    result = _touch(session, target)

    assert type(result).__name__ == "Err"
    assert result.value == {"code": "EEXIST"}
    assert frame._transactional == []
    assert frame._deferred_transactional == []

    # an inverse registered behind this `Err` would remove a file the failed
    # write never made; the abort must leave it exactly as it was
    frame.abort()
    report = session.unload()
    assert target.read_text(encoding="utf-8") == "keep"
    assert not (tmp_path / "kept.txt.undone").exists()
    assert report["noResidue"], report["checks"]


@needs_cordis
def test_abort_undoes_each_ok_and_no_err(tmp_path):
    kept = tmp_path / "kept.txt"
    kept.write_text("keep", encoding="utf-8")
    made = [tmp_path / "a.txt", tmp_path / "b.txt"]
    session = _session()
    frame = _frame(session)

    kinds = [type(_touch(session, p)).__name__ for p in (made[0], kept, made[1])]

    assert kinds == ["Ok", "Err", "Ok"]
    assert len(frame._transactional) == 2
    frame.abort()
    session.unload()
    assert [p.exists() for p in made] == [False, False]
    assert kept.read_text(encoding="utf-8") == "keep"
    assert sorted(p.name for p in tmp_path.glob("*.undone")) == \
        ["a.txt.undone", "b.txt.undone"]


# ---------------------------------------------------------------------------
# end to end: `revl act` over the stdlib write
# ---------------------------------------------------------------------------

FS_STORE = """
use "stdlib/fs.rvl" { write, WriteWitness, FsError }

service Files { emission fn put(name: Str, text: Str) -> Result[WriteWitness, FsError] }

component Store provides files: Files {
  provide files {
    fn put(name, text) {
      let r = effect write(name, text)
      return r
    }
  }
}
"""


def _act(tmp_path, *flags):
    (tmp_path / "store.rvl").write_text(FS_STORE, encoding="utf-8")
    (tmp_path / "a.txt").write_text("before", encoding="utf-8")
    actions = [
        {"key": "files", "method": "put", "args": ["a.txt", "after"]},
        # outside the workspace: the write is refused and touches nothing
        {"key": "files", "method": "put", "args": ["../escape.txt", "x"]},
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "src"), env.get("PYTHONPATH", "")])
    env["REVL_FS_WORKSPACE"] = str(tmp_path)
    done = subprocess.run(
        [sys.executable, "-P", "-m", "revl", "act", "store.rvl",
         "--wal", str(tmp_path / "act.wal"), *flags],
        input="".join(json.dumps(a) + "\n" for a in actions),
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=300)
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.splitlines()]


@needs_cordis
def test_act_without_commit_undoes_the_ok_write_only(tmp_path):
    ok, err, final = _act(tmp_path)

    # the receipt tells the two apart: one inverse behind the `Ok`, none
    # behind the `Err`
    (witnessed,) = ok["receipt"]["witnessed"]
    assert witnessed["inverse"] == "restore"
    assert err["receipt"]["witnessed"] == []
    assert final["manifest"]["witnessed"]["count"] == 1
    assert final["aborted"]["replayed"] == [witnessed["walSeq"]]
    assert final["aborted"]["noResidue"]
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "before"
    assert not (tmp_path.parent / "escape.txt").exists()


@needs_cordis
def test_act_with_commit_keeps_the_ok_write(tmp_path):
    ok, err, final = _act(tmp_path, "--commit")

    (witnessed,) = ok["receipt"]["witnessed"]
    assert err["receipt"]["witnessed"] == []
    assert final["committed"]["discharged"] == [witnessed["walSeq"]]
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "after"
