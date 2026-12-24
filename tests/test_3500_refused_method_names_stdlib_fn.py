"""A refused method call names the stdlib function that does the work (#3500).

`xs.contains("a")` on a list is refused with "no builtin method `contains` on
values" plus the whole 38-name surface list — the refusal is right, but the
answer (membership is the function `list_contains(xs, x)` in stdlib/list.rvl)
was not in it. The refusal now prepends a pointer to the refusal's hint when
the method name maps to a stdlib free function: `list_<m>` from
stdlib/list.rvl for a List receiver, `<m>` (camelCase to snake_case) from
stdlib/str.rvl for a Str receiver. Unknown names and record receivers keep the
plain hint.
"""

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl import lower  # noqa: E402
from revl.errors import RevlError  # noqa: E402


def _refusal(source: str) -> RevlError:
    with pytest.raises(RevlError) as err:
        compile_source(source, "h.rvl")
    return err.value


def test_list_contains_points_at_list_contains():
    e = _refusal('test "t" { let xs = ["a", "b"] assert xs.contains("a") }\n')
    assert "no builtin method `contains`" in str(e)
    assert "use `list_contains(xs, x)` from stdlib/list.rvl" in (e.hint or "")


def test_str_contains_points_at_str_contains():
    e = _refusal('test "t" { let s = "abc" assert s.contains("b") }\n')
    assert "use `contains(s, part)` from stdlib/str.rvl" in (e.hint or "")


def test_other_list_and_str_methods_point_at_their_function():
    e = _refusal('test "t" { let xs = [1, 2] assert xs.sort() == [1, 2] }\n')
    assert "use `list_sort(xs)` from stdlib/list.rvl" in (e.hint or "")
    # `s.trim()` is a builtin method since issue #3361 (docs/stdlib-2.0.md
    # §Str.trim), so it compiles; `rstrip` is still a stdlib free function.
    e = _refusal('test "t" { let s = " abc " assert s.rstrip() == " abc" }\n')
    assert "use `rstrip(s)` from stdlib/str.rvl" in (e.hint or "")
    # camelCase method -> snake_case function
    e = _refusal('test "t" { let s = "a.b" assert s.lastIndexOf(".") == 1 }\n')
    assert "use `last_index_of(s, x)` from stdlib/str.rvl" in (e.hint or "")


# issue #3494 (docs/design/dx/2-language-surface.md D2): a near name in the
# other style or the other call shape names the right spelling.


def test_last_index_of_in_the_issue_example_names_the_free_function():
    e = _refusal('test "last index" {\n  assert "a/b/c".lastIndexOf("/") == 3\n}\n')
    assert "no builtin method `lastIndexOf`" in str(e)
    assert "use `last_index_of(s, x)` from stdlib/str.rvl" in (e.hint or "")


def test_to_string_names_to_str_on_every_receiver():
    for src in ('test "t" { let n = 5 assert n.toString() == "5" }\n',
                'test "t" { let s = "a" assert s.toString() == "a" }\n',
                'test "t" { let xs = [1] assert xs.toString() == "1" }\n'):
        e = _refusal(src)
        assert "no builtin method `toString`" in str(e)
        assert "use `.to_str()`" in (e.hint or ""), src


def test_other_near_names_name_their_spelling():
    cases = [
        ('let s = "a" assert s.toUpperCase() == "A"', "use `upper(s)` from stdlib/str.rvl"),
        ('let s = "A" assert s.toLowerCase() == "a"', "use `lower(s)` from stdlib/str.rvl"),
        ('let s = "A" assert s.lower() == "a"', "use `lower(s)` from stdlib/str.rvl"),
        ('let s = "a" assert s.upper() == "A"', "use `upper(s)` from stdlib/str.rvl"),
        ('let s = " a" assert s.strip() == "a"', "use `.trim()`"),
        ('let s = "a " assert s.trimEnd() == "a"', "use `rstrip(s)` from stdlib/str.rvl"),
        ('let s = " a" assert s.trimStart() == "a"', "use `lstrip(s)` from stdlib/str.rvl"),
        ('let s = "ab" assert s.substring(0, 1) == "a"', "use `.slice(a, b)`"),
        ('let s = "ab" assert s.substr(0, 1) == "a"', "use `.slice(a, b)`"),
        ('let s = "ab" assert s.len() == 2', "use `.length()`"),
        ('let xs = [1] assert xs.count() == 1', "use `.length()`"),
        ('let s = "ab" assert s.char_at(0) == "a"', "use `.charAt(i)`"),
        ('let s = "ab" assert s.starts_with("a")', "use `.startsWith(x)`"),
        ('let s = "ab" assert s.ends_with("b")', "use `.endsWith(x)`"),
        ('let s = "ab" assert s.index_of("b") == 1', "use `.indexOf(x)`"),
        ('let s = "ab" assert s.char_code_at(0) == 97', "use `.charCodeAt(i)`"),
        ('let xs = [1] assert xs.append(2) == [1, 2]', "use `xs = xs.push(x)`"),
        ('let xs = [1] assert xs.add(2) == [1, 2]', "use `xs = xs.push(x)`"),
        ('let s = "ab" assert s.find("b") == 1', "use `.indexOf(x)`"),
        ('let xs = [1] assert xs.find(1) == 0', "use `.indexOf(x)`"),
    ]
    for body, want in cases:
        e = _refusal('test "t" { ' + body + ' }\n')
        assert want in (e.hint or ""), (body, e.hint)


def test_a_near_name_for_another_receiver_family_keeps_the_plain_hint():
    # `lastIndexOf` is a Str row: an Int receiver gets no pointer
    e = _refusal('test "t" { let n = 5 assert n.lastIndexOf(1) == 0 }\n')
    assert "from stdlib/" not in (e.hint or "")
    assert "records carry data, not methods" in (e.hint or "")


def test_a_component_body_refusal_names_the_spelling():
    src = (
        'service S { fn go(n: Int) -> Str }\n'
        'component C provides s: S { provide s { fn go(n) = n.toString() } }\n'
    )
    e = _refusal(src)
    assert "no builtin method `toString`" in str(e)
    assert "use `.to_str()`" in (e.hint or "")


def test_every_near_name_target_exists():
    """Each row's target is a builtin method, or a `pub fn` of the module it
    names that the free-function table lists, so the hint never names a
    spelling that does not exist; no written name is itself a builtin."""
    for (recv, written), (target, mod, _call) in lower._NEAR_NAMES.items():
        assert written not in lower._BUILTIN_METHODS, written
        assert recv in ("*", "Str", "List"), recv
        if mod is None:
            assert target in lower._BUILTIN_METHODS, (written, target)
        else:
            assert target in lower._STDLIB_FREE_FNS[mod], (written, target)


def test_an_unknown_method_keeps_the_plain_hint():
    e = _refusal('test "t" { let xs = ["a"] assert xs.frobnicate("a") }\n')
    hint = e.hint or ""
    assert "records carry data, not methods" in hint
    assert "from stdlib/" not in hint


def test_a_record_receiver_gets_no_pointer():
    e = _refusal('test "t" { let r = { x: 1 } assert r.contains("a") }\n')
    hint = e.hint or ""
    assert "records carry data, not methods" in hint
    assert "from stdlib/" not in hint


def test_the_pointer_table_matches_the_stdlib_exports():
    """Every name in `_STDLIB_FREE_FNS` is a real `pub fn` of its module, so
    the hint never names a function that does not exist."""
    for mod, names in lower._STDLIB_FREE_FNS.items():
        text = (ROOT / mod).read_text(encoding="utf-8")
        exported = set(re.findall(r"^pub fn (\w+)", text, re.M))
        missing = names - exported
        assert not missing, f"{mod} exports no {sorted(missing)}"
