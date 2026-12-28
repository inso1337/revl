"""`revl audit --profile deterministic`: the first slice of a deterministic
subset. A component that reaches an ambient source (time, network,
filesystem, randomness, or opaque host code) is refused; a pure one is
accepted; loops and recursions without a certified bound are listed."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.__main__ import main  # noqa: E402
from revl.compiler import compile_source  # noqa: E402
from revl.deterministic import deterministic_report  # noqa: E402

CLOCK = """
service Svc { fn run() -> Int }
extern pure fn now_ms() -> Int = @py {
    import time
    return int(time.monotonic() * 1000)
}
fn stamp() -> Int { return now_ms() }
component Clocked provides svc: Svc {
  provide svc { fn run() -> Int { return stamp() } }
}
"""

PURE = """
service Svc { fn run() -> Int }
fn add(a: Int, b: Int) -> Int { return a + b }
component Pure provides svc: Svc {
  provide svc { fn run() -> Int { return add(1, 2) } }
}
"""

UNCERTIFIED = """
service Svc { fn run(n: Int) -> Int }
fn spin(n: Int) -> Int { if (n <= 0) { return 0 } return spin(n + 1) }
component Spin provides svc: Svc {
  provide svc { fn run(n: Int) -> Int { return spin(n) } }
}
"""

CERTIFIED = """
service Svc { fn run() -> Int }
fn down(n: Int) -> Int { if (n <= 0) { return 0 } return down(n - 1) }
component Down provides svc: Svc {
  provide svc { fn run() -> Int { return down(5) } }
}
"""

LOOPY = """
service Svc { fn run(n: Int) -> Int }
fn total(n: Int) -> Int {
  var t = 0
  var i = 0
  while (i < n) { t = t + i; i = i + 1 }
  return t
}
component Loopy provides svc: Svc {
  provide svc { fn run(n: Int) -> Int { return total(n) } }
}
"""


def _report(src: str) -> dict:
    return deterministic_report(compile_source(src, "t.rvl"))


def _cli(tmp_path, src: str, capsys, *extra) -> tuple[int, str]:
    path = tmp_path / "t.rvl"
    path.write_text(src, encoding="utf-8")
    code = main(["audit", str(path), "--profile", "deterministic", *extra])
    return code, capsys.readouterr().out


def test_component_reading_the_clock_is_refused(tmp_path, capsys):
    report = _report(CLOCK)
    assert report["refused"] is True
    sources = report["components"]["Clocked"]["ambient"]
    assert [(s["category"], s["name"]) for s in sources] == [("time", "now_ms")]
    code, out = _cli(tmp_path, CLOCK, capsys)
    assert code == 1
    assert "now_ms" in out and "time" in out


def test_pure_component_is_accepted(tmp_path, capsys):
    report = _report(PURE)
    assert report["refused"] is False
    assert report["components"]["Pure"]["ambient"] == []
    assert report["components"]["Pure"]["unbounded"] == []
    code, out = _cli(tmp_path, PURE, capsys)
    assert code == 0
    assert "deterministic" in out


def test_timer_is_a_time_source():
    report = _report("""
service Log { emission fn write(m: Str) }
component Beat requires log: Log { every 10s { emit log.write("x") } }
""")
    assert report["refused"] is True
    categories = {s["category"] for s in report["components"]["Beat"]["ambient"]}
    assert "time" in categories


def test_randomness_network_and_filesystem_are_classified():
    report = _report("""
service Svc { emission fn run() -> Int }
extern emission fn random_token(n: Int) -> Str = @py { return "x" }
extern emission[net(host="a.example")] fn fetch(u: Str) -> Str = @py { return u }
extern emission[fs] fn save(p: Str) -> Int = @py { return 1 }
fn go() -> Int { let a = random_token(4); let b = fetch("u"); return save(a + b) }
component Mixed provides svc: Svc {
  provide svc { fn run() -> Int { return emit go() } }
}
""")
    by_name = {s["name"]: s["category"]
               for s in report["components"]["Mixed"]["ambient"]}
    assert by_name["random_token"] == "randomness"
    assert by_name["fetch"] == "network"
    assert by_name["save"] == "filesystem"


def test_uncertified_recursion_is_reported(tmp_path, capsys):
    report = _report(UNCERTIFIED)
    rows = report["components"]["Spin"]["unbounded"]
    assert [(r["kind"], r["function"]) for r in rows] == [("recursion", "spin")]
    assert rows[0]["reason"]
    code, out = _cli(tmp_path, UNCERTIFIED, capsys, "--json")
    assert code == 0  # a bound gap is reported, not refused, in this slice
    doc = json.loads(out)
    assert doc["components"]["Spin"]["unbounded"][0]["function"] == "spin"


def test_certified_recursion_is_not_reported():
    report = _report(CERTIFIED)
    assert report["components"]["Down"]["unbounded"] == []


def test_loop_is_reported_as_unbounded():
    rows = _report(LOOPY)["components"]["Loopy"]["unbounded"]
    assert [(r["kind"], r["function"]) for r in rows] == [("loop", "total")]


def test_unknown_profile_is_refused(tmp_path, capsys):
    path = tmp_path / "t.rvl"
    path.write_text(PURE, encoding="utf-8")
    try:
        code = main(["audit", str(path), "--profile", "speedy"])
    except SystemExit as exit_:
        code = exit_.code
    assert code == 2


def test_plain_audit_is_unchanged(tmp_path, capsys):
    path = tmp_path / "t.rvl"
    path.write_text(CLOCK, encoding="utf-8")
    assert main(["audit", str(path)]) == 0
    assert "deterministic" not in capsys.readouterr().out
