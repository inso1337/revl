"""Issue #4440 (PERF-83): `stdlib/base64.rvl`'s `encode_bytes` built the
output with per-group `Str.concat` onto the accumulated text.

On the tiers whose strings are immutable (py, ts) every `concat` copies the
whole accumulator, so encoding was O(n^2) in the output size — measured by
executing the emitted py module: 2.27 s CPU to encode 300,000 bytes before
the fix, 0.18 s after. The fix collects each 4-char group into a list seeded
empty — which every reference emitter lowers to an in-place append — and
joins the groups once. These assertions pin the emitted shape,
load-independently (no wall clock is an input), so a regression back to
per-group string concat flips this file on purpose.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "backends" / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "backends" / "python"))

MODULE = ROOT / "stdlib" / "base64.rvl"

_EMITTED: dict[str, str] = {}


def _emit(tier: str) -> str:
    """`stdlib/base64.rvl` emitted by the reference emitter of `tier`."""
    if tier not in _EMITTED:
        from revl import compile_files

        path = ROOT / "backends" / tier / "emit.py"
        spec = importlib.util.spec_from_file_location(f"b64emit_{tier}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _EMITTED[tier] = module.emit(compile_files([str(MODULE)]))
    return _EMITTED[tier]


def _fn_body(src: str, name: str, tier: str) -> str:
    """The emitted body of `encode_bytes`, brace-matched (rust, ts) or
    dedent-matched (py)."""
    if tier == "python":
        start = src.index(f"def {name}(")
        nxt = re.search(r"\n(def |SERVICES)", src[start + 1 :])
        return src[start : start + 1 + nxt.start()] if nxt else src[start:]
    m = re.search(rf"\bfn {name}\(|function {name}\(", src)
    assert m, f"no `{name}` in the {tier} emission"
    i = src.index("{", m.start())
    depth, j = 0, i
    while j < len(src):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[m.start() : j + 1]
        j += 1
    raise AssertionError(f"unbalanced braces in `{name}`")


#: Per tier: what the fixed shape must contain, and the per-group accumulator
#: concat the finding removes (present on the base emission of py and ts).
SHAPES = {
    "python": {
        "present": ("groups = []", "groups.append(", "_revl_join('', groups)"),
        "absent": ("_revl_concat(out",),
    },
    "typescript": {
        "present": ("let groups: string[] = []", "groups.push(", 'groups.join("")'),
        "absent": ("out = out.concat(",),
    },
    "rust": {
        "present": ("let mut groups: Vec<String> = vec![]", "groups.push(",
                    '.revl_join("")'),
        "absent": ("out = out.revl_concat", "out.push_str("),
    },
}


def test_encode_emits_group_list_joined_once():
    """Each tier collects groups in place and joins once, never concats onto
    the accumulated output text."""
    for tier, shape in SHAPES.items():
        body = _fn_body(_emit(tier), "encode_bytes", tier)
        for needle in shape["present"]:
            assert needle in body, f"{tier}: missing {needle!r} in encode_bytes"
        for needle in shape["absent"]:
            assert needle not in body, (
                f"{tier}: per-group accumulator concat {needle!r} is back")


def test_encode_still_answers_the_rfc_vectors():
    """Behavior guard, through the emitted py module: RFC 4648 section 10's
    vectors over the standard alphabet, padded and unpadded."""
    ns: dict = {}
    exec(_emit("python"), ns)
    encode_bytes = ns["encode_bytes"]
    std = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    vectors = [
        (b"", "", ""),
        (b"f", "Zg==", "Zg"),
        (b"fo", "Zm8=", "Zm8"),
        (b"foo", "Zm9v", "Zm9v"),
        (b"foob", "Zm9vYg==", "Zm9vYg"),
        (b"fooba", "Zm9vYmE=", "Zm9vYmE"),
        (b"foobar", "Zm9vYmFy", "Zm9vYmFy"),
    ]
    for raw, padded, unpadded in vectors:
        data = list(raw)
        assert encode_bytes(data, std, True) == padded
        assert encode_bytes(data, std, False) == unpadded
