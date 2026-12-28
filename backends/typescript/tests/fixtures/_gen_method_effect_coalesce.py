"""One-off generator for method_effect_coalesce.ir.json: NOT part of the build.

The ts-tier fixture for issue #3304 (slice 2, parity with the python runtime's
`Frame.adopt_bracket`): a provide method that writes a host `Map` through
`effect m.insert(k, v) undo ...` registers one cordis effect per call, and a
component called every frame kept one record per call for the life of the
generation. `Frame.adoptBracket` releases a record an older one for the same key
subsumes. Three method shapes, the same as the python corpus document
`tests/fixtures/emit_py_corpus/method_effect_coalesce.rvl`:

  * `put`: the #1980 restore on a named key: coalesced;
  * `set`: `remove` on a named key: coalesced;
  * `tag`: the key is computed (the undo would evaluate it again): never.

Run once, by hand, to regenerate the checked-in fixture:

    python3 backends/typescript/tests/fixtures/_gen_method_effect_coalesce.py
"""

import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402

SOURCE = (ROOT / "tests" / "fixtures" / "emit_py_corpus" / "method_effect_coalesce.rvl")


def build() -> dict:
    return compile_source(SOURCE.read_text(encoding="utf-8"), "method_effect_coalesce.rvl")


if __name__ == "__main__":
    out = pathlib.Path(__file__).resolve().parent / "method_effect_coalesce.ir.json"
    out.write_text(json.dumps(build(), indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
