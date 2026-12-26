"""P5-02 (#4475, LOW), http_face half: a duplicate route placeholder
surfaced as a raw `re.error` traceback with the loaded session never rolled
back.

`route get "/x/{id}/{id}"` compiles (the compile-time refusal lives in
twinned lower.py and is not addressed here), then at serve time
`_template_regex` -> `re.compile` raised `re.error: redefinition of group
name 'id'`. Reproduced on base two ways: the raw `re.error` escaped
`serve_http`, and the session the boot had already loaded was left
`loaded=True` because the face constructor ran BEFORE the rollback try.

Two fixes in `mcp/http_face.py`:
- `_template_regex` catches `re.error` and raises the caller-rendered
  `ValueError` this module uses for refusals, naming the template.
- `serve_http` constructs the face INSIDE the rollback try, so a
  constructor failure aborts the load like any other failed boot
  (issue #4184's rollback now covers it).
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.mcp import http_face  # noqa: E402
from revl.mcp.http_face import HttpComposedServer, _template_regex  # noqa: E402
import revl.mcp.session as session_mod  # noqa: E402

DUP_ROUTE_APP = '''\
use "stdlib/http.rvl" { ApiError }

service Notes {
  route get "/x/{id}/{id}"
  fn note(id: Str) -> Result[Str, ApiError]
}

component N provides notes: Notes {
  provide notes {
    fn note(id) = Ok(id)
  }
}
'''

OK_ROUTE_APP = '''\
use "stdlib/http.rvl" { ApiError }

service Notes {
  route get "/note/{id}"
  fn note(id: Str) -> Result[Str, ApiError]
}

component N provides notes: Notes {
  provide notes {
    fn note(id) = Ok(id)
  }
}
'''


def _ir(tmp_path, source: str) -> dict:
    app = tmp_path / "app.rvl"
    app.write_text(source, encoding="utf-8")
    return compile_files([str(app)])


def test_a_duplicate_placeholder_template_is_a_clean_refusal():
    """Unit half: on base this raised a raw re.error."""
    with pytest.raises(ValueError) as raised:
        _template_regex("/x/{id}/{id}")
    assert "/x/{id}/{id}" in str(raised.value)
    assert "redefinition of group name" in str(raised.value)


def test_build_routes_refuses_a_duplicate_placeholder_cleanly(tmp_path):
    ir = _ir(tmp_path, DUP_ROUTE_APP)
    with pytest.raises(ValueError) as raised:
        HttpComposedServer._build_routes(ir)
    assert "cannot be compiled" in str(raised.value)


def test_a_valid_template_still_compiles():
    """Control: the healthy path is unchanged."""
    pattern = _template_regex("/note/{id}")
    assert pattern.match("/note/n1")
    assert not pattern.match("/note/n1/extra")


def test_serve_rolls_back_the_load_when_the_face_cannot_build(tmp_path,
                                                              monkeypatch):
    """Serve half: on base the raw re.error fired before the rollback try and
    the session stayed loaded; now the failure is a ValueError and the load
    is aborted."""
    created = []
    real_cls = session_mod.Session

    class RecordingSession(real_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(session_mod, "Session", RecordingSession)
    ir = _ir(tmp_path, DUP_ROUTE_APP)
    with pytest.raises(ValueError) as raised:
        http_face.serve_http(ir, port=0)
    assert "cannot be compiled" in str(raised.value)
    assert created, "the boot must have created a session to roll back"
    assert created[0].loaded is False


def test_serve_http_still_boots_a_valid_routed_app(tmp_path, monkeypatch):
    """Control: a valid routed app gets past face construction; stop it at
    the bind by occupying the port path with a refusal-free shutdown."""
    created = []
    real_cls = session_mod.Session

    class RecordingSession(real_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(session_mod, "Session", RecordingSession)
    ir = _ir(tmp_path, OK_ROUTE_APP)
    # build_http_server is reached only after the face builds; refuse the
    # bind so the boot fails cleanly inside the rollback try and we can
    # assert the face (and thus the routes) built without error.
    def refuse_bind(face, host, port, exposure=None):
        assert face._routes_457, "routes must have built"
        raise OSError("test: bind refused")

    monkeypatch.setattr(http_face, "build_http_server", refuse_bind)
    with pytest.raises(OSError):
        http_face.serve_http(ir, port=0)
    assert created and created[0].loaded is False
