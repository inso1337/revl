"""The `revl-gate` crate's differential corpus gate (roadmap item 332, Stage 3).

The roadmap's own exit test for this stage: *a standalone rust binary depending
only on the crate returns the same verdict as `revl compile` across the corpus,
and `compile_to` is byte-identical to the reference on the covered corpus*. Both
halves are driven here from the SAME standalone consumer — the admit half in
full (it agrees with the reference byte-for-byte on the covered corpus), and the
compile half as a fail-closed guard plus a strict-xfail byte-identity tripwire,
because a native emitter is Stage 4 and not landed (see "the compile_to exit
clause" below).

Shape
-----
1. Assemble a STANDALONE consumer crate in a temp dir whose only dependency is
   `crates/revl-gate` (a path dep — no other crate, no revl source, no PYTHONPATH
   reaching the repo). `cargo build` it, run it, and feed it the corpus on stdin.
2. Compare its verdicts against the REFERENCE compiler's, program by program,
   over the same `ACCEPTED_PROGRAMS` / `REJECTED_PROGRAMS` the self-host lowering
   oracle uses — imported, not copied, so "same corpus" stays literal.
3. Assert the two directions ASYMMETRICALLY, because they are not symmetric:
   * the crate issuing an ADMISSION for what the reference refuses is the
     release blocker, the defect class the whole admission-gate arc exists to
     prevent. The crate closes it structurally — it has no `Admitted` arm at all
     and `to_json` reports `"admitted": false` on every arm, because the
     self-host gate decides the composition/guarantee layer and NOT the
     reference type layer — and this file holds that structurally-closed
     property over the whole corpus;
   * every REFUSAL the crate does issue must be a real reference refusal with
     the same code and the same message, verbatim. That is the sound direction
     and the one a consumer acts on;
   * the crate declining to decide (a `FRONTIER` verdict) on the covered corpus
     is a real finding and fails, in its own vocabulary.
4. Prove the FAIL-CLOSED path from the consumer side: a construct in the crate's
   generated frontier table, and an oversized source, both come back
   `{"verdict": "outside_frontier", "admitted": false, "code": "FRONTIER"}`.
5. Pin the MEASURED type-layer gap: programs the reference refuses that the
   self-host gate raises no objection to. That measurement is why the crate has
   no `Admitted` arm, so it is held here as evidence rather than left implicit.

Toolchain honesty
-----------------
This needs cargo AND a resolvable cordis-rs (the emitted self-host module speaks
`cordis::Value`). Where either is absent the whole module SKIPS WITH THE REASON
the driver reports — the `tools/bench_selfhost_rust.py` / `tests/test_run_rust.py`
discipline. A skipped tier is never green, and a green here always means a real
crate was built and really ran. The Python-free half of the gate (regenerate and
byte-compare) lives in `tests/test_gate_crate_drift.py` and needs no toolchain.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / "crates" / "revl-gate"

# --------------------------------------------- the cross-check exclusion list
#
# WHAT IS GIVEN UP, stated rather than left to be inferred: the census's cheap
# self-host engine is NO LONGER VERIFIED AGAINST THE CRATE on these eight
# inputs. It is not a loss of census COVERAGE -- `tools/gate_reference_census.py`
# still runs every one of them through the fast engine and baselines the
# verdict, so a change in what the census says about them still reds. What is
# lost is CROSS-ENGINE AGREEMENT on the eight largest programs in the tree, and
# those are the compiler's own sources, so it is not a comfortable loss.
#
# WHY: `crates/revl-gate` is superlinear in input size (issue #333). Measured
# through the standalone consumer this file builds: 50 assorted corpus programs
# cost 4.0 s in total, `stdlib/str.rvl` (16 KB) costs 11.6 s, and
# `selfhost/parser.rvl` (31 KB, the SMALLEST of the eight) costs 90.1 s in a
# RELEASE build and over 150 s in the debug build this fixture uses. A release
# build buys roughly 2x and does not rescue it; the largest of the eight is
# 4.8x bigger than parser.rvl again. The 900 s cap on `_crate_verdicts` is not
# the problem and raising it would need hours, not minutes.
#
# BY NAME, never by size or by pattern: a size cap would silently swallow the
# next large file someone adds, which is how an exclusion becomes permanent
# without anyone choosing it. Adding a name here without also recording it in
# `tools/gate_crate_cross_check_exclusions.json` is a RED
# (`test_the_cross_check_exclusion_list_only_shrinks`). Removing one is free.
_CROSS_CHECK_EXCLUSIONS = {
    "selfhost/parser.rvl":
        "31 KB. 90.1 s release, >150 s debug, both measured (#333).",
    "selfhost/emit_go.rvl":
        "28 KB entry of the split Go emitter (#3098). The whole emitter was "
        "excluded at 66 KB (>20 s debug measured); the entry is the size of "
        "parser.rvl, which costs 90 s release (#333).",
    "selfhost/emit_go_core.rvl":
        "137 KB, moved out of emit_go.rvl (#3098), which was excluded for "
        "the same reason. Larger than parser.rvl, 90 s release (#333).",
    "selfhost/emit_go_module.rvl":
        "49 KB, moved out of emit_go.rvl (#3098), which was excluded for "
        "the same reason. Larger than parser.rvl, 90 s release (#333).",
    "selfhost/emit_go_comp.rvl":
        "106 KB, moved out of emit_go.rvl (#3098), which was excluded for "
        "the same reason. Larger than parser.rvl, 90 s release (#333).",
    "selfhost/checker.rvl":
        "72 KB. >20 s debug measured; larger than parser.rvl (#333).",
    "selfhost/emit_wasm.rvl":
        "99 KB. >20 s debug measured; larger than parser.rvl (#333).",
    "selfhost/emit_rust.rvl":
        "192 KB entry of the split Rust emitter (#3621). The whole emitter was "
        "excluded at 101 KB; the entry is 6x parser.rvl, which costs 90 s "
        "release (#333).",
    "selfhost/emit_rust_core.rvl":
        "185 KB, moved out of emit_rust.rvl (#3621), which was excluded for "
        "the same reason. Larger than parser.rvl, 90 s release (#333).",
    "selfhost/emit_py.rvl":
        "248 KB entry of the split Python emitter (#3622). The whole emitter "
        "was excluded at 105 KB; the entry is 8x parser.rvl, which costs 90 s "
        "release (#333).",
    "selfhost/emit_py_core.rvl":
        "48 KB, moved out of emit_py.rvl (#3622), which was excluded for the "
        "same reason. Larger than parser.rvl, 90 s release (#333).",
    "selfhost/emit_ts.rvl":
        "124 KB entry of the split TypeScript emitter (#3777). The whole emitter "
        "was excluded at 133 KB (>20 s debug measured); the entry is 4x "
        "parser.rvl, which costs 90 s release (#333).",
    "selfhost/emit_ts_core.rvl":
        "137 KB, moved out of emit_ts.rvl (#3777), which was excluded for the "
        "same reason. Larger than parser.rvl, 90 s release (#333).",
    "selfhost/emit_java.rvl":
        "149 KB, the largest. >20 s debug measured, and a release run was "
        "still going at 570 s without completing (#333).",
}

_CROSS_CHECK_EXCLUSIONS_BASELINE = (
    ROOT / "tools" / "gate_crate_cross_check_exclusions.json")
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl.compiler import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.manifest import manifest_wire  # noqa: E402
from revl.run_rust import rust_runtime_reason  # noqa: E402

# The corpus and the reference classifier, IMPORTED from the self-host lowering
# oracle so the crate is measured against the same programs and the same
# guarantee vocabulary the oracle uses. A copy here would be free to drift.
import test_selfhost_lower as oracle  # noqa: E402
from _load_by_path import load_by_path  # noqa: E402

_RUST_REASON = rust_runtime_reason()
pytestmark = pytest.mark.skipif(
    _RUST_REASON is not None,
    reason=f"needs a resolvable cordis-rs toolchain to build the gate crate: "
           f"{_RUST_REASON}")


# ------------------------------------------------------------ the consumer
#
# Depends on `revl-gate` and NOTHING else: no serde, no revl, no Python. The
# corpus arrives NUL-separated on stdin (a revl source can never contain a NUL)
# and one JSON verdict per program goes out on stdout, in order.

CONSUMER_MAIN = r'''use std::io::Read;

// A minimal JSON string encoder, so this consumer takes no dependency beyond
// `revl-gate` itself (the "only one crate on the dependency line" claim).
fn json_string(value: &str) -> String {
    let mut out = String::with_capacity(value.len() + 2);
    out.push('"');
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn main() {
    let mut argv = std::env::args().skip(1);
    let mode = argv.next();
    if mode.as_deref() == Some("--version") {
        let v = revl_gate::gate_version();
        println!(
            "{{\"api\":\"{}\",\"language\":\"{}\",\"frontier\":\"{}\",\"layer\":\"{}\"}}",
            v.api, v.language, v.frontier, v.layer
        );
        return;
    }
    let mut blob = String::new();
    std::io::stdin().read_to_string(&mut blob).expect("read stdin");
    // `--compile <tier>` is the second half of item 332's exit test, driven
    // from the SAME standalone binary: for each source, `compile_to` on the
    // named tier. `ok` is whether an emission was produced; `output` is the
    // emitted target source verbatim (null when none); `error` is the crate's
    // fail-closed verdict wire shape when it did not emit.
    // `--emit-ir <tier>` drives the NATIVE EMITTER arm (roadmap item 146
    // condition 4): each NUL-separated blob is an interchange IR document as
    // JSON text, and the crate emits target source from it with no Python and
    // no reference compiler in the process. Same record shape as `--compile`.
    if mode.as_deref() == Some("--emit-ir") {
        let tier = match argv.next().as_deref() {
            Some("py") => revl_gate::Tier::Py,
            Some("rust") => revl_gate::Tier::Rust,
            other => {
                eprintln!("unknown tier {:?}", other);
                std::process::exit(2);
            }
        };
        for document in blob.split('\0') {
            match revl_gate::emit_ir(document, tier) {
                Ok(output) => println!(
                    "{{\"ok\":true,\"output\":{},\"error\":null}}",
                    json_string(&output)
                ),
                Err(verdict) => println!(
                    "{{\"ok\":false,\"output\":null,\"error\":{}}}",
                    verdict.to_json()
                ),
            }
        }
        return;
    }
    if mode.as_deref() == Some("--compile") {
        let tier = match argv.next().as_deref() {
            Some("py") => revl_gate::Tier::Py,
            Some("rust") => revl_gate::Tier::Rust,
            other => {
                eprintln!("unknown tier {:?}", other);
                std::process::exit(2);
            }
        };
        for source in blob.split('\0') {
            match revl_gate::compile_to(source, tier) {
                Ok(output) => println!(
                    "{{\"ok\":true,\"output\":{},\"error\":null}}",
                    json_string(&output)
                ),
                Err(verdict) => println!(
                    "{{\"ok\":false,\"output\":null,\"error\":{}}}",
                    verdict.to_json()
                ),
            }
        }
        return;
    }
    // `--into <manifest>` is the manifest arm of issue #346, driven from the
    // SAME standalone binary: `admit_into(source, manifest)` for each source,
    // against a running composition handed over as the flat manifest wire. The
    // wire comes from argv, not from a constant here, so the corpus can hold the
    // crate against the wire the PY side computes from its own running
    // composition - a crate that ignored the parameter and re-derived a
    // standalone verdict would red.
    if mode.as_deref() == Some("--into") {
        let manifest = match argv.next() {
            Some(value) => value,
            None => {
                eprintln!("--into needs a manifest wire");
                std::process::exit(2);
            }
        };
        for source in blob.split('\0') {
            println!("{}", revl_gate::admit_into(source, &manifest).to_json());
        }
        return;
    }
    // `--admission` is the ADMISSION question (issue #346), driven from the SAME
    // standalone binary: `issue_admission(source)` for each source. Its wire is
    // the verdict's own verbatim wherever it withholds, so this mode is a
    // superset of the default one and the two can be compared directly.
    if mode.as_deref() == Some("--admission") {
        for source in blob.split('\0') {
            println!("{}", revl_gate::issue_admission(source).to_json());
        }
        return;
    }
    // `--admission-into <manifest>` is the manifest half of the same question.
    if mode.as_deref() == Some("--admission-into") {
        let manifest = match argv.next() {
            Some(value) => value,
            None => {
                eprintln!("--admission-into needs a manifest wire");
                std::process::exit(2);
            }
        };
        for source in blob.split('\0') {
            println!(
                "{}",
                revl_gate::issue_admission_into(source, &manifest).to_json()
            );
        }
        return;
    }
    for source in blob.split('\0') {
        println!("{}", revl_gate::admit(source).to_json());
    }
}
'''


def _consumer_cargo_toml(crate_path: Path) -> str:
    return (
        "[package]\n"
        'name = "revl_gate_consumer"\n'
        'version = "0.1.0"\n'
        'edition = "2021"\n'
        "\n"
        # An explicit empty workspace table so a stray Cargo.toml above the temp
        # dir cannot adopt this crate and change what gets built.
        "[workspace]\n"
        "\n"
        "[dependencies]\n"
        f'revl-gate = {{ path = "{crate_path.as_posix()}" }}\n'
    )


# --------------------------------------------------------------- cargo policy
#
# Offline first; a networked resolve only when the offline attempt failed to
# RESOLVE a crate, never to launder a build failure into a retry. Same policy as
# backends/rust/test_emit_rust.py and tools/bench_selfhost_rust.py.

_OFFLINE_RESOLVE_MARKERS = (
    "you're using offline mode", "without the offline flag",
    "--offline was specified", "registry index was not found",
    "no matching package", "failed to select a version",
)
_REAL_FAILURE_MARKERS = (
    "error[e", "could not compile", "panicked at", "test result: failed",
)


def _crates_io_reachable() -> bool:
    try:
        socket.create_connection(("index.crates.io", 443), timeout=3).close()
        return True
    except OSError:
        return False


def _is_offline_resolve_failure(proc: subprocess.CompletedProcess) -> bool:
    blob = ((proc.stderr or "") + (proc.stdout or "")).lower()
    if any(marker in blob for marker in _REAL_FAILURE_MARKERS):
        return False
    return any(marker in blob for marker in _OFFLINE_RESOLVE_MARKERS)


def _cargo(subcommand: str, cwd: Path, *extra: str) -> subprocess.CompletedProcess:
    # No PYTHONPATH, no VIRTUAL_ENV: the crate must build with nothing from this
    # repo's Python on the path. That is the "no Python installed" claim, held as
    # tightly as a test on a machine that does have Python can hold it.
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    offline = subprocess.run(
        ["cargo", subcommand, "--offline", *extra], cwd=cwd, text=True,
        capture_output=True, timeout=1800, env=env, check=False)
    if offline.returncode == 0 or not _is_offline_resolve_failure(offline):
        return offline
    if not _crates_io_reachable():
        return offline
    return subprocess.run(
        ["cargo", subcommand, *extra], cwd=cwd, text=True, capture_output=True,
        timeout=1800, env=env, check=False)


@pytest.fixture(scope="module")
def consumer(tmp_path_factory, cargo_target_dir) -> Path:
    """A built standalone binary whose only dependency is `crates/revl-gate`.

    The build lands in the session's shared `cargo_target_dir` (issue #2216),
    so the crate's own `cargo test` below reuses this build's dependency
    artifacts instead of compiling cordis-rs and serde a second time.
    """
    work = tmp_path_factory.mktemp("revl_gate_consumer")
    (work / "src").mkdir()
    (work / "src" / "main.rs").write_text(CONSUMER_MAIN, encoding="utf-8")
    (work / "Cargo.toml").write_text(_consumer_cargo_toml(CRATE), encoding="utf-8")
    built = _cargo("build", work, "--target-dir", str(cargo_target_dir))
    assert built.returncode == 0, (
        "the standalone consumer crate failed to build against crates/revl-gate:\n"
        + (built.stderr or built.stdout or "")[-4000:])
    binary = cargo_target_dir / "debug" / "revl_gate_consumer"
    assert binary.exists(), f"consumer binary not found at {binary}"
    return binary


def _crate_verdicts(binary: Path, sources: list[str],
                    *mode: str) -> list[dict]:
    """Run every source through the crate in ONE process and return the parsed
    verdicts, in order. `mode` selects a consumer mode (`"--admission"`, or
    `"--admission-into", wire`); the default mode is the refusal surface."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    run = subprocess.run([str(binary), *mode], input="\0".join(sources), text=True,
                         capture_output=True, timeout=900, env=env, check=False)
    assert run.returncode == 0, (
        "the consumer binary exited nonzero:\n"
        + (run.stderr or run.stdout or "")[-4000:])
    lines = [line for line in run.stdout.splitlines() if line.strip()]
    assert len(lines) == len(sources), (
        f"expected {len(sources)} verdicts, got {len(lines)}")
    return [json.loads(line) for line in lines]


def _reference(source: str) -> tuple[str, str]:
    """(tag, message) — ("", "") when the reference admits. The reference's own
    guarantee vocabulary, via the oracle's classifier."""
    try:
        compile_source(source, "gate-crate.rvl")
        return ("", "")
    except RevlError as error:
        return (oracle._classify(error), error.message)


CORPUS: list[tuple[str, str]] = (
    [(f"accepted: {name}", src) for name, src in oracle.ACCEPTED_PROGRAMS]
    + [(f"rejected: {name}", src) for name, src, _ in oracle.REJECTED_PROGRAMS]
)


@pytest.fixture(scope="module")
def agreement(consumer) -> list[tuple[str, str, tuple[str, str], dict]]:
    """(name, source, reference verdict, crate verdict) for the whole corpus,
    computed once — the crate binary is invoked a single time."""
    verdicts = _crate_verdicts(consumer, [src for _, src in CORPUS])
    return [(name, src, _reference(src), verdict)
            for (name, src), verdict in zip(CORPUS, verdicts)]


# --------------------------------------------- the release-blocking direction


# Issue #1449: the first test in this file to ask for `consumer`, so its setup
# carries the module's one cargo build of the consumer crate plus the corpus
# run in `agreement`: 19-26s measured at load average 4, and a timeout counts
# setup. The build is shared by every later test; it only has to land somewhere.
@pytest.mark.timeout(300)
def test_the_verdict_surface_issues_no_admission_for_anything_in_the_corpus(agreement):
    """THE security clause, on the surface a consumer of `admit` holds.

    A native gate that refuses a program the reference admits is an
    inconvenience. A native gate that ADMITS a program the reference refuses is
    the defect class this arc exists to prevent — so the VERDICT surface issues
    no admission at all, and this holds that over every corpus program: the wire
    `admitted` flag is false everywhere, and the only arms are `refused`,
    `no_objection` and `outside_frontier`. The crate's separate admission
    surface (issue #346) is held by `test_every_admission_the_crate_issues_is_a_
    real_reference_admission` below; it cannot be reached through this one.
    """
    offenders = [(name, verdict) for name, _src, _ref, verdict in agreement
                 if verdict["admitted"] is not False
                 or verdict["verdict"] not in
                 ("refused", "no_objection", "outside_frontier")]
    assert not offenders, (
        "the crate produced something a consumer could read as an admission:\n  "
        + "\n  ".join(f"{name}: {verdict}" for name, verdict in offenders))


# ------------------------------------------- the admission surface (#346)


@pytest.fixture(scope="module")
def admissions(consumer) -> list[tuple[str, str, tuple[str, str], dict]]:
    """The same corpus through `issue_admission` — (name, source, reference
    verdict, admission wire), computed in a single invocation."""
    wires = _crate_verdicts(consumer, [src for _, src in CORPUS], "--admission")
    return [(name, src, _reference(src), wire)
            for (name, src), wire in zip(CORPUS, wires)]


def _two_components(first: str, second: str) -> str:
    """Two components inside the certified component half: each provides one
    key of one service through a bare parameter read."""
    return ("service S {\n  fn get(k: Str) -> Str\n}\n"
            f"component {first} provides a: S {{\n  provide a {{\n    fn get(k) = k\n  }}\n}}\n"
            f"component {second} provides b: S {{\n  provide b {{\n    fn get(k) = k\n  }}\n}}\n")


def _two_services(first: str, second: str) -> str:
    return (f"service {first} {{\n  fn get(k: Str) -> Str\n}}\n"
            f"service {second} {{\n  fn put(k: Str) -> Str\n}}\n")


# Programs INSIDE the crate's admission surface (`crates/revl-gate/src/
# admission.rs`), and near misses one token outside it. The oracle corpus above
# contains none of either: every program in it declares a component or an `fn`
# body, so without these the admission arm would be exercised on zero inputs and
# the tests below would pass by measuring nothing.
INSIDE_THE_ADMISSION_SURFACE = (
    ("empty", ""),
    ("comment_only", "// nothing to declare\n"),
    ("one_service", "service Store {\n  fn get(key: Str) -> Str\n}\n"),
    ("scalar_alias", "type Key = Str\nservice S {\n  fn get(k: Key) -> Key\n}\n"),
    # the positive control for `folded_component_names` below: the same two
    # components under names that stay apart, so that near miss is withheld
    # for its names and not for its shape
    ("two_components", _two_components("KVStore", "Store")),
    # the positive control for `folded_service_names` below
    ("two_services", _two_services("KVStore", "Store")),
)

OUTSIDE_THE_ADMISSION_SURFACE = (
    # the two the certifier has to decide ITSELF: the reference refuses both and
    # the native gate raises no objection to either
    ("duplicate_service",
     "service A {\n  fn f(x: Int) -> Int\n}\nservice A {\n  fn g(x: Int) -> Int\n}\n"),
    ("duplicate_method",
     "service A {\n  fn f(x: Int) -> Int\n  fn f(y: Int) -> Int\n}\n"),
    # issue #3155: the reference refuses a dunder service-method name (issue
    # #319) and the native gate raises no objection, so the certifier has to
    # withhold it. Both shapes from the issue: the bare declaration, and the
    # same method implemented by a component.
    ("dunder_service_method", "service S {\n  fn __init__()\n}\n"),
    ("dunder_implemented_method",
     "service S {\n  fn __proto__(x: Int) -> Int\n}\n"
     "component C provides s: S {\n  provide s {\n    fn __proto__(x) = x\n  }\n}\n"),
    # issue #2224: the reference refuses two component names that differ only
    # in letter case or underscores, which `has_duplicate` alone would admit
    ("folded_component_names", _two_components("KVStore", "Kvstore")),
    # issue #2275: the same fold over service names
    ("folded_service_names", _two_services("KVStore", "Kvstore")),
    # the type layer, which is the whole reason the surface is this small
    ("type_error", 'fn f() -> Int { return "s" }'),
    ("undefined_name", "fn f() -> Int { return undefined_name }"),
    ("generic_type", "service S {\n  fn all() -> List[Int]\n}\n"),
    ("record_alias", "type Row = { id: Int }\n"),
)


def test_every_admission_the_crate_issues_is_a_real_reference_admission(admissions):
    """THE release-blocking direction for the admission surface (issue #346),
    over the whole oracle corpus.

    An admission the reference refuses is a host running code the reference never
    admitted. There is no allowance for one, on any layer, for any reason."""
    false_admissions = [
        (name, ref_tag, wire) for name, _src, (ref_tag, _msg), wire in admissions
        if wire.get("admitted") is True and ref_tag != ""
    ]
    assert not false_admissions, (
        "the crate ISSUED an admission for a program the reference REFUSES:\n  "
        + "\n  ".join(f"{name}: reference {tag}, wire {wire}"
                       for name, tag, wire in false_admissions))


def test_the_admission_arm_is_exercised_and_agrees_with_the_reference(consumer):
    """The arm is real, and non-vacuously so.

    A test that only checks "no bad admission" passes trivially on a gate that
    admits nothing — which is what the crate did before this arm existed, and it
    read exactly the same. So the programs INSIDE the surface must actually be
    admitted, the reference must admit them too, and the near misses must be
    withheld."""
    inside = [src for _, src in INSIDE_THE_ADMISSION_SURFACE]
    outside = [src for _, src in OUTSIDE_THE_ADMISSION_SURFACE]
    wires = _crate_verdicts(consumer, inside + outside, "--admission")
    names = ([name for name, _ in INSIDE_THE_ADMISSION_SURFACE]
             + [name for name, _ in OUTSIDE_THE_ADMISSION_SURFACE])
    for name, src, wire in zip(names[:len(inside)], inside, wires[:len(inside)]):
        assert wire["admitted"] is True, f"{name} must be admitted: {wire}"
        assert wire["verdict"] == "admitted", wire
        assert _reference(src) == ("", ""), (
            f"{name} is admitted by the crate; the reference must admit it too")
    for name, wire in zip(names[len(inside):], wires[len(inside):]):
        assert wire["admitted"] is False, f"{name} must be withheld: {wire}"


def test_a_dunder_service_method_is_withheld(consumer):
    """Issue #3155: the reference refuses a dunder service-method name (issue
    #319) and the native gate raises no objection, so the certifier has to
    withhold the admission. Both shapes from the issue text: the bare
    declaration, and the same method implemented by a component."""
    programs = (
        "service S {\n  fn __init__()\n}\n",
        "service S {\n  fn __proto__(x: Int) -> Int\n}\n"
        "component C provides s: S {\n  provide s {\n    fn __proto__(x) = x\n  }\n}\n",
    )
    wires = _crate_verdicts(consumer, list(programs), "--admission")
    for source, wire in zip(programs, wires):
        assert _reference(source)[0] != "", source
        assert wire["admitted"] is False, wire


def test_a_name_python_would_mangle_is_withheld(consumer):
    """Issue #3135: the reference refuses a service-method name that starts with
    `__` and does not end with `__`, and the native gate raises no objection, so
    the certifier has to withhold the admission."""
    programs = (
        "service S {\n  fn __a()\n}\n",
        "service S {\n  fn __approve(x: Int) -> Int\n}\n"
        "component C provides s: S {\n  provide s {\n    fn __approve(x) = x\n  }\n}\n",
    )
    wires = _crate_verdicts(consumer, list(programs), "--admission")
    for source, wire in zip(programs, wires):
        assert _reference(source)[0] != "", source
        assert wire["admitted"] is False, wire


def test_a_withheld_admission_is_the_verdict_wire_verbatim(consumer):
    """Switching a consumer from `admit` to `issue_admission` may only ADD the
    admitted wire. Every other answer has to be byte-identical to the one it
    already handled, or the two surfaces are two gates."""
    sources = ([src for _, src in OUTSIDE_THE_ADMISSION_SURFACE]
               + [src for _, src in CORPUS[:40]])
    verdicts = _crate_verdicts(consumer, sources)
    issued = _crate_verdicts(consumer, sources, "--admission")
    drift = [(src[:60], v, a) for src, v, a in zip(sources, verdicts, issued)
             if a.get("admitted") is not True and v != a]
    assert not drift, (
        "a withheld admission did not carry the verdict wire verbatim:\n  "
        + "\n  ".join(f"{s!r}: admit {v}, issue_admission {a}" for s, v, a in drift))


def test_the_manifest_admission_arm_reads_its_manifest(consumer):
    """`issue_admission_into` against a RUNNING composition described by a wire
    that makes NO claim about the running services.

    The empty manifest is the empty composition, so it must answer exactly what
    the standalone arm answers. A wire carrying only provision and requirement
    rows must NOT: it says nothing about which services the composition already
    declares, so a candidate that DECLARES a service cannot be certified against
    it even though the same bytes are admitted standalone. Silence is never read
    as "declares nothing" - that reading is the wave-through the crate exists to
    prevent, and this holds it whether or not the service block below exists."""
    declaring = "service Store {\n  fn get(key: Str) -> Str\n}\n"
    silent = "// nothing to add\n"
    running = "Kv/store/;App/app/;App<store"

    empty = _crate_verdicts(consumer, [declaring, silent],
                            "--admission-into", "")
    standalone = _crate_verdicts(consumer, [declaring, silent], "--admission")
    assert empty == standalone, (
        "an empty manifest must be the empty composition on the admission "
        f"surface too:\n  into: {empty}\n  standalone: {standalone}")

    into = _crate_verdicts(consumer, [declaring, silent],
                           "--admission-into", running)
    assert into[0]["admitted"] is False, (
        "a candidate that DECLARES a service must not be admitted into a running "
        f"composition the wire cannot describe: {into[0]}")
    assert into[1]["admitted"] is True, (
        f"a candidate that declares nothing must still be admitted: {into[1]}")
    halted = _crate_verdicts(consumer, [silent], "--admission-into",
                             "Kv/store/;!halted")
    assert halted[0]["admitted"] is False, halted


def test_the_manifest_admission_arm_withholds_a_name_folded_onto_a_running_component(consumer):
    """Issue #2276: the reference refuses a hot-swap that adds `Kvstore` to a
    composition keeping `KVStore`, so the crate must not certify it. The wire
    is rendered from the reference's own manifest, and a candidate under a name
    that stays apart is the positive control."""
    from revl.compiler import compile_source
    from revl.manifest import manifest_wire
    running = compile_source(
        "service Store {\n  fn get(key: Str) -> Str\n}\n"
        "component KVStore provides a: Store {\n  provide a {\n"
        "    fn get(key) = key\n  }\n}\n", "running.rvl")
    wire = manifest_wire(running)

    # the candidate provides a service of its own: this surface withholds a
    # provision of a running service, whose declaration the wire carries only
    # as far as it can spell it
    def candidate(name: str) -> str:
        return ("service Local {\n  fn get(key: Str) -> Str\n}\n"
                f"component {name} provides b: Local {{\n  provide b {{\n"
                "    fn get(key) = key\n  }\n}\n")

    folded, apart = _crate_verdicts(
        consumer, [candidate("Kvstore"), candidate("Cache")],
        "--admission-into", wire)
    assert apart["admitted"] is True, (
        f"the control must be certified into the composition: {apart}")
    assert folded["admitted"] is False, (
        "the crate certified `Kvstore` into a composition keeping `KVStore`, "
        f"which the reference refuses: {folded}")
    compile_source(candidate("Cache"), "incoming.rvl", manifest=running)
    with pytest.raises(Exception, match="collides with running component"):
        compile_source(candidate("Kvstore"), "incoming.rvl", manifest=running)


def test_the_manifest_admission_arm_withholds_a_service_folded_onto_a_running_service(consumer):
    """Issue #2334: the reference refuses a hot-swap that adds `service Kvstore`
    to a composition declaring `service KVStore`, so the crate must not certify
    it. The wire's `!services` block enumerates every running service, so this
    comparison is exhaustive. A service under a name that stays apart is the
    positive control."""
    from revl.compiler import compile_source
    from revl.manifest import manifest_wire
    running = compile_source(
        "service KVStore {\n  fn get(key: Str) -> Str\n}\n"
        "component A provides a: KVStore {\n  provide a {\n"
        "    fn get(key) = key\n  }\n}\n", "running.rvl")
    wire = manifest_wire(running)

    def candidate(name: str) -> str:
        return (f"service {name} {{\n  fn put(key: Str) -> Str\n}}\n"
                f"component B provides b: {name} {{\n  provide b {{\n"
                "    fn put(key) = key\n  }\n}\n")

    folded, underscored, apart = _crate_verdicts(
        consumer, [candidate("Kvstore"), candidate("KV_Store"), candidate("Cache")],
        "--admission-into", wire)
    assert apart["admitted"] is True, (
        f"the control must be certified into the composition: {apart}")
    for verdict in (folded, underscored):
        assert verdict["admitted"] is False, (
            "the crate certified a service folded onto the running `KVStore`, "
            f"which the reference refuses: {verdict}")
    compile_source(candidate("Cache"), "incoming.rvl", manifest=running)
    for name in ("Kvstore", "KV_Store"):
        with pytest.raises(Exception, match="collides with running service `KVStore`"):
            compile_source(candidate(name), "incoming.rvl", manifest=running)


@pytest.mark.parametrize("running_name, incoming_name", [
    ("Lone", "LONE"), ("Noop", "NOOP"), ("No_op", "Noop")])
def test_the_manifest_admission_arm_refuses_a_name_folded_onto_a_rowless_running_component(
        consumer, running_name, incoming_name):
    """Issue #2289: the reference refuses `NOOP` into a composition keeping
    `component Noop {}` (issue #2276). `Noop` provides and requires nothing, and
    the wire used to carry no row for it, so the crate certified `NOOP`. The
    wire now names it with a presence row, and the crate refuses the hot-swap
    with the reference's own sentence."""
    from revl.compiler import compile_source
    from revl.manifest import manifest_wire
    running = compile_source(
        "service Store {\n  fn get(key: Str) -> Str\n}\n"
        "component KVStore provides a: Store {\n  provide a {\n"
        "    fn get(key) = key\n  }\n}\n"
        f"component {running_name} {{\n}}\n", "running.rvl")
    wire = manifest_wire(running)
    assert running_name in wire.split(";"), wire

    def candidate(name: str) -> str:
        return ("service Local {\n  fn get(key: Str) -> Str\n}\n"
                f"component {name} provides b: Local {{\n  provide b {{\n"
                "    fn get(key) = key\n  }\n}\n")

    with pytest.raises(RevlError) as raised:
        compile_source(candidate(incoming_name), "incoming.rvl", manifest=running)
    assert f"collides with running component `{running_name}`" in raised.value.message
    compile_source(candidate(running_name), "incoming.rvl", manifest=running)
    compile_source(candidate("Cache"), "incoming.rvl", manifest=running)

    folded, same, apart = _crate_verdicts(
        consumer, [candidate(incoming_name), candidate(running_name),
                   candidate("Cache")],
        "--admission-into", wire)
    assert folded["admitted"] is False, (
        f"the crate certified `{incoming_name}` beside a running "
        f"`{running_name}` on {wire!r}: {folded}")
    assert folded["verdict"] == "refused", folded
    assert folded["message"] == raised.value.message, (
        "the crate must refuse with the reference's sentence:\n"
        f"  crate:     {folded['message']!r}\n"
        f"  reference: {raised.value.message!r}")
    # the same name replaces a component that hands off nothing and strands
    # nothing, and the reference admits it; so is a name that stays apart
    assert same["admitted"] is True, same
    assert apart["admitted"] is True, apart


# Issue #2382: a realm label is a string literal in the source, so a running
# composition may spell one as a reference keyword, and `manifest_wire` puts it
# on the wire as written (`revl.manifest._wire_name` is a bare identifier,
# keywords included). The fold's `bare_ident` reads it as a name; the
# admission surface's `is_wire_name` used to decline the whole wire over it.
_KEYWORD_REALM_RUNNING = """
service Store {
  fn get(key: Str) -> Str
}
service AppSvc {
  fn snapshot() -> Str
}
component Kv provides store: Store {
  isolate store in realm("REALM")
  provide store { fn get(key) = key }
}
component App requires store: Store provides app: AppSvc {
  isolate store in realm("REALM")
  provide app { fn snapshot() = store.get("x") }
}
"""


@pytest.mark.parametrize("keyword", ["match", "if", "service", "fn"])
def test_a_keyword_wire_name_has_one_verdict_on_every_surface(consumer, keyword):
    """Issue #2382: one rule for a wire name. The reference renders a keyword
    realm label and admits a fresh interface into that composition; the crate's
    fold (`admit_into`, the self-host `bare_ident` reading) and its admission
    surface (`issue_admission_into`, `is_wire_name`) must both give the same
    answer for the same wire."""
    from revl import gate as py_gate
    running = compile_source(
        _KEYWORD_REALM_RUNNING.replace("REALM", keyword), "running.rvl")
    wire = manifest_wire(running)
    assert f"Kv/store/{keyword};" in wire, wire
    fresh = "service Ledger {\n  fn append(row: Str) -> Int\n}\n"

    reference = py_gate.admit_into(fresh, running)
    assert reference.admitted is True, reference
    [fold] = _crate_verdicts(consumer, [fresh], "--into", wire)
    assert fold["verdict"] == "no_objection", (
        f"the self-host fold objects to {wire!r}: {fold}")
    [issued] = _crate_verdicts(consumer, [fresh], "--admission-into", wire)
    assert issued["admitted"] is True, (
        f"the admission surface declined a wire the reference and the fold "
        f"both read, over the keyword realm {keyword!r}: {issued}")


# Issue #2453: the reference's realm label is wider than a bare identifier.
# `parser._REALM_LABEL_RE` is `[A-Za-z0-9][A-Za-z0-9._-]*`, so `w-1`, `1a` and
# `a.b` are all legal labels, and `manifest_wire` writes them on the wire as
# spelled. A label cannot carry a wire separator (`; , / < > = : !`), so none of
# these is ambiguous; `manifest_shape` used to read the realm field with the
# NAME rule and decline the whole wire over a label the reference admits.
@pytest.mark.parametrize("label", ["w-1", "1a", "a.b", "7", "w_1-2.x"])
def test_a_non_identifier_realm_label_does_not_decline_the_wire(consumer, label):
    """Issue #2453: a legal realm label that is not a bare identifier is read as
    the realm it is, on a provision, a requirement and a route row alike."""
    from revl import gate as py_gate
    running = compile_source(
        _KEYWORD_REALM_RUNNING.replace("REALM", label), "running.rvl")
    wire = manifest_wire(running)
    assert f"Kv/store/{label};" in wire, wire
    assert f"App<store/{label};" in wire, wire
    fresh = "service Ledger {\n  fn append(row: Str) -> Int\n}\n"
    assert py_gate.admit_into(fresh, running).admitted is True
    [issued] = _crate_verdicts(consumer, [fresh], "--admission-into", wire)
    assert issued["admitted"] is True, (
        f"the admission surface declined a wire the reference reads, over the "
        f"realm label {label!r}: {issued}")
    routed = wire + ";App>store/" + label
    [issued] = _crate_verdicts(consumer, [fresh], "--admission-into", routed)
    assert issued["admitted"] is True, (
        f"the admission surface declined a route row over the realm label "
        f"{label!r}: {issued}")
    # and the label is carried, not skipped: a route into a realm nothing
    # provides is refused BY NAME, which is the check the label feeds
    dangling = wire + ";App>store/" + label + "x"
    [issued] = _crate_verdicts(consumer, [fresh], "--admission-into", dangling)
    assert issued["code"] == "ROUTE" and f"`{label}x`" in issued["message"], issued


@pytest.mark.parametrize("label", ["-w", ".w", "w w", "w\u00e9"])
def test_a_garbled_realm_field_still_declines_the_wire(consumer, label):
    """The wire stays fail-closed for a realm field the reference could not have
    rendered: a leading `-` (a withdrawal marker) or
    `.`, whitespace and non-ASCII."""
    fresh = "service Ledger {\n  fn append(row: Str) -> Int\n}\n"
    wire = f"Kv/store/{label};App/app/;App<store/{label};!services;:Store;:AppSvc"
    [issued] = _crate_verdicts(consumer, [fresh], "--admission-into", wire)
    assert issued["admitted"] is False, (label, issued)


def test_every_refusal_the_crate_issues_is_a_real_reference_refusal(agreement):
    """The sound direction, held on its own over the whole corpus at once: the
    crate must never REFUSE a program the reference admits either — that would
    be a false alarm a consumer acts on, and on the covered corpus there is no
    excuse for one."""
    false_alarms = [
        (name, verdict["code"], verdict["message"])
        for name, _src, (ref_tag, _ref_msg), verdict in agreement
        if verdict["verdict"] == "refused" and ref_tag == ""
    ]
    assert not false_alarms, (
        "the crate REFUSED programs the reference ADMITS, on the covered "
        "corpus:\n  "
        + "\n  ".join(f"{name}: {code} ({msg!r})"
                      for name, code, msg in false_alarms))


def test_the_wire_shape_carries_a_code_on_every_non_refusing_arm(agreement):
    """The wire shape fails closed: a refusal and a frontier gap both carry a
    code, a no-objection carries none, and `admitted` is false throughout — so a
    consumer branching on the boolean alone reads this gate as "never admits"
    rather than walking into a gap."""
    for name, _src, _ref, verdict in agreement:
        assert verdict["admitted"] is False, name
        if verdict["verdict"] == "no_objection":
            assert verdict["code"] is None, name
        else:
            assert verdict["code"], f"{name}: a non-no-objection must carry a code"


# ------------------------------------------------------ full corpus agreement


@pytest.mark.parametrize("index", range(len(CORPUS)),
                         ids=[name for name, _ in CORPUS])
def test_crate_and_reference_agree_on_the_covered_corpus(agreement, index):
    """Verdict shape agreement, per program: where the reference refuses, the
    crate refuses with the same code AND the same message, verbatim; where the
    reference admits, the crate raises no objection.

    The corpus is the COVERED corpus, so a `FRONTIER` verdict here is a real
    finding (either the frontier guard got more conservative or the self-host
    lost a surface), reported in its own vocabulary rather than as a plain
    disagreement.
    """
    name, _src, (ref_tag, ref_msg), verdict = agreement[index]
    if verdict["verdict"] == "outside_frontier":
        pytest.fail(
            f"{name}: the crate declined to decide a program on the COVERED "
            f"corpus — {verdict['message']}")
    if ref_tag == "":
        assert verdict["verdict"] == "no_objection", (
            f"{name}: the reference admits, the crate refused "
            f"{verdict['code']} ({verdict['message']!r})")
        return
    assert verdict["verdict"] == "refused", (
        f"{name}: the reference refuses {ref_tag}, the crate said "
        f"{verdict['verdict']}")
    assert verdict["code"] == ref_tag, (
        f"{name}: code — crate {verdict['code']!r} != reference {ref_tag!r} "
        f"({verdict['message']!r})")
    assert verdict["message"] == ref_msg, (
        f"{name}: message — crate {verdict['message']!r} != reference {ref_msg!r}")


# ------------------------------------ the held-composition corpus (issue #346)
#
# `admit(source)` asks the STANDALONE question. Issue #346 added
# `admit_into(source, manifest)`, which folds the same G2/G3 legs over the UNION
# of a RUNNING composition's rows and the candidate — the shape an agent loop
# actually asks, and the one `bench/inprocess_gate_harness.py` already asks on
# py. It is driven here through the SAME standalone consumer, with `--into
# <manifest wire>`: the wire is computed below from the py side's own flattening
# of its own running composition, so a crate that ignored the parameter and
# re-derived a standalone verdict would DISAGREE rather than quietly agree.
#
# What the arm does, and what it deliberately does not, is measured here:
#
# * it REFUSES a candidate that collides with a key the running composition
#   already provides — `ambient_collision_*` — with the reference's own code and
#   message, verbatim; and
# * it does NOT resolve a `requires` against the running composition (that is the
#   reference type layer, a separate lane), so `requires_the_running_provider`
#   comes back a no-objection where the reference ADMITS. That entry is in the
#   corpus DELIBERATELY: it is the half that is still open, held here so the
#   distance stays visible instead of being papered over by a stub that answers
#   everything the same way.
#
# `ambient_collision_a` is the load-bearing entry: the reference ADMITS it
# standalone and REFUSES it into the running composition, so it is the case that
# can only pass if the manifest parameter is genuinely read.

HELD_RUNNING = """
service Store {
  fn get(key: Str) -> Str
}
service AppSvc {
  fn snapshot() -> Str
}
component Kv provides store: Store {
  provide store { fn get(key) = key }
}
component App requires store: Store provides app: AppSvc {
  provide app { fn snapshot() = store.get("x") }
}
"""

HELD_MANIFEST = manifest_wire(compile_source(HELD_RUNNING, "held.rvl"))

MANIFEST_CORPUS: list[tuple[str, str]] = [
    # The ambient collision the py gate refuses G2 and this gate must match: it
    # provides `store` in the shared realm, which `Kv` already provides. Its
    # `Store` carries the running provider's own surface, so no interface drift
    # is in play and the collision is the only verdict.
    ("ambient_collision_a", """
service Store {
  fn get(key: Str) -> Str
}
component Rogue provides store: Store {
  provide store { fn get(key) = key }
}
"""),
    # The same collision under a differently NAMED service: the conflict is on
    # the provision KEY, not on the interface's spelling.
    ("ambient_collision_b", """
service Narrow { fn get(key: Str) -> Str }
component Rogue provides store: Narrow {
  provide store { fn get(key) = key }
}
"""),
    # No collision: a fresh key. The reference admits it into the composition and
    # this gate raises no objection.
    ("clean_extension", """
service Extra { fn ping() -> Str }
component Add provides extra: Extra {
  provide extra { fn ping() = "p" }
}
"""),
    # THE OPEN HALF: the reference resolves `store` against the running `Kv`
    # provider and ADMITS this into the composition (it REFUSES it standalone).
    # This gate has no admission arm on its VERDICT surface, so it can only
    # decline to object - the remainder of docs/design/457 (T5/T6).
    ("requires_the_running_provider", """
service Cache { fn lookup(key: Str) -> Str }
component CacheLayer requires store: Store provides cache: Cache {
  provide cache { fn lookup(key) = store.get(key) }
}
"""),
    # ... and its twin, which is the half that HAS closed (docs/design/457 T4b):
    # the same shape calling an operation the running `Store` does not declare.
    # The reference refuses it INTO the composition and admits nothing; the crate
    # must now refuse it too, with the reference's own tag and message, which it
    # can do only by resolving the requirement against the running declaration
    # the wire's `:S,op,op` rows carry.
    ("calls_an_operation_the_running_service_lacks", """
service Cache { fn lookup(key: Str) -> Str }
component CacheMiss requires store: Store provides cache: Cache {
  provide cache { fn lookup(key) = store.nonexistent(key) }
}
"""),
    # G3 legs the manifest does not change: a component that requires a key it
    # provides itself, and a dependency cycle. Both must come back refused with
    # the reference's own tag and message, into the manifest as well as
    # standalone.
    ("self_requires", """
service Store { fn get(key: Str) -> Str }
component Odd provides odd: Store requires odd: Store {
  provide odd { fn get(key) = key }
}
"""),
    ("dependency_cycle", """
service A { fn a() -> Str }
service B { fn b() -> Str }
component CycleA provides a: A requires b: B {
  provide a { fn a() = "a" }
}
component CycleB provides b: B requires a: A {
  provide b { fn b() = "b" }
}
"""),
]


def _manifest_reference(source: str, base: dict) -> tuple[str, str]:
    """(tag, message) — ("", "") when the reference ADMITS this program INTO the
    composition. The same call `revl.gate.admit_into` makes, with the refusal
    rendered in the gate's guarantee vocabulary; a G2 conflict carries no
    `RevlError.code` for `_classify` to be replaced by."""
    try:
        compile_source(source, "gate-crate.rvl", manifest=dict(base))
        return ("", "")
    except RevlError as error:
        return (oracle._classify(error), error.message)


def _py_admit_into(source: str, base: dict) -> bool:
    """Does the PUBLIC `revl.gate.admit_into` verb admit this program INTO the
    composition? Asked of the verb itself, not of a re-derivation of its two
    calls, so the corpus is held against what an embedder would actually call."""
    from revl import gate as py_gate

    return py_gate.admit_into(source, dict(base)).admitted


def _crate_into_verdicts(binary: Path, sources: list[str],
                         manifest: str) -> list[dict]:
    """One process, one manifest, one verdict per source — the crate's manifest
    arm, driven from the standalone binary exactly as an embedder would."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    run = subprocess.run([str(binary), "--into", manifest],
                         input="\0".join(sources), text=True,
                         capture_output=True, timeout=900, env=env, check=False)
    assert run.returncode == 0, (
        "the consumer binary exited nonzero on the manifest arm:\n"
        + (run.stderr or run.stdout or "")[-4000:])
    lines = [line for line in run.stdout.splitlines() if line.strip()]
    assert len(lines) == len(sources), (
        f"expected {len(sources)} manifest-arm verdicts, got {len(lines)}")
    return [json.loads(line) for line in lines]


@pytest.fixture(scope="module")
def manifest_agreement(consumer) -> list[tuple[str, str, dict]]:
    """(name, source, crate manifest-arm verdict) for the whole held-composition
    corpus, computed once — the consumer binary is invoked a single time."""
    verdicts = _crate_into_verdicts(consumer, [src for _, src in MANIFEST_CORPUS],
                                    HELD_MANIFEST)
    return [(name, src, verdict)
            for (name, src), verdict in zip(MANIFEST_CORPUS, verdicts)]


def test_the_manifest_arm_issues_no_admission_either(manifest_agreement):
    """THE security clause, on the newer surface. `admit_into` answers a bigger
    question than `admit` — it is handed the world the candidate would join — so
    it is held to the same rule: no arm may read as an admission, on any corpus
    program. A refusal here is an inconvenience; an admission is the hole."""
    offenders = [(name, verdict) for name, _src, verdict in manifest_agreement
                 if verdict["admitted"] is not False
                 or verdict["verdict"] not in
                 ("refused", "no_objection", "outside_frontier")]
    assert not offenders, (
        "the crate's manifest arm produced something a consumer could read as an "
        "admission:\n  "
        + "\n  ".join(f"{name}: {verdict}" for name, verdict in offenders))


# ----------------------------------------- the service block (issue #346)
#
# The block is what turns the manifest admission arm from "only a candidate that
# declares nothing" into a real answer, so its wire is built the way an
# embedder's is - `revl.manifest_wire` over a composition the reference compiled
# - rather than spelled by hand here.

ENUMERATED_MANIFEST = manifest_wire(compile_source(HELD_RUNNING, "held.rvl"))
_FRESH_INTERFACE = "service Ledger {\n  fn append(row: Str) -> Int\n}\n"
_REDECLARED_INTERFACE = "service Store {\n  fn get(key: Str) -> Str\n}\n"

# Two more running compositions, so the matrix below is not one composition's
# accident: one that ISOLATES its provision into a realm (so `manifest_wire`
# renders the replacement wave's realm-bearing requirement row `C<k/r` beside the
# block) and one that declares no service at all.
REALMED_RUNNING = """
service Store {
  fn get(key: Str) -> Str
}
service AppSvc {
  fn snapshot() -> Str
}
component Kv provides store: Store {
  isolate store in realm("t1")
  provide store { fn get(key) = key }
}
component App requires store: Store provides app: AppSvc {
  isolate store in realm("t1")
  provide app { fn snapshot() = store.get("x") }
}
"""

BARE_RUNNING = """
component Solo {
  let n = effect Map.new() undo n.drop()
}
"""

# Interface-only candidates: the only family the arm can certify at all, chosen
# to straddle the rule - fresh names, redeclarations (identical and drifted), a
# name taken by a running COMPONENT or a provision KEY rather than a service, and
# aliases in each of those positions.
_INTO_MATRIX_CANDIDATES = (
    ("nothing", "// nothing to add\n"),
    ("fresh_service", "service Ledger {\n  fn append(row: Str) -> Int\n}\n"),
    ("fresh_services_two",
     "service Ledger {\n  fn append(row: Str) -> Int\n}\n"
     "service Clock {\n  fn now() -> Int\n}\n"),
    ("redeclare_identical", "service Store {\n  fn get(key: Str) -> Str\n}\n"),
    ("redeclare_drifted", "service Store {\n  fn get(key: Str) -> Int\n}\n"),
    ("redeclare_widened",
     "service Store {\n  fn get(key: Str) -> Str\n  fn extra() -> Int\n}\n"),
    ("redeclare_appsvc", "service AppSvc {\n  fn snapshot() -> Int\n}\n"),
    ("name_of_a_component", "service Kv {\n  fn f() -> Int\n}\n"),
    ("name_of_a_key", "service store {\n  fn f() -> Int\n}\n"),
    ("alias_only", "type Key = Str\n"),
    ("alias_of_a_running_service", "type Store = Str\n"),
    ("alias_and_service",
     "type Key = Str\nservice Ledger {\n  fn append(row: Key) -> Int\n}\n"),
)


def test_the_service_block_is_on_the_wire_the_reference_renders():
    """The block is the projection's, not the test's: `manifest_wire` renders the
    `!services` header and one `:S,op,op` row per service the compiled
    composition declares, in declaration order, carrying each service's own
    operations and — for a PLAIN operation — each operation's own declared
    parameter list AND declared return (issue #346). A hand-spelled wire here
    would let the two sides agree on a shape neither produces."""
    assert ENUMERATED_MANIFEST.endswith(
        ";!services;:Store,get(key:Str):Str;:AppSvc,snapshot():Str"), \
        ENUMERATED_MANIFEST
    assert ENUMERATED_MANIFEST.startswith(
        "Kv/store/;App/app/;App<store"), ENUMERATED_MANIFEST


def test_a_fresh_interface_is_admitted_into_an_enumerated_composition(consumer):
    """THE admission the service block buys (issue #346).

    A candidate declaring a service the running composition does NOT declare has
    no running toucher for the reference's compatibility relation to protect, so
    the reference admits it INTO the composition. With the running names on the
    wire the crate can see that and admit it too - and this is an admission the
    crate did not issue before, so the reference's own answer is asserted beside
    it rather than assumed.

    The SAME bytes against the SAME composition described WITHOUT the block stay
    withheld, which is what proves the block is read rather than the rule
    loosened."""
    base = compile_source(HELD_RUNNING, "held.rvl")
    assert _py_admit_into(_FRESH_INTERFACE, base) is True, (
        "the reference must ADMIT this candidate into the running composition; "
        "if that changed, the crate must not admit it either")

    into = _crate_verdicts(consumer, [_FRESH_INTERFACE],
                           "--admission-into", ENUMERATED_MANIFEST)
    assert into[0]["admitted"] is True, (
        "a candidate whose declarations are all fresh must be admitted into an "
        f"enumerated composition: {into[0]}")
    assert into[0] == {"verdict": "admitted", "admitted": True, "code": None,
                       "message": None}, (
        "an issued admission must be `revl.gate`'s admission wire verbatim: "
        f"{into[0]}")

    unenumerated = _crate_verdicts(consumer, [_FRESH_INTERFACE],
                                   "--admission-into",
                                   "Kv/store/;App/app/;App<store")
    assert unenumerated[0]["admitted"] is False, (
        "without the service block the wire makes no claim about the running "
        f"services, so the same candidate must be withheld: {unenumerated[0]}")


def test_a_redeclared_interface_is_withheld_from_an_enumerated_composition(consumer):
    """The half the block does NOT close, held so it cannot be closed by guessing.

    A candidate redeclaring a service the composition already declares is gated
    by the reference on the compatibility relation the type layer decides. The
    wire carries the NAME, not the shape, so even a byte-identical redeclaration
    is withheld here: "identical" is not a question this gate can ask."""
    base = compile_source(HELD_RUNNING, "held.rvl")
    # the reference ADMITS this one - an identical redeclaration drifts from
    # nothing - so the withholding below is the crate being conservative, not the
    # crate agreeing.
    assert _py_admit_into(_REDECLARED_INTERFACE, base) is True

    into = _crate_verdicts(consumer, [_REDECLARED_INTERFACE],
                           "--admission-into", ENUMERATED_MANIFEST)
    assert into[0]["admitted"] is False, (
        "a redeclaration of a running service must stay withheld until the type "
        f"layer can decide it: {into[0]}")
    assert into[0]["verdict"] == "no_objection", into[0]


def test_the_block_and_the_replacement_wave_rows_on_one_wire(consumer):
    """The interaction the two item-186 additions create, which neither addition
    tested on its own.

    A wire carrying the replacement wave's REALM-BEARING requirement rows and the
    service block still certifies: the surface reads `C<k/r` per (key, realm)
    rather than tripping over the `/`. A wire carrying a WITHDRAWAL row does NOT,
    block or no block - the fold decides a withdrawal in full, and re-deriving
    which provisions survive it here would be a second implementation of that
    reasoning."""
    realmed = compile_source(REALMED_RUNNING, "realmed.rvl")
    wire = manifest_wire(realmed)
    assert "App<store/t1" in wire.split(";"), wire
    assert "!services" in wire.split(";"), wire
    assert _py_admit_into(_FRESH_INTERFACE, realmed) is True

    into = _crate_verdicts(consumer, [_FRESH_INTERFACE], "--admission-into", wire)
    assert into[0]["admitted"] is True, (
        "a realm-bearing requirement row must not cost the arm its answer: "
        f"{into[0]}")

    withdrawn = manifest_wire(realmed, replacing=("Kv",))
    assert withdrawn.split(";")[-1] == "-Kv", withdrawn
    declined = _crate_verdicts(consumer, [_FRESH_INTERFACE],
                               "--admission-into", withdrawn)
    assert declined[0]["admitted"] is False, (
        f"a wire carrying a withdrawal row must be declined: {declined[0]}")


def test_a_malformed_service_block_is_never_admitted_into(consumer):
    """Every way the block can be wrong fails CLOSED. A `:S` row nobody claimed
    with a header, a doubled header, a duplicate name, a name that is not one -
    each of them is a wire this gate will not admit against, rather than one it
    reads optimistically."""
    silent = "// nothing to add\n"
    for wire in ("Kv/store/;:Store",
                 "Kv/store/;!services;:Store;!services;:AppSvc",
                 "Kv/store/;!services;:Store;:Store",
                 "Kv/store/;!services;:9bad",
                 "Kv/store/;!services;:",
                 "Kv/store/;!services;:A/b",
                 "Kv/store/;!service;:Store"):
        got = _crate_verdicts(consumer, [silent], "--admission-into", wire)
        assert got[0]["admitted"] is False, f"{wire}: {got[0]}"


def test_an_oversized_service_block_is_declined_rather_than_decided(consumer):
    """The block costs rows, and the row bound is a FAIL-CLOSED bound: the fold
    consumes a stack frame per row, so a wire past `MANIFEST_ROW_LIMIT` is
    declined rather than folded. A composition large enough for its service block
    to cross that line therefore loses the arm's answer, which is the direction
    this gate is allowed to err in - it must never gain an admission by it."""
    limit = _generated_manifest_row_limit()
    wire = ";".join(["Kv/store/", "!services"]
                    + [f":S{i}" for i in range(limit)])
    assert len(wire.split(";")) > limit
    got = _crate_verdicts(consumer, ["// nothing to add\n"],
                          "--admission-into", wire)
    assert got[0]["admitted"] is False, got[0]
    assert got[0]["verdict"] == "outside_frontier", got[0]


def test_the_manifest_admission_arm_never_overclaims(consumer):
    """THE release-blocking direction, on the arm the service block widened.

    Every (running composition, candidate) pair in the matrix is asked of BOTH
    tiers: the crate's `issue_admission_into` over the wire `manifest_wire`
    renders, and the reference's `revl.gate.admit_into` over the compiled
    composition itself. An admission the reference does not make is a host
    running code the reference never admitted, and there is no allowance for one.

    The matrix straddles the rule deliberately: fresh names, a redeclaration that
    drifts and one that does not, a service named after a running COMPONENT or
    provision KEY rather than a running service, and aliases in each position,
    across a plain composition, one that isolates into a realm (so the wave's
    `C<k/r` rows ride beside the block), and one that declares no service. It
    also asserts the arm FIRES, so a regression to "admit nothing" reds here
    rather than passing quietly.
    """
    from revl import gate as py_gate

    overclaims = []
    admitted = 0
    for running_src in (HELD_RUNNING, REALMED_RUNNING, BARE_RUNNING):
        base = compile_source(running_src, "running.rvl")
        wire = manifest_wire(base)
        assert "!services" in wire.split(";"), wire
        sources = [src for _, src in _INTO_MATRIX_CANDIDATES]
        wires = _crate_verdicts(consumer, sources, "--admission-into", wire)
        for (name, src), got in zip(_INTO_MATRIX_CANDIDATES, wires):
            if got["admitted"] is not True:
                continue
            admitted += 1
            if py_gate.admit_into(src, dict(base)).admitted is not True:
                overclaims.append((name, running_src.split(chr(10))[1], got))
    assert not overclaims, (
        "the crate ADMITTED a candidate INTO a composition the reference does "
        "not admit it into:\n  "
        + "\n  ".join(f"{n} (into {r}): {g}" for n, r, g in overclaims))
    assert admitted >= 12, (
        "the manifest admission arm fired on too few pairs to have measured "
        f"anything ({admitted}); a gate that admits nothing must not pass here")


def test_the_manifest_arm_resolves_a_requirement_against_the_running_service(
        manifest_agreement):
    """The half of issue #346 that has closed (docs/design/457 T4b), as a
    POSITIVE claim rather than a clause inside the agreement sweep.

    `calls_an_operation_the_running_service_lacks` names a service its own text
    never declares and calls an operation the RUNNING `Store` never declares.
    Deciding it needs both halves of the wire's service block: the name, to
    resolve the requirement at all, and the operation list, to see that
    `nonexistent` is not on the running surface. A crate reading only the names
    could answer nothing here, which is what it did before this slice."""
    verdict = next(v for name, _src, v in manifest_agreement
                   if name == "calls_an_operation_the_running_service_lacks")
    assert verdict["verdict"] == "refused", verdict
    assert verdict["code"] == "A6", verdict
    assert verdict["message"] == (
        "`store.nonexistent` is not a method of service Store"), verdict
    assert verdict["admitted"] is False, verdict
    # ... and its twin, the SAME shape calling an operation the running service
    # DOES declare, is not refused: the rule resolves rather than blanket-refuses.
    twin = next(v for name, _src, v in manifest_agreement
                if name == "requires_the_running_provider")
    assert twin["verdict"] == "no_objection" and twin["code"] is None, twin


def test_every_manifest_refusal_is_a_real_reference_manifest_refusal(
        manifest_agreement):
    """The sound direction on the manifest arm: every refusal must be a real
    `revl.gate.admit_into` refusal with the same code and the same message,
    verbatim. A false alarm against a RUNNING composition is the expensive kind —
    it throws away a candidate the live system would have accepted."""
    base = compile_source(HELD_RUNNING, "held.rvl")
    false_alarms, tag_drift, message_drift = [], [], []
    refused = [name for name, _src, v in manifest_agreement
               if v["verdict"] == "refused"]
    assert refused, (
        "the manifest arm refused NOTHING in this corpus, so the sound direction "
        "is not exercised at all: the corpus must carry candidates the running "
        "composition genuinely conflicts with, or a manifest-ignoring stub would "
        "pass this test by refusing nothing")
    for name, src, verdict in manifest_agreement:
        if verdict["verdict"] != "refused":
            continue
        ref_tag, ref_msg = _manifest_reference(src, base)
        if ref_tag == "":
            false_alarms.append((name, verdict["code"], verdict["message"]))
            continue
        if verdict["code"] != ref_tag:
            tag_drift.append((name, verdict["code"], ref_tag))
        if verdict["message"] != ref_msg:
            message_drift.append((name, verdict["message"], ref_msg))
    assert not false_alarms, (
        "the crate's manifest arm REFUSED programs `revl.gate.admit_into` "
        "ADMITS:\n  "
        + "\n  ".join(f"{name}: {code} ({msg!r})"
                      for name, code, msg in false_alarms))
    assert not tag_drift, (
        "code drift on the manifest arm:\n  "
        + "\n  ".join(f"{name}: crate {c!r} != reference {r!r}"
                      for name, c, r in tag_drift))
    assert not message_drift, (
        "the manifest arm's message is not the reference's, verbatim:\n  "
        + "\n  ".join(f"{name}:\n    crate {c!r}\n    ref   {r!r}"
                      for name, c, r in message_drift))


def test_the_manifest_parameter_is_read_rather_than_ignored(manifest_agreement):
    """The positive claim, and the one a stub could not pass.

    At least one corpus program must be ADMITTED standalone by the reference and
    REFUSED by the reference when admitted against the running composition — and
    the crate's manifest arm must land on the refusal. A crate that ignored its
    manifest argument and returned the standalone verdict would be
    indistinguishable from this one everywhere else in the corpus, so this entry
    is what makes `admit_into` more than a renamed `admit`. The count of such
    entries is asserted, not just its presence, so deleting the case is a red
    rather than a silently weaker test."""
    base = compile_source(HELD_RUNNING, "held.rvl")
    contrast = []
    for name, src, verdict in manifest_agreement:
        standalone_tag, _ = _reference(src)
        into_tag, into_msg = _manifest_reference(src, base)
        if standalone_tag != "" or into_tag == "":
            continue
        contrast.append((name, into_tag, into_msg, verdict))
    assert len(contrast) >= 1, (
        "no corpus program distinguishes the standalone question from the "
        "manifest question, so this test would pass for a crate that ignored its "
        "manifest parameter: " + repr([n for n, _, _ in manifest_agreement]))
    for name, into_tag, into_msg, verdict in contrast:
        assert verdict["verdict"] == "refused", (
            f"{name}: the reference ADMITS it standalone and REFUSES it "
            f"{into_tag} into the running composition, but the crate's manifest "
            f"arm said {verdict['verdict']} — the manifest parameter is not "
            f"being read")
        assert verdict["code"] == into_tag, (
            f"{name}: crate {verdict['code']!r} != reference {into_tag!r}")
        assert verdict["message"] == into_msg, (
            f"{name}: crate {verdict['message']!r} != reference {into_msg!r}")
    # And the other direction is priced, never hidden: the entry the crate can
    # only decline to object to. If the self-host grows the type layer this
    # becomes an agreement and the assertion should be tightened, not dropped.
    open_half = [
        (name, verdict) for name, src, verdict in manifest_agreement
        if _reference(src)[0] != "" and _manifest_reference(src, base)[0] == ""
        and _py_admit_into(src, base)
    ]
    assert open_half, (
        "the corpus lost the requires-resolution case: without it this corpus "
        "would be claiming the whole manifest question is closed")
    for name, verdict in open_half:
        assert verdict["verdict"] == "no_objection" and verdict["code"] is None, (
            f"{name}: the crate cannot resolve a requires against the running "
            f"composition, so the only honest arm is a no-objection "
            f"(got {verdict['verdict']} {verdict['code']!r})")
        assert verdict["admitted"] is False, name


# ------------------------------------------- the measured type-layer gap

# Programs the REFERENCE refuses and the self-host gate raises no objection to.
# This is not a wish list: it is the measurement that decided the crate's
# surface. `selfhost/lower.rvl`'s `admit_src` decides the composition/guarantee
# layer (G1..G4, A1, PRELUDE, BAD) and runs no type layer at all, so a
# non-refusal from it can never mean "the reference would admit this" — which is
# why `Verdict` has no `Admitted` arm and `to_json` reports `admitted: false`
# everywhere. Kept as a live probe so the day the self-host grows the type layer,
# this test says so and the crate docs can be updated with it.
TYPE_LAYER_GAP = [
    # `("return type mismatch", 'fn f() -> Int { return "s" }')` headed this
    # list until the fn-body STATEMENT layer landed (docs/design/457 T3a): a
    # declared return is a checking position the walk now carries, so the crate
    # REFUSES it in the reference's own words and it is an agreement rather than
    # a gap. `test_the_gap_that_closed_is_an_agreement_now` below holds that,
    # so this list cannot go vacuous by attrition.
    # `("return arrow with no type", "fn f() -> { }")` left the list when the
    # statement grammar learned the reference's `type_` rule (issue #2396): the
    # crate now REFUSES it as a parse error in the reference's own words. A
    # parse refusal classifies as "OUT:" in the oracle and as BAD in the gate,
    # so it cannot be a `REJECTED_PROGRAMS` row (tag AND message must match
    # there); `test_the_arrow_gap_that_closed_is_a_parse_agreement_now` below
    # holds it instead.
    ("record literal missing a declared field",
     "type P = { x: Int }\nfn f() -> P { return { y: 1 } }"),
    # `("undeclared name in a body", "fn f() -> Int { return undefined_name }")`
    # headed this list until the name-RESOLUTION rule landed
    # (docs/design/457 §2.3): a name READ is resolved against the fn's scope and
    # the callable universe, so the crate REFUSES it under G1 in the reference's
    # own words. `test_the_read_gap_that_closed_is_an_agreement_now` below holds
    # that.
    # `("unknown service in provides", "component C provides s: S { }")` used to
    # sit here. It left when the gate learned the component header's
    # service-existence rule (docs/design/457 §2.4): the crate now REFUSES it in
    # the reference's own words, so it is an agreement and lives in the oracle's
    # `REJECTED_PROGRAMS`, where tag AND message are compared.
    # `("declared return, non-returning body", "fn f() -> Int { }")` left the
    # same way one slice later, when the gate learned returns-on-every-path
    # (docs/design/457 T3b). Its shapes are now rows of the oracle's
    # `REJECTED_PROGRAMS`, which `agreement` above runs the crate over.
]


@pytest.mark.parametrize("name,source", TYPE_LAYER_GAP,
                         ids=[n for n, _ in TYPE_LAYER_GAP])
def test_the_type_layer_gap_never_reads_as_an_admission(consumer, name, source):
    """The gap is real; what must never be real is a consumer reading past it."""
    assert _reference(source)[0] != "", (
        f"probe bug: the reference ADMITS {name}; this list is for programs it "
        f"refuses")
    verdict = _crate_verdicts(consumer, [source])[0]
    assert verdict["admitted"] is False
    assert verdict["verdict"] in ("no_objection", "outside_frontier"), (
        f"{name}: unexpected arm {verdict['verdict']}")
    if verdict["verdict"] == "no_objection":
        assert verdict["code"] is None


def test_the_gap_that_closed_is_an_agreement_now(consumer):
    """The other end of the list above. A return-type mismatch was the crate's
    worked example of the type-layer gap; the fn-body statement layer
    (docs/design/457 T3a) closed it, so the crate refuses it with the
    reference's tag AND sentence — and still issues no admission doing so."""
    source = 'fn f() -> Int { return "s" }'
    ref_code, ref_message = _reference(source)
    assert ref_code == "T1", ref_code
    verdict = _crate_verdicts(consumer, [source])[0]
    assert verdict["verdict"] == "refused"
    assert verdict["admitted"] is False
    assert verdict["code"] == ref_code
    assert verdict["message"] == ref_message


def test_the_arrow_gap_that_closed_is_a_parse_agreement_now(consumer):
    """`fn f() -> { }`, the last row of the list above, until the statement
    grammar ported the reference's `type_` rule (issue #2396). The reference
    refuses it at parse time; the crate refuses it under BAD with the
    reference's sentence, and still issues no admission doing so."""
    source = "fn f() -> { }"
    ref_code, ref_message = _reference(source)
    assert ref_code == "OUT:" + ref_message, ref_code
    assert ref_message == "expected a type, found '{'", ref_message
    verdict = _crate_verdicts(consumer, [source])[0]
    assert verdict["verdict"] == "refused"
    assert verdict["admitted"] is False
    assert verdict["code"] == "BAD"
    assert verdict["message"] == ref_message


def test_the_read_gap_that_closed_is_an_agreement_now(consumer):
    """The undeclared name READ, which headed the list above until the
    name-resolution rule (docs/design/457 §2.3) built the callable universe.
    The crate refuses it under the reference's own tag and sentence, and still
    issues no admission doing so — and a program that reads only DECLARED names
    is not refused, which is the direction the rule may not err in."""
    source = "fn f() -> Int { return undefined_name }"
    ref_code, ref_message = _reference(source)
    assert ref_code == "G1", ref_code
    verdict = _crate_verdicts(consumer, [source])[0]
    assert verdict["verdict"] == "refused"
    assert verdict["admitted"] is False
    assert verdict["code"] == ref_code
    assert verdict["message"] == ref_message
    declared = ("type Shape = Circle | Square\n"
                "fn g(n: Int) -> Int { return n }\n"
                "fn f(p: Int) -> Int {\n"
                "  let m = Map.new()\n"
                "  let s = Circle\n"
                "  return g(p)\n"
                "}\n")
    assert _reference(declared)[0] == ""
    assert _crate_verdicts(consumer, [declared])[0]["verdict"] != "refused"


# --------------------------------------------------------------- fail closed


def _generated_frontier() -> tuple[list[str], list[str], list[str], int]:
    """The three tables and the size bound the crate was GENERATED with, read
    out of `src/frontier.rs`.

    Read rather than hand-listed for a reason this test learned the hard way:
    the probes below used to name `.is_digit()` and `.str()`, item 391 ported
    both into `selfhost/lower.rvl`, the builtin row emptied, and the probes went
    on asserting a gap that had closed. A probe derived from the table cannot
    outlive the gap it probes."""
    src = (CRATE / "src" / "frontier.rs").read_text(encoding="utf-8")

    def table(name: str) -> list[str]:
        match = re.search(rf"{name}: &\[&str\] = &\[(.*?)\];", src, re.S)
        return re.findall(r'"([^"]+)"', match.group(1)) if match else []

    bound = re.search(r"MAX_SOURCE_BYTES: usize = (\d+);", src)
    return (table("EXCLUDED_KEYWORDS"), table("EXCLUDED_BUILTINS"),
            table("EXCLUDED_CAPABILITY_ROOTS"), int(bound.group(1)))


def _frontier_probes() -> list[tuple[str, str]]:
    """One probe per live frontier trigger. The size bound is always live; the
    three tables contribute a probe only while they have an entry. The two
    lexical ones are empty at this generation (the self-host lexes every
    reference keyword and lowers every reference stdlib builtin); the
    capability-root one is NOT, because the self-host runs none of item 521's
    admission rules and a no-objection there would be agreement by silence
    (design `docs/design/532-typed-computer-use.md` §9)."""
    keywords, builtins, roots, bound = _generated_frontier()
    probes = [("oversized source",
               "fn id(x: Int) -> Int { return x } " * (bound // 30 + 1))]
    if builtins:
        probes.append((f"excluded builtin {builtins[0]}",
                       f"fn f(x: Str) -> Bool {{ return x.{builtins[0]}() }}"))
    if keywords:
        probes.append((f"excluded keyword {keywords[0]}",
                       f"fn f() -> Int {{ {keywords[0]} }}"))
    for root in roots:
        probes.append((
            f"reserved capability root {root}",
            f"extern emission[{root}.observe] fn look(r: Str) -> Str\n"
            f"  = @py {{ return \"\" }}\n"))
    return probes


FRONTIER_PROBES = _frontier_probes()


@pytest.mark.parametrize("name,source", FRONTIER_PROBES,
                         ids=[n for n, _ in FRONTIER_PROBES])
def test_a_construct_outside_the_frontier_is_declined_not_admitted(
        consumer, name, source):
    """Fail closed at the frontier, proven from the consumer side."""
    verdict = _crate_verdicts(consumer, [source])[0]
    assert verdict["admitted"] is False, f"{name} must never read as admitted"
    assert verdict["verdict"] == "outside_frontier", (
        f"{name}: expected a frontier gap, got {verdict['verdict']} "
        f"({verdict['message']!r})")
    assert verdict["code"] == "FRONTIER"


def test_an_oversized_source_is_declined_not_decided(consumer):
    """A stack exhaustion in the deeply-recursive native front end ABORTS, and
    an abort cannot be turned back into a refusal — so a source above the bound
    is declined before it is ever handed to the gate."""
    meta = json.loads((CRATE / "GENERATED.json").read_text(encoding="utf-8"))
    big = "fn id(x: Int) -> Int { return x } " * 20_000
    assert len(big) > meta["max_source_bytes"]
    verdict = _crate_verdicts(consumer, [big])[0]
    assert verdict["admitted"] is False
    assert verdict["verdict"] == "outside_frontier"
    assert verdict["code"] == "FRONTIER"


# --------------------------------------------------------------- nesting bound
#
# The size bound above is not a nesting bound, and nesting is what the emitted
# front end spends stack on. Both probes here are far below `MAX_SOURCE_BYTES`
# and both used to take the process down: a rust stack overflow ABORTS, and
# `catch_unwind` cannot turn an abort back into a verdict, so an embedder got
# no answer, no log and no process. `selfhost/parser.rvl` now bounds its own
# descent and `admit_src` measures the bound ahead of the descent, which is
# what turns these from an abort into a refusal that names the limit.

_NESTING_PROBES = [
    # the descent's own shape: one level per bracket, a full pass down the
    # precedence ladder each time
    ("nested groups", "fn f() -> Int { return " + "(" * 500 + "1" + ")" * 500 + " }"),
    # read with a LOOP, so it costs the parser no stack — but it builds a tree
    # one level taller per operator, and every later walk over that tree
    # descends all of it
    ("operator spine", "fn f() -> Int { return " + "1 + " * 700 + "1 }"),
]


@pytest.mark.parametrize("name,source", _NESTING_PROBES,
                         ids=[n for n, _ in _NESTING_PROBES])
def test_a_deeply_nested_source_is_refused_rather_than_aborting(
        consumer, name, source):
    meta = json.loads((CRATE / "GENERATED.json").read_text(encoding="utf-8"))
    assert len(source) < meta["max_source_bytes"] // 10, (
        "the point of this probe is that it is far below the size bound")
    verdict = _crate_verdicts(consumer, [source])[0]
    assert verdict["admitted"] is False
    assert verdict["verdict"] == "refused", (
        f"{name}: expected a refusal, got {verdict['verdict']}")
    assert verdict["code"] == "BAD"
    # the refusal states the bound rather than describing a resource failure
    assert "nesting" in verdict["message"] and "200" in verdict["message"], (
        verdict["message"])


# ------------------------------------------------------------ manifest row bound
#
# The manifest is not a string the gate can scan and be done with: it is a
# `;`-separated wire that the fold consumes ONE STACK FRAME PER ROW, so the size
# bound above is not a bound on the fold. Measured against the crate as it was
# before this bound existed: `"A/b/;" * 20000` is 100 KB, well under
# `MAX_SOURCE_BYTES`, and took the process down with `fatal runtime error: stack
# overflow` (exit 134, `Abort trap: 6`) on a stock 8 MiB main thread; `";" * 2700`
# is 2.7 KB and took a 1 MiB thread down, which is the wasm module's default
# because the component build sets no `stack-size`; and the DEBUG profile the
# crate's own `cargo test` runs under went down at 20 000 rows too. A rust stack
# overflow ABORTS, and `catch_unwind` cannot turn an abort back into a verdict,
# so an embedder got no answer, no log and no process.
# `MANIFEST_ROW_LIMIT` counts the rows ahead of the parser and declines the wire
# with the same `outside_frontier` / `FRONTIER` shape the size bound uses.
#
# The wires below are deliberately INERT (`A/b/` names nothing a running
# composition could hold), so a wire under the bound stays `no_objection` and
# no probe here can pass by way of some unrelated refusal.

ROW_BOUND_PROBE_SOURCE = "fn id(x: Int) -> Int { return x }"


def _generated_manifest_row_limit() -> int:
    """The row bound the crate was GENERATED with, read out of `src/frontier.rs`
    for the same reason `_generated_frontier` reads the lexical tables: a probe
    derived from the bound cannot outlive the bound it probes."""
    src = (CRATE / "src" / "frontier.rs").read_text(encoding="utf-8")
    match = re.search(r"MANIFEST_ROW_LIMIT: usize = (\d+);", src)
    assert match, "the crate ships no manifest row bound in `src/frontier.rs`"
    return int(match.group(1))


def test_a_manifest_over_the_row_bound_is_declined_not_decided(consumer):
    """The refusal that keeps the fold from taking the host down, proven from
    the consumer side. The wire is a few KB, so the size bound cannot be what
    declines it."""
    limit = _generated_manifest_row_limit()
    meta = json.loads((CRATE / "GENERATED.json").read_text(encoding="utf-8"))
    manifest = ";".join(["A/b/"] * (limit + 1))
    assert len(manifest) < meta["max_source_bytes"] // 10, (
        "the point of this probe is that it is far below the size bound")
    verdict = _crate_into_verdicts(consumer, [ROW_BOUND_PROBE_SOURCE],
                                   manifest)[0]
    assert verdict["admitted"] is False
    assert verdict["verdict"] == "outside_frontier", (
        f"expected the fold to be declined by the row bound, got "
        f"{verdict['verdict']} ({verdict['message']!r})")
    assert verdict["code"] == "FRONTIER"
    # The refusal names the bound and the count, rather than describing a
    # resource failure an embedder could not act on.
    assert str(limit) in verdict["message"], verdict["message"]
    assert str(limit + 1) in verdict["message"], verdict["message"]
    assert "row" in verdict["message"], verdict["message"]


def test_a_manifest_that_used_to_take_the_host_down_is_declined_not_risked(
        consumer):
    """The unreduced wire: the row count the pre-fix crate aborted on. It has to
    come back as a verdict, because there is no recovering from the alternative
    - a refused manifest costs a denial, an aborted one costs the process."""
    limit = _generated_manifest_row_limit()
    rows = 20_500
    assert rows > limit
    manifest = ";".join(["A/b/"] * rows)
    assert len(manifest) < json.loads(
        (CRATE / "GENERATED.json").read_text(encoding="utf-8"))["max_source_bytes"]
    verdict = _crate_into_verdicts(consumer, [ROW_BOUND_PROBE_SOURCE],
                                   manifest)[0]
    assert verdict["admitted"] is False
    assert verdict["verdict"] == "outside_frontier", verdict
    assert verdict["code"] == "FRONTIER"
    assert str(rows) in verdict["message"], verdict["message"]


def test_a_manifest_at_or_under_the_row_bound_is_still_folded(consumer):
    """Non-vacuity in the other direction: a ceiling, not a wall. The wire at
    the bound is decided exactly as an empty manifest is, which is the standalone
    gate - so an embedder that hands over a large-but-bounded composition does
    not lose the arm."""
    limit = _generated_manifest_row_limit()
    for rows, label in ((limit, "at the bound"), (limit // 2, "under the bound")):
        manifest = ";".join(["A/b/"] * rows)
        verdict = _crate_into_verdicts(consumer, [ROW_BOUND_PROBE_SOURCE],
                                       manifest)[0]
        assert verdict["admitted"] is False, label
        assert verdict["verdict"] == "no_objection", (
            f"{rows} rows ({label}) must still be folded, got {verdict}")
        assert verdict["code"] is None, label


def test_ill_formed_sources_are_refused_not_waved_through(consumer):
    """The native front end refuses what it cannot parse; nothing in the shim
    may soften that into a wave-through. Checked against the reference rather
    than against an assumption — the empty program, for instance, is a valid
    empty composition and BOTH gates admit it, which is the agreement this test
    is for."""
    unparseable = ["@@@ not revl @@@", "fn (((", "component {",
                   "service S { fn op("]
    for source, verdict in zip(unparseable, _crate_verdicts(consumer, unparseable)):
        assert _reference(source)[0] != "", f"probe bug: reference admits {source!r}"
        assert verdict["verdict"] == "refused", (
            f"{source!r}: the native front end must refuse what it cannot parse, "
            f"got {verdict['verdict']}")
        assert verdict["code"] == "BAD", source
    # The empty program is a valid EMPTY composition: the reference admits it and
    # the crate has nothing to refuse. Both agree, and neither calls it more than
    # that.
    assert _reference("")[0] == ""
    assert _crate_verdicts(consumer, [""])[0]["verdict"] == "no_objection"


# ------------------------------------------------------------ version surface


def test_the_consumer_reads_the_frontier_the_crate_was_generated_with(consumer):
    """`gate_version().frontier` is what lets an embedder — and item 337's seam
    re-admission — detect that two gates cover different surfaces before
    trusting their agreement. It must be the id the generator stamped."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    run = subprocess.run([str(consumer), "--version"], text=True,
                         capture_output=True, timeout=120, env=env, check=False)
    assert run.returncode == 0, run.stderr
    reported = json.loads(run.stdout.strip())
    meta = json.loads((CRATE / "GENERATED.json").read_text(encoding="utf-8"))
    # build.rs computes the identity when cargo builds the crate (issue
    # #1768); the generator computes it the same way. This is the assertion
    # that holds the two equal, on a real cargo build.
    generator = load_by_path("revl_build_gate_crate_identity",
                             ROOT / "tools" / "build_gate_crate.py")
    assert reported["frontier"] == generator.frontier_id(
        generator.crate_identity(CRATE))
    assert meta["frontier"] == "selfhost-admit:<identity>"
    assert reported["api"] == meta["gate_api_version"]
    assert reported["language"] == meta["language_version"]
    assert reported["layer"] == meta["covered_layer"]
    assert "NOT the reference type layer" in reported["layer"], (
        "the version surface must say out loud which layer this gate does not "
        "decide, or a consumer will read a no-objection as an admission")


# Issue #1449: `cargo test` in crates/revl-gate, compile-dominated. Measured
# 36.5s with a cold target directory at load average 4; a loaded machine
# multiplies that past the hook's 60s default.
@pytest.mark.timeout(600)
def test_the_crate_ships_its_own_cargo_tests(consumer, cargo_target_dir):
    """`cargo test` inside the crate is the no-Python half of the evidence: the
    self-host's own in-file `test` blocks run natively there, alongside the
    shim's fail-closed assertions. Driven here so a red in the crate's suite is
    a red in this repo's suite."""
    tested = _cargo("test", CRATE, "--target-dir", str(cargo_target_dir))
    assert tested.returncode == 0, (
        "cargo test failed inside crates/revl-gate:\n"
        + (tested.stderr or tested.stdout or "")[-4000:])


# ------------------------------------------------- the compile_to exit clause
#
# Item 332's exit test has TWO halves and the same standalone binary drives
# both: the admit half above (`admit` verdict == `revl compile`, byte-exact on
# the covered corpus), and the compile half here — "`compile_to(source, tier)`
# is byte-identical to the reference on the covered corpus".
#
# The compile half is STAGE 4 and still not landed, but the reason has moved.
# Roadmap item 146 condition 4 generated `selfhost/emit_rust.rvl` INTO the crate,
# and it emits the reference's bytes from a reference-produced IR document
# (`test_emit_ir_is_byte_identical_to_the_reference`, below). `compile_to` takes
# revl SOURCE, so it needs a native FRONTEND as well, and the self-host's
# `lower_to_ir` is behind the reference's (item 391). `selfhost/emit_py.rvl` is
# blocked one step earlier: its helper externs are `@py`-only, so no py emitter
# can be in the crate at all. `compile_to` therefore still fails closed on every
# input. Two things are held here rather than left to prose:
#
#   * the SECURITY half, hard: over the covered corpus, on both tiers the crate
#     can name, `compile_to` never returns an emission — it fails closed with a
#     verdict that reads `admitted:false`, so a consumer can never receive
#     target source this crate did not actually produce from the reference;
#   * the byte-identity half, as a strict xfail: the day a native emitter lands,
#     the crate's output must equal the reference's, and the xfail flips to an
#     XPASS (a red) that forces this clause to be turned into a live assertion.


def _crate_compiles(binary: Path, tier: str, sources: list[str]) -> list[dict]:
    """Run every source through the crate's `compile_to` for `tier` in ONE
    process; return the parsed `{ok, output, error}` records, in order."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    run = subprocess.run([str(binary), "--compile", tier],
                         input="\0".join(sources), text=True,
                         capture_output=True, timeout=900, env=env, check=False)
    assert run.returncode == 0, (
        "the consumer binary exited nonzero on --compile:\n"
        + (run.stderr or run.stdout or "")[-4000:])
    lines = [line for line in run.stdout.splitlines() if line.strip()]
    assert len(lines) == len(sources), (
        f"expected {len(sources)} compile records, got {len(lines)}")
    return [json.loads(line) for line in lines]


# The tiers the crate's `compile_to` can name (its `Tier` enum). The reference
# emits far more; these two are the crate's own surface, so they are what the
# exit clause is held over.
_CRATE_TIERS = ("py", "rust")

# The covered corpus for the compile half is the ACCEPTED programs: a program
# the reference REFUSES has no emission to be byte-identical to.
_ACCEPTED_CORPUS = [src for _name, src in oracle.ACCEPTED_PROGRAMS]


@pytest.mark.parametrize("tier", _CRATE_TIERS)
def test_compile_to_fails_closed_over_the_covered_corpus(consumer, tier):
    """The always-valid, security-relevant half of the compile clause: the
    crate emits NOTHING it did not produce from the reference. Today that means
    it emits nothing at all, and this holds that over the whole covered corpus
    from the consumer side — `ok` false, no `output`, and a verdict that reads
    `admitted:false` on the wire."""
    records = _crate_compiles(consumer, tier, _ACCEPTED_CORPUS)
    offenders = []
    for src, record in zip(_ACCEPTED_CORPUS, records):
        error = record.get("error")
        if (record["ok"] is not False
                or record["output"] is not None
                or error is None
                or error.get("admitted") is not False):
            offenders.append((src[:60], record))
    assert not offenders, (
        "the crate's compile_to did not fail closed on the covered corpus "
        f"(tier {tier}); a consumer could receive an emission the crate did not "
        "produce from the reference:\n  "
        + "\n  ".join(f"{src!r}: {record}" for src, record in offenders))


# One representative accepted program the reference emits on both crate tiers.
# Pinned small so, once a native emitter exists, the byte comparison is legible.
_BYTE_IDENTITY_PROBE = "fn id(x: Int) -> Int { return x }"


@pytest.mark.parametrize("tier", _CRATE_TIERS)
@pytest.mark.xfail(strict=True, reason=(
    "item 332 Stage 4 / item 146 condition 4: the native rust EMITTER is now "
    "generated into the crate and emits the reference's bytes (see "
    "test_emit_ir_is_byte_identical_to_the_reference), but `compile_to` takes "
    "revl SOURCE and so needs a native FRONTEND too. The self-host's "
    "`lower_to_ir` is behind the reference's (item 391) — pinned byte-exact "
    "only on tests/test_selfhost_compile.py's RUST_FUNCTION_DOCS + "
    "RUST_COMPONENT_DOCS, far narrower than this corpus — so the crate refuses "
    "rather than hand back an emission it cannot back. The py tier is blocked "
    "one step earlier: selfhost/emit_py.rvl's helper externs are @py-only. When "
    "a native frontend lands this XPASSES, reddening the strict xfail so the "
    "clause is turned live."))
def test_compile_to_is_byte_identical_to_the_reference(consumer, tier):
    """The byte-identity half of item 332's exit test, held as a strict xfail
    tripwire. The reference is `revl.gate.compile_to` (the reference emitters);
    the crate must, once it emits at all, produce the same bytes."""
    from revl.gate import compile_to as reference_compile_to  # noqa: PLC0415

    reference = reference_compile_to(_BYTE_IDENTITY_PROBE, tier)
    record = _crate_compiles(consumer, tier, [_BYTE_IDENTITY_PROBE])[0]
    assert record["ok"] is True, (
        f"the crate did not emit on tier {tier}: {record.get('error')}")
    assert record["output"] == reference.output, (
        f"tier {tier}: crate emission diverges from the reference")


# --------------------------------------------- the native emitter (item 146)
#
# Roadmap item 146 condition 4: `selfhost/emit_rust.rvl` is generated INTO this
# crate, so a caller holding a reference-produced interchange IR document can
# emit rust natively — no Python, no reference compiler, no cordis runtime.
#
# `compile_to` above still fails closed because it takes revl SOURCE and would
# need a native FRONTEND as well. `emit_ir` is the half that does not: the
# emitter is held to the reference over the SAME corpus its own byte-exact
# oracle uses — the explicit declaration at
# tests/test_selfhost_emit_rust.py::CORPUS, which is the port's coverage
# contract (37 documents over this very directory, each with a scope comment).
#
# `selfhost/emit_rust.rvl` is a documented SUBSET emitter: its docstring
# enumerates the surfaces deliberately OUT, deferred to the remaining Rust
# Path B slices. So "every document in the fixture directory" is not a contract
# the port can meet. #1159 extended `backends/rust/emit.py` with the loop-read
# reuse analysis and added `loop_moves.rvl` to this directory for the
# REFERENCE's corpus without advancing the port. A document outside the
# declaration is therefore not asserted byte-identical; it is RECORDED in the
# shrink-only ratchet below, so a new divergence still reds and covering one is
# a deliberate edit to that record.
#
# Byte-exact emit under CPython does not show the emitted emitter RUNS (the
# item-266 lesson, one level up), and building it does not either (#1121). This
# drives the shipped crate, from a consumer binary, over the whole corpus.

_EMIT_CORPUS_DIR = ROOT / "tests" / "fixtures" / "emit_rust_corpus"
_EMIT_CORPUS_DIVERGENCES = (
    ROOT / "tests" / "fixtures" / "selfhost_emit_corpus_divergences.json")


def _crate_emits(binary: Path, tier: str, documents: list[str]) -> list[dict]:
    """Run every IR document through the crate's `emit_ir` for `tier` in ONE
    process; return the parsed `{ok, output, error}` records, in order."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    run = subprocess.run([str(binary), "--emit-ir", tier],
                         input="\0".join(documents), text=True,
                         capture_output=True, timeout=900, env=env, check=False)
    assert run.returncode == 0, (
        "the consumer binary exited nonzero on --emit-ir:\n"
        + (run.stderr or run.stdout or "")[-4000:])
    lines = [line for line in run.stdout.splitlines() if line.strip()]
    assert len(lines) == len(documents), (
        f"expected {len(documents)} emit records, got {len(lines)}")
    return [json.loads(line) for line in lines]


def _reference_rust_emitter():
    """`backends/rust/emit.py`, loaded by path the way the backends' own tests
    load it, so the comparison is against the emitter under test."""
    module = load_by_path(
        "revl_rust_emit_for_gate_crate",
        ROOT / "backends" / "rust" / "emit.py")
    return module


def _declared_emit_corpus() -> set[str]:
    """The port's own coverage declaration — `test_selfhost_emit_rust.py::
    CORPUS`, read from the file rather than restated here, so the crate oracle
    and the port's byte-exact oracle cannot drift apart."""
    module = load_by_path(
        "revl_selfhost_emit_rust_declaration",
        ROOT / "tests" / "test_selfhost_emit_rust.py")
    declared = set(module.CORPUS)
    assert declared, "the port declares no covered corpus"
    return declared


def _recorded_emit_divergences() -> set[str]:
    """The documents the crate is KNOWN not to emit byte-identically, i.e. those
    outside the port's declared corpus. SHRINK ONLY — see the fixture."""
    return set(json.loads(_EMIT_CORPUS_DIVERGENCES.read_text(encoding="utf-8"))["diverged"])


def test_emit_ir_is_byte_identical_to_the_reference(consumer):
    """The crate's `emit_ir(document, rust)` is `backends/rust/emit.py`, byte
    for byte, over every document the port declares it covers.

    The reference frontend stages each document's IR; the reference backend
    emits from it; the crate emits from the same JSON text. The frontier this
    crate is limited by is the self-host FRONTEND, and no frontend is in this
    path — but the EMITTER embedded in the crate is itself a declared subset of
    the reference, so the compared corpus is that declaration
    (`test_selfhost_emit_rust.py::CORPUS`).

    A fixture document outside the declaration is not silently skipped: the set
    of documents that diverge must equal the recorded gap exactly, so a
    divergence inside the declaration fails, a new one outside it fails, and a
    recorded one that starts matching fails as a stale record.
    """
    from revl import compile_files  # noqa: PLC0415

    rustemit = _reference_rust_emitter()
    declared = _declared_emit_corpus()
    recorded = _recorded_emit_divergences()
    assert recorded.isdisjoint(declared), (
        "selfhost_emit_corpus_divergences.json lists documents the port "
        "DECLARES it covers, so it cannot record them as a gap: "
        f"{sorted(recorded & declared)}")
    paths = sorted(_EMIT_CORPUS_DIR.glob("*.rvl"))
    assert paths, f"the emit corpus is empty at {_EMIT_CORPUS_DIR}"
    names = {path.name for path in paths}
    assert declared <= names, (
        "the port declares documents this directory does not hold: "
        f"{sorted(declared - names)}")

    documents, expected = [], []
    for path in paths:
        ir = compile_files([str(path)])
        documents.append(json.dumps(ir))
        expected.append(rustemit.emit(ir))

    records = _crate_emits(consumer, "rust", documents)
    offenders, diverged = [], set()
    for path, want, record in zip(paths, expected, records):
        if record["ok"] is not True:
            diverged.add(path.name)
            offenders.append(f"{path.name}: refused {record.get('error')}")
        elif record["output"] != want:
            diverged.add(path.name)
            offenders.append(
                f"{path.name}: diverged (reference {len(want)} bytes, "
                f"crate {len(record['output'] or '')})")
    assert diverged == recorded, (
        f"the crate's native emitter diverged on {len(diverged)} of "
        f"{len(paths)} documents: {sorted(diverged)}; "
        f"selfhost_emit_corpus_divergences.json records {sorted(recorded)}. "
        "A divergence INSIDE the port's declared corpus is a defect, one "
        "outside it is the recorded gap, and a recorded gap that no longer "
        "diverges is a stale record to delete.\n  "
        + "\n  ".join(offenders[:20]))

    # non-vacuity: the same comparison, against an expectation off by one byte.
    # A byte comparison that cannot fail is not evidence.
    probe = next(i for i, path in enumerate(paths) if path.name in declared)
    assert records[probe]["ok"] is True
    assert records[probe]["output"] == expected[probe]
    assert records[probe]["output"] != expected[probe] + "X"


def test_emit_ir_fails_closed_outside_what_it_can_back(consumer):
    """The security half of the emitter arm, from the consumer side: the py
    tier, a document the IR boundary refuses, and a document that is not JSON
    all come back as a refusal reading `admitted:false` with no `output`.

    An emission this crate did not produce from a document it decoded is exactly
    what must never reach a caller.
    """
    from revl import compile_files  # noqa: PLC0415

    ir = json.dumps(compile_files([str(sorted(_EMIT_CORPUS_DIR.glob("*.rvl"))[0])]))
    # the py tier has no emitter in this crate at all
    py_record = _crate_emits(consumer, "py", [ir])[0]
    assert py_record["ok"] is False and py_record["output"] is None
    assert py_record["error"]["admitted"] is False

    bad = ['{"ir_version": 3, "no_such_field": 1}', "not json at all", ""]
    for record in _crate_emits(consumer, "rust", bad):
        assert record["ok"] is False, record
        assert record["output"] is None, record
        assert record["error"]["admitted"] is False, record


# ------------------------------------------------- the census's fast engine


# Issue #1449: inherently slow, and the hook's 60s default cannot hold it.
# Profiled: building the fast engine (compile `selfhost/lower.rvl`, emit it to
# python) about 12s, running it over the 923-program census corpus about 24s,
# and the crate over the same corpus, plus the consumer's cargo build when
# this is the first test to ask for it (19-26s). Measured 75s alone (19s
# setup, 56s call) at load average 5 and 57-148s inside a module run; about
# 120s alone was reported on a loaded machine. Every part is per-program work
# over the whole corpus, not something another test already computed.
@pytest.mark.timeout(600)
def test_the_census_fast_engine_answers_what_the_crate_answers(consumer):
    """`tools/gate_reference_census.py` runs on every PR through the frontend
    job, where there is no cargo. It gets its verdicts from the self-host
    emitted to PYTHON behind a python mirror of the crate's frontier guard —
    cheap, and worth nothing if it can disagree with the crate it stands in for.

    So the two engines are driven over the census corpus here, in the one job
    that has a rust toolchain, and every verdict must match: same arm, same
    code, same message. A divergence means the cheap gate on every PR is
    measuring something other than the artifact that ships.
    """
    census = load_by_path(
        "gate_reference_census",
        ROOT / "tools" / "gate_reference_census.py")

    cases = [(cid, src) for cid, src in census.load_corpus(oracle)
             if cid not in _CROSS_CHECK_EXCLUSIONS]
    skipped = sorted(_CROSS_CHECK_EXCLUSIONS)
    print(f"cross-check over {len(cases)} programs; "
          f"{len(skipped)} excluded for cost (#333): {', '.join(skipped)}")
    sources = [src for _, src in cases]
    fast = list(census.SelfhostEngine().verdicts(sources))
    # The census asks the crate the ADMISSION question (issue #346), because
    # that is the surface whose `false-admission` bucket is the release blocker.
    # `issue_admission` is the verdict wire verbatim wherever it withholds, so
    # this is the refusal comparison plus the admission one, in one pass.
    crate = _crate_verdicts(consumer, sources, "--admission")

    mismatches = []
    for (case_id, _src), got, want in zip(cases, fast, crate):
        kind, payload = got
        if kind == "refused":
            mine = ("refused", payload[0], payload[1])
        elif kind == "admitted":
            # An ISSUED admission. Its wire carries no code and no message, so
            # the comparison is the arm alone — and the arm is the whole claim:
            # the cheap engine must admit exactly what the crate admits, or the
            # census's release-blocking bucket is measuring a different gate.
            mine = ("admitted", None, None)
        elif kind == "no_objection":
            mine = ("no_objection", "", "")
        elif kind == "frontier":
            mine = ("outside_frontier", None, None)
        else:
            # a python-only outcome (`RecursionError`, a wrapped index): the
            # emitted rust does not share python's recursion limit, so these are
            # not comparable and the census does not baseline them either
            continue
        theirs = (want["verdict"], want.get("code", ""), want.get("message", ""))
        if mine[0] != theirs[0]:
            mismatches.append(f"{case_id}: census {mine[0]}, crate {theirs[0]}")
        elif mine[0] == "refused" and mine[1:] != theirs[1:]:
            mismatches.append(
                f"{case_id}: census {mine[1:]!r}, crate {theirs[1:]!r}")
        elif mine[0] == "admitted" and want.get("admitted") is not True:
            mismatches.append(
                f"{case_id}: the crate's admitted arm did not set admitted:true")
    assert not mismatches, (
        f"the census's fast engine and the crate disagree on "
        f"{len(mismatches)} of {len(cases)} programs:\n  "
        + "\n  ".join(mismatches[:20]))


def test_the_cross_check_exclusion_list_only_shrinks():
    """The exclusion list above may lose names freely and gain them only by a
    deliberate, reviewed edit to the recorded baseline.

    This is the same shape as the census baseline and the coverage ledgers: the
    check exists because narrowing a gate to make a branch go green is exactly
    the move that must never be quiet. Removing a name is the only free
    direction, and it is the direction issue #333 should eventually push.
    """
    recorded = json.loads(
        _CROSS_CHECK_EXCLUSIONS_BASELINE.read_text(encoding="utf-8"))
    baseline = set(recorded["excluded"])
    declared = set(_CROSS_CHECK_EXCLUSIONS)

    added = sorted(declared - baseline)
    assert not added, (
        "these inputs are excluded from the fast-engine/crate cross-check but "
        "are not recorded in tools/gate_crate_cross_check_exclusions.json:\n  "
        + "\n  ".join(added)
        + "\n\nAn exclusion is a gate being narrowed. Record it there, with "
          "the measurement and the issue, so it is reviewed on its own rather "
          "than riding along inside a test edit.")

    # Shrinking is free, and is the point. Report it so the baseline gets
    # tidied rather than quietly keeping a name nothing excludes any more.
    for name in sorted(baseline - declared):
        print(f"no longer excluded, safe to delete from the baseline: {name}")

    for name, reason in sorted(_CROSS_CHECK_EXCLUSIONS.items()):
        assert "#333" in reason, (
            f"{name}'s exclusion reason must cite the issue that owns the "
            f"underlying cost, so a reader can tell a known cost from a "
            f"known-broken input; got: {reason!r}")
