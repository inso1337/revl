"""The self-hosted `revl gen-types` (selfhost/gen_types.rvl) against the
reference (src/revl/gen_types.py).

The port is compiled by revl, emitted through the python backend and executed.
For the fixture model, every edit the reference's own tests make to it, and a
set of models that walk every other refusal, both must agree: the generated
source byte for byte (and the fixture's equal to the committed golden), or the
refusal's message, line and hint. `generated_header` is checked the same way.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl.errors import RevlError  # noqa: E402
from revl.gen_types import generate, generated_header, load_model  # noqa: E402
from revl.lexer import KEYWORDS  # noqa: E402

from test_selfhost_sourcemap import _exec_emitted, _load_test_module  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "gen_types"
MODEL = FIXTURES / "rentals.model.json"
GOLDEN = FIXTURES / "rentals.types.golden"
DIGEST = "0123456789abcdef" * 4


@pytest.fixture(scope="module")
def ns():
    return _exec_emitted(ROOT / "selfhost" / "gen_types.rvl", "gen_types")


def _reference(source: str, model_path: str = "rentals.model.json",
               digest: str = DIGEST):
    try:
        model = load_model(source.encode("utf-8"), filename="m.json")
    except RevlError as error:
        return False, error.message, error.line, error.hint or ""
    return True, generate(model, model_path=model_path, digest=digest), 0, ""


def _port(ns, source: str, model_path: str = "rentals.model.json",
          digest: str = DIGEST):
    out = ns["gen_types_generate"](json.loads(source), source, "m.json",
                                   model_path, digest)
    return out["ok"], out["text"], out["line"], out["hint"]


def _base() -> dict:
    return json.loads(MODEL.read_text(encoding="utf-8"))


def _edited(edit) -> str:
    model = _base()
    edit(model)
    return json.dumps(model, indent=2) + "\n"


def _set(path: tuple, value):
    def edit(model):
        node = model
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = value
    return edit


def _drop(path: tuple):
    def edit(model):
        node = model
        for part in path[:-1]:
            node = node[part]
        del node[path[-1]]
    return edit


def _reference_test_edits() -> list:
    """The edits tests/test_gen_types_1896.py makes to the fixture model."""
    suite = _load_test_module("test_gen_types_1896")
    marks = suite.test_an_ill_formed_model_is_refused_by_name.pytestmark
    edits = [edit for edit, _ in next(m for m in marks
                                      if m.name == "parametrize").args[1]]
    edits.append(lambda m: suite._field(m, "Order", "total").update(type="Decimal"))
    return edits


_E0 = ("entities", 0)
_F0 = ("entities", 0, "fields", 0)
_R0 = ("entities", 0, "relations", 0)

_HAND_EDITS = [
    _set(("extra",), 1), _set(("revl_model",), True), _set(("revl_model",), 1.0),
    _set(("revl_model",), "1"), _drop(("revl_model",)),
    _set(("name",), "rentals"), _set(("name",), "Str"), _set(("name",), 7),
    _set(("locale",), "f"), _set(("locale",), 3), _set(("locale",), None),
    _drop(("locale",)), _set(("locale",), "en-GB-oxendict"),
    _set(("service",), "bad name"), _drop(("service",)), _set(("service",), "Customer"),
    _set(("entities",), []), _set(("entities",), {}),
    _set(_E0, "x"), _set(_E0 + ("colour",), "red"), _set(_E0 + ("name",), "Map"),
    _set(_E0 + ("fields",), []), _set(_E0 + ("label",), 5), _set(_E0 + ("label",), ""),
    _set(_E0 + ("label",), "two\nlines\r\n\u2028here"),
    _set(_F0, []), _set(_F0 + ("name",), "Id"), _set(_F0 + ("name",), "fn"),
    _set(_F0 + ("name",), "id2"), _set(_F0 + ("name",), "_x"),
    _set(_F0 + ("type",), None), _drop(_F0 + ("type",)), _set(_F0 + ("type",), "Unit"),
    _set(_F0 + ("optional",), "yes"), _set(_F0 + ("list",), None),
    _set(_F0 + ("label",), ["x"]), _set(_F0 + ("label",), "a\x0bb\x85c"),
    _set(_E0 + ("relations",), None), _drop(_E0 + ("relations",)),
    _set(_R0, 1), _set(_R0 + ("to",), 3), _set(_R0 + ("many",), 1),
    _set(_R0 + ("optional",), "no"), _set(_R0 + ("label",), False),
    _set(_R0 + ("name",), "email"), _set(_R0 + ("bogus",), 1),
    _set(_E0 + ("key",), []), _set(_E0 + ("key",), "id"), _set(_E0 + ("key",), [1]),
    _set(_E0 + ("key",), ["nope"]), _set(_E0 + ("key",), ["id", "id"]),
    _set(_E0 + ("key",), ["tags"]), _set(_E0 + ("key",), ["id", "name"]),
    _set(("entities", 1, "name"), "Customer"), _set(("service",), "OrderKey"),
    _set(("entities", 1, "name"), "Customer\u00e9"),
]


@pytest.mark.parametrize("source", [MODEL.read_text(encoding="utf-8")]
                         + [_edited(e) for e in _reference_test_edits()],
                         ids=lambda s: str(hash(s) % 10**6))
def test_the_reference_tests_models_agree(ns, source):
    assert _port(ns, source) == _reference(source)


def test_every_other_refusal_agrees(ns):
    refusals = 0
    for edit in _HAND_EDITS:
        source = _edited(edit)
        want = _reference(source)
        assert _port(ns, source) == want, source
        refusals += not want[0]
    assert refusals >= 45, refusals


def test_the_fixture_gives_the_golden_bytes(ns):
    data = MODEL.read_bytes()
    out = ns["gen_types_generate"](json.loads(data), data.decode("utf-8"), str(MODEL),
                                   "rentals.model.json",
                                   hashlib.sha256(data).hexdigest())
    assert out["ok"] and out["text"] == GOLDEN.read_text(encoding="utf-8")


def test_header_fields_reach_the_text_as_one_line(ns):
    source = MODEL.read_text(encoding="utf-8")
    for path in ("sub/m.json", "odd\nname.json", "a\u2029b\r\rc.json"):
        assert _port(ns, source, model_path=path) == _reference(source, model_path=path)


def test_generated_header_agrees(ns):
    golden = GOLDEN.read_text(encoding="utf-8")
    lines = golden.split("\n")
    texts = [golden, "", "pub type X = {}\n", golden.replace("\n", "\r\n"),
             lines[0], "\n".join(lines[:2]), "\n".join([lines[0], lines[2], lines[1]]),
             golden.replace(lines[2][-6:], "ZZZZZZ"),
             golden.replace(lines[2], lines[2] + "   "),
             golden.replace(lines[1], lines[1] + "  "),
             "\n".join([lines[0], lines[1], lines[2][:-1]])]
    for text in texts:
        got = ns["gen_types_header"](text)
        want = generated_header(text)
        shaped = (None if got["kind"] == "none"
                  else ("", "") if got["kind"] == "bad"
                  else (got["model"], got["digest"]))
        assert shaped == want, text


def test_the_keyword_list_is_the_reference_lexers(ns):
    assert set(ns["gen_types_keywords"]()) == set(KEYWORDS)
    assert len(ns["gen_types_keywords"]()) == len(KEYWORDS)
