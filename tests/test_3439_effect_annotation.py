"""A type written on an acquisition binding (issue #3439).

`let m: Map = effect Map.new() undo m.drop()` used to be refused by the parser
with the catch-all `REVL` code and a hint that pointed into the compiler's own
sources. The annotation is now held to what the acquisition makes:

* the acquisition's family is admitted, and lowers exactly as the unannotated
  binding does (the annotation documents the type, it never replaces it);
* anything else is refused with `EFFECT_ANNOTATION`, a plain sentence naming
  the type to write, and an entry `revl explain` answers;
* a `spawn` binding's family is the component it instantiates, and the
  sentence names that component;
* a `subscribe` binding is a `Stream[T, Active]`: the bare head `Stream` is
  admitted, and the full type when the element type is known (a required
  `Stream[T]`, through `filter`/`take` stages). `Subscription`, the internal
  family its verbs are checked against, is refused with a sentence naming
  `Stream`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_source  # noqa: E402
from revl import diagnostics as dg  # noqa: E402

_COUNTER = """service Counter { fn value() -> Int }
component Worker provides counter: Counter {
  BIND
  provide counter {
    fn value() -> Int {
      return 0
    }
  }
}
"""

_SPAWN_HEAD = """service Task { fn go() -> Int }
service Sup { fn run() -> Int }
component Worker provides task: Task { provide task { fn go() { return 0 } } }
"""

_SPAWN_ACTIVATION = _SPAWN_HEAD + """component Supervisor provides sup: Sup {
  let wANN = effect spawn Worker with { } undo w.dispose()
  provide sup { fn run() { return 0 } }
}
"""

_SPAWN_METHOD = _SPAWN_HEAD + """component Supervisor provides sup: Sup {
  provide sup { fn run() { let wANN = effect spawn Worker with { } undo w.dispose()
                           return 0 } }
}
"""

_SUBSCRIBE = """service Sink { emission fn write(v: Str) -> Int }
component C requires sink: Sink {
  let src = effect Stream.source() undo src.close()
  let subANN = subscribe src undo sub.close()
  every o in sub { emit sink.write(o) }
}
"""

_SUBSCRIBE_REQUIRED = """event Ord(key: id) { id: Str, n: Int }
service Sink { emission fn write(v: Str) -> Int }
component C requires feed: Stream[Ord], sink: Sink {
  let subANN = subscribe feed.take(5) undo sub.close()
  every o in sub { emit sink.write(o.id) }
}
"""

_CAS_METHOD = """service Shelf { fn put(k: Str, v: Str) -> Bool }
component Store provides sh: Shelf {
  let m = effect Map.new() undo m.drop()
  provide sh {
    fn put(k, v) {
      let okANN = effect m.insert_if_absent(k, v) undo m.remove(k)
      return ok
    }
  }
}
"""

_EXTERN = """type Handle = { fd: Int }
extern acquire fn open_h(n: Int) -> Handle undo release_h(result) = @py { return {"fd": n} }
extern local fn release_h(h: Handle) -> Unit = @py { return None }
service Counter { fn value() -> Int }
component Worker provides counter: Counter {
  let hANN = effect open_h(1) undo release_h(h)
  provide counter { fn value() -> Int { return 0 } }
}
"""

_LEASE = ('extern emission[fs.write(path="/tmp")] fn wr(sink: Str, msg: Str)'
          " = @py {\n    return\n}\n"
          "service Ops { emission fn go(sink: Str, msg: Str) }\n"
          "component Agent provides ops: Ops {\n"
          '  let lANN = effect lease fs.write(path="/tmp") ttl 10m uses 3 '
          "undo l.revoke()\n"
          "  provide ops { fn go(sink, msg) { emit wr(sink, msg) } }\n"
          "}\n")


def _counter(bind: str) -> str:
    return _COUNTER.replace("BIND", bind)


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as info:
        compile_source(src, "bad.rvl")
    return info.value


# ------------------------------------------------------------ admitted


def test_the_unannotated_control_compiles():
    compile_source(_counter("let m = effect Map.new() undo m.drop()"), "ctl.rvl")


@pytest.mark.parametrize("ctl, ann", [
    ("let m = effect Map.new() undo m.drop()",
     "let m: Map = effect Map.new() undo m.drop()"),
    ('let p = effect Pool.open("db", 4) undo p.close()',
     'let p: Pool = effect Pool.open("db", 4) undo p.close()'),
], ids=["map", "pool"])
def test_the_family_is_admitted_and_lowers_as_the_unannotated_binding(ctl, ann):
    assert compile_source(_counter(ann), "bad.rvl") == \
        compile_source(_counter(ctl), "bad.rvl")


@pytest.mark.parametrize("program", [_SPAWN_ACTIVATION, _SPAWN_METHOD],
                         ids=["activation", "provide-method"])
def test_a_spawn_binding_names_the_component(program):
    assert compile_source(program.replace("ANN", ": Worker"), "t.rvl") == \
        compile_source(program.replace("ANN", ""), "t.rvl")


def test_a_subscription_binding_names_a_stream():
    assert compile_source(_SUBSCRIBE.replace("ANN", ": Stream"), "t.rvl") == \
        compile_source(_SUBSCRIBE.replace("ANN", ""), "t.rvl")


@pytest.mark.parametrize("ann", [": Stream", ": Stream[Ord, Active]"])
def test_a_subscription_to_a_required_stream_names_its_element(ann):
    assert compile_source(_SUBSCRIBE_REQUIRED.replace("ANN", ann), "t.rvl") == \
        compile_source(_SUBSCRIBE_REQUIRED.replace("ANN", ""), "t.rvl")


def test_a_bound_compare_and_set_names_its_result():
    assert compile_source(_CAS_METHOD.replace("ANN", ": Bool"), "t.rvl") == \
        compile_source(_CAS_METHOD.replace("ANN", ""), "t.rvl")


def test_an_extern_acquisition_names_its_declared_return():
    assert compile_source(_EXTERN.replace("ANN", ": Handle"), "t.rvl") == \
        compile_source(_EXTERN.replace("ANN", ""), "t.rvl")


# ------------------------------------------------------------ refused


def test_a_wrong_family_is_refused_with_its_own_code():
    err = _refusal(_counter("let m: Str = effect Map.new() undo m.drop()"))
    assert err.code == "EFFECT_ANNOTATION"
    assert err.category == "annotation"
    assert err.line == 3
    assert err.message == ("`let m: Str = effect …` names `Str`, but the "
                           "acquisition makes a host `Map`")
    assert "typecheck.py" not in (err.hint or "")
    assert err.plain == ("`m` holds the `Map` that its `effect` makes: write "
                         "`: Map`, or leave the type off.")
    record = dg.classify(err)
    assert record["code"] == "EFFECT_ANNOTATION"
    assert record["guarantee"] != dg.UNCLASSIFIED


def test_type_arguments_on_a_host_map_are_refused():
    """The persistent `Map[K, V]` and the host map share a name; the host map
    carries no element types, so the spelling is refused, not ignored."""
    err = _refusal(_counter(
        "let m: Map[Str, Int] = effect Map.new() undo m.drop()"))
    assert err.code == "EFFECT_ANNOTATION"
    assert err.message == ("`let m: Map[Str, Int] = effect …`: a host `Map` "
                           "carries no type arguments, so the annotation "
                           "cannot name them")
    assert err.plain == ("`m` holds the `Map` that its `effect` makes, not a "
                         "`Map[Str, Int]` value: write `: Map`, or leave the "
                         "type off.")


@pytest.mark.parametrize("program", [_SPAWN_ACTIVATION, _SPAWN_METHOD],
                         ids=["activation", "provide-method"])
def test_a_wrong_spawn_annotation_names_the_component(program):
    err = _refusal(program.replace("ANN", ": Task"))
    assert err.code == "EFFECT_ANNOTATION"
    assert err.message == ("`let w: Task = effect …` names `Task`, but the "
                           "acquisition makes a `Worker` instance")
    assert err.plain == ("`w` holds the `Worker` instance that `spawn Worker` "
                         "makes: write `: Worker`, or leave the type off.")


def test_the_internal_subscription_family_is_refused_naming_stream():
    """No user-facing document shows `Subscription` as a type name."""
    err = _refusal(_SUBSCRIBE.replace("ANN", ": Subscription"))
    assert err.code == "EFFECT_ANNOTATION"
    assert err.line == 4
    assert err.message == ("`let sub: Subscription = subscribe …` names "
                           "`Subscription`, but the subscription is a `Stream`")
    assert err.plain == ("`sub` holds a subscription to a stream: write "
                         "`: Stream`, or leave the type off.")


def test_an_unknown_element_type_cannot_be_named():
    """A stream source the component acquired itself has no element type."""
    err = _refusal(_SUBSCRIBE.replace("ANN", ": Stream[Str, Active]"))
    assert err.code == "EFFECT_ANNOTATION"
    assert err.message == ("`let sub: Stream[Str, Active] = subscribe …`: revl "
                           "does not know the element type of this "
                           "subscription, so the annotation cannot name it")


@pytest.mark.parametrize("ann", [": Stream[Str, Active]", ": Stream[Ord]",
                                 ": Subscription"])
def test_a_wrong_element_type_is_refused(ann):
    err = _refusal(_SUBSCRIBE_REQUIRED.replace("ANN", ann))
    assert err.code == "EFFECT_ANNOTATION"
    assert err.message.endswith("but the subscription is a `Stream[Ord, Active]`")
    assert err.plain == ("`sub` holds a subscription to a stream of `Ord`: "
                         "write `: Stream` or `: Stream[Ord, Active]`, or leave "
                         "the type off.")


def test_a_wrong_compare_and_set_annotation_is_refused():
    err = _refusal(_CAS_METHOD.replace("ANN", ": Int"))
    assert err.code == "EFFECT_ANNOTATION"
    assert err.message == ("`let ok: Int = effect …` names `Int`, but the "
                           "acquisition makes a `Bool`")


def test_a_wrong_extern_annotation_is_refused():
    err = _refusal(_EXTERN.replace("ANN", ": Str"))
    assert err.code == "EFFECT_ANNOTATION"
    assert err.message == ("`let h: Str = effect …` names `Str`, but the "
                           "acquisition makes a `Handle`")


def test_a_lease_has_no_type_to_name():
    compile_source(_LEASE.replace("ANN", ""), "t.rvl")
    err = _refusal(_LEASE.replace("ANN", ": Handle"))
    assert err.code == "EFFECT_ANNOTATION"
    assert err.message == ("`let l: Handle = effect …`: what this acquisition "
                           "makes has no type revl can name, so the annotation "
                           "cannot be checked")
    assert err.plain and "leave the type off" in err.plain


# ------------------------------------------------------------ explain


def test_revl_explain_answers_the_code(capsys):
    from revl.__main__ import main

    assert main(["explain", "EFFECT_ANNOTATION"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("EFFECT_ANNOTATION  ")
    assert "category: annotation" in out
    assert "fix:" in out
