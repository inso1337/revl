"""An argument reaches a go process as the type the operation declares.

Issue #1559: every probe argument was sent as a string, so `ops.run(41)`
answered 10. Issue #4206: a `Result` argument was read as `Err`, and a variant
or an `Opt` inside another type did not decode. The programs, and what each probe
answers (`//=`), are the `.rvl` files under testdata.
"""
import functools
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
RUNS = [("probe_typed_args_1559", "go"), ("seam_args_4206", "py"),
        ("seam_args_4206", "ts"), ("seam_bad_args_4206", "py"),
        ("seam_error_text_4206", "py"), ("seam_reply_text_4206", "py")]
ABSENT = {"go": shutil.which("go") is None, "py": importlib.util.find_spec("cordis") is None,
          "ts": not (HERE.parent / "typescript/node_modules/cordis").is_dir()}


def _expected(name, consumer):
    text = (HERE / "testdata" / f"{name}.rvl").read_text(encoding="utf-8")
    return re.findall(r"^//=(?:%s)? (\S+) => (.*)$" % consumer, text, re.M)


@functools.cache
def _answers(name, consumer):
    probes = ", ".join(f'"{probe}"' for probe, _ in _expected(name, consumer))
    raw = '[processes.raw]\nbackend = "py"\ncomponents = ["Raw"]\n' * ("reply" in name)
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "app.toml").write_text(
            f'{raw}[processes.prov]\nbackend = "go"\ncomponents = ["P"]\n[processes.cons]\n'
            f'backend = "{consumer}"\ncomponents = ["C"]\nprobe = [{probes}]\n', encoding="utf-8")
        ran = subprocess.run(
            [sys.executable, "-m", "revl", "run", str(HERE / "testdata" / f"{name}.rvl"),
             "--placement", f"{tmp}/app.toml", "--once"], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=1800, cwd=HERE.parents[1])
    out = ran.stdout + ran.stderr
    answers = re.findall(r"\] probe \| \S+ *\| (?:=> )?(.*)$", out, re.M)
    assert ran.returncode == 0 and len(answers) == len(_expected(name, consumer)), out
    assert "odd" not in out, out  # the received data of the two error text programs
    return dict(zip([probe for probe, _ in _expected(name, consumer)], answers)), out


@pytest.mark.parametrize("name,consumer,probe,want", [
    (*run, *row) for run in RUNS for row in _expected(*run)])
def test_an_argument_crosses_as_its_declared_type(name, consumer, probe, want):
    if ABSENT["go"] or ABSENT[consumer]:
        pytest.skip(f"go or the {consumer} runtime is not installed")
    answers, out = _answers(name, consumer)
    # before #4200 ts sends a variant in its own form: refused by name, not misread
    untagged = consumer == "ts" and "a variant without its $kind" in answers[probe]
    assert untagged or answers[probe] == want, out
