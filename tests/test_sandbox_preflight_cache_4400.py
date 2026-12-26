"""Issue #4400 (PERF-51): the container preflight's daemon round-trips are paid
once per placement run, not once per sandboxed process.

Every sandboxed process used to get a freshly constructed `ContainerDriver`
whose preflight ran `docker version`, `docker image inspect` (plus a pull on a
miss) and two boot canaries — each a blocking subprocess — so an N-process
placement paid the daemon pre-checks N times. The conductor now hoists one
container driver per placement run (the class docstring has always said "one
instance per placement run"), and the driver memoizes its daemon pre-checks on
SUCCESS only: `docker version` once per driver, one image inspect (and at most
one pull) per image.

The memoization is deliberately success-only and never touches the canaries:
a failure is recomputed every time, so every process that hits a dead daemon or
a missing image gets the same refusal diagnostic, and the two per-process
canaries — the boundary evidence for THAT process — still run per process.

These tests hold the slice to its contract: the version check and the image
inspect are memoized on success (one runtime call per driver / per image), a
failure is never memoized (same call count, same diagnostic, every time), and
the conductor resolves one container driver per run while still preflighting
every sandboxed process.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from revl import placement as _placement  # noqa: E402
from revl import sandbox_runtime as _sb  # noqa: E402


def _counting_run(monkeypatch, responses):
    """Patch `_sb._run` with a recorder; `responses` maps a predicate on the
    argv to the (rc, out, err) the fake runtime answers."""
    calls: list[list[str]] = []

    def fake_run(argv, *, timeout=_sb._DOCKER_TIMEOUT):
        calls.append(list(argv))
        for predicate, answer in responses:
            if predicate(argv):
                return answer
        return 0, "", ""

    monkeypatch.setattr(_sb, "_run", fake_run)
    return calls


def _is_version(argv):
    return argv[1:2] == ["version"]


def _is_inspect(argv):
    return argv[1:3] == ["image", "inspect"]


def test_the_daemon_version_is_memoized_on_success(monkeypatch):
    calls = _counting_run(monkeypatch, [(_is_version, (0, "27.3.1\n", ""))])
    driver = _sb.ContainerDriver(docker="/usr/bin/docker")
    first, err1 = driver._daemon_version("/usr/bin/docker", "p1")
    second, err2 = driver._daemon_version("/usr/bin/docker", "p2")
    assert err1 is None and err2 is None
    assert first == second == "27.3.1"
    assert len([c for c in calls if _is_version(c)]) == 1


def test_a_failed_version_check_is_not_memoized(monkeypatch):
    """A dead daemon refuses every process with the same diagnostic, recomputed
    — the memo holds successes only, so a refusal can never go stale."""
    calls = _counting_run(monkeypatch, [(_is_version, (1, "", "daemon dead"))])
    driver = _sb.ContainerDriver(docker="/usr/bin/docker")
    _server1, err1 = driver._daemon_version("/usr/bin/docker", "p1")
    _server2, err2 = driver._daemon_version("/usr/bin/docker", "p2")
    # the diagnostic names the process; compare with the name normalized
    assert err1.replace("'p1'", "'p'") == err2.replace("'p2'", "'p'")
    assert "not usable" in err1 and "daemon dead" in err1
    assert len([c for c in calls if _is_version(c)]) == 2


def test_the_image_inspect_is_memoized_per_image_on_success(monkeypatch):
    calls = _counting_run(monkeypatch, [(_is_inspect, (0, "", ""))])
    driver = _sb.ContainerDriver(docker="/usr/bin/docker")
    assert driver._ensure_image("/usr/bin/docker", "p1", "img:a") is None
    assert driver._ensure_image("/usr/bin/docker", "p2", "img:a") is None
    assert driver._ensure_image("/usr/bin/docker", "p3", "img:b") is None
    inspects = [c for c in calls if _is_inspect(c)]
    assert len(inspects) == 2, inspects  # one per image, not one per process
    assert [c[-1] for c in inspects] == ["img:a", "img:b"]


def test_a_failed_image_check_is_not_memoized(monkeypatch):
    """A missing image refuses every process with the same diagnostic — the
    inspect and the pull both re-run, and the pull is never skipped by a memo."""
    calls = _counting_run(
        monkeypatch,
        [(_is_inspect, (1, "", "no such image")),
         (lambda argv: argv[1:2] == ["pull"], (1, "", "pull failed"))],
    )
    driver = _sb.ContainerDriver(docker="/usr/bin/docker")
    err1 = driver._ensure_image("/usr/bin/docker", "p1", "img:gone")
    err2 = driver._ensure_image("/usr/bin/docker", "p2", "img:gone")
    # the diagnostic names the process; compare with the name normalized
    assert err1.replace("'p1'", "'p'") == err2.replace("'p2'", "'p'")
    assert "neither present locally nor pullable" in err1
    assert len(calls) == 4, calls  # inspect + pull, per call, every time


# --------------------------------------------------------------------------- #
# the conductor hoists one container driver per run
# --------------------------------------------------------------------------- #

_TWO_APP = (
    "service A { fn ping() -> Str }\n"
    "service B { fn pong() -> Str }\n"
    "component Alpha provides a: A {\n"
    "  provide a { fn ping() = \"a\" }\n"
    "}\n"
    "component Beta provides b: B {\n"
    "  provide b { fn pong() = \"b\" }\n"
    "}\n"
)

_TWO_SANDBOX_TOML = (
    'default_tier = "py"\n'
    "[sandbox]\n"
    'Alpha = { isolation = "container", image = "revl-runner-py:3.12" }\n'
    'Beta = { isolation = "container", image = "revl-runner-py:3.12" }\n'
)


class _FakeProc:
    """The fake runner child, mirroring tests/test_sandbox_placement_411.py."""

    def __init__(self, name):
        self.name = name
        self.stdin = self
        self.stdout = iter([f"[{name}] UP", f"[{name}] DOWN"])

    def write(self, _):
        pass

    def flush(self):
        pass

    def close(self):
        pass

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


class _StubDriver:
    """A sandbox driver double, mirroring tests/test_sandbox_placement_411.py."""

    def __init__(self):
        self.preflights: list[str] = []

    def preflight(self, pname, env, ctx):
        self.preflights.append(pname)
        return {"rung": env["isolation"], "runtime": "stub driver (test double)",
                "enforced": True, "image": env.get("image"), "mounts": [],
                "runtime_mounts": [], "pythonpath": None,
                "evidence": ["stub driver: no boundary established"]}, None

    def wrap(self, pname, cmd, proc_env, achieved):
        return cmd, proc_env

    def teardown(self, pname=None):
        pass


def test_the_conductor_hoists_one_container_driver_per_run(tmp_path):
    """Two sandboxed processes, one container driver: the conductor resolves the
    driver once per run (where the pre-cache conductor resolved it per process),
    and still preflights every process — the per-process canary evidence is
    untouched."""
    app = tmp_path / "app.rvl"
    app.write_text(_TWO_APP, encoding="utf-8")
    toml = tmp_path / "t.toml"
    toml.write_text(_TWO_SANDBOX_TOML, encoding="utf-8")

    stub = _StubDriver()
    resolved: list[str] = []

    def counting_resolve(rung):
        resolved.append(rung)
        return stub

    real_popen = _placement.subprocess.Popen

    def fake_popen(cmd, **k):
        if not str(cmd[-1]).endswith(".spec.json"):
            return real_popen(cmd, **k)
        spec = json.loads(Path(cmd[-1]).read_text(encoding="utf-8"))
        return _FakeProc(spec["name"])

    from revl import sandbox_runtime as _sbrt
    with mock.patch.object(_placement, "_cordis_py_installed", lambda: True), \
         mock.patch.object(_placement, "_preflight", lambda *a, **k: None), \
         mock.patch.object(_placement, "resolve_sandbox_driver", counting_resolve), \
         mock.patch.object(_placement, "_new_relay_manager",
                           lambda pid, img: _sbrt.SeamRelayManager(pid, img, docker="")), \
         mock.patch.object(_placement.subprocess, "Popen", fake_popen):
        rc = _placement.run_placement([str(app)], str(toml), once=True)

    assert rc == 0
    assert resolved == ["container"], resolved
    assert sorted(stub.preflights) == ["sandbox_Alpha", "sandbox_Beta"]
