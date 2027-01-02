"""The MCP answer profiles: `agent` (default) and `full` (answer_profile.py).

Every test drives the real dispatcher, so the options are stripped, refused
and applied exactly where a client meets them.
"""

from revl.mcp import answer_profile
from revl.mcp.server import handle

FANOUT = ("service S { fn a() -> Int }\n"
          "component P provides s: S { provide s { fn a() = 1 } }\n"
          "component C1 requires s: S { let m = effect Map.new() undo m.drop() }\n"
          "component C2 requires s: S { let m = effect Map.new() undo m.drop() }\n"
          "component C3 requires s: S { let m = effect Map.new() undo m.drop() }\n")

CLEAN = ("service S { fn f() -> Int }\n"
         "component C provides s: S { provide s { fn f() = 1 } }\n")

REFUSED = ("service D { fn q(sql: Str) -> Int }\n"
           "component P requires db: D {\n"
           "  let r = effect db.q(42) undo db.q(\"x\")\n}\n")


def _call(tool: str, arguments: dict) -> dict:
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}})
    return response["result"]["structuredContent"]


def _withdraw(**options) -> dict:
    return _call("revl_query_withdraw",
                 {"source": FANOUT, "component": "P", **options})


def test_the_agent_profile_is_the_default_and_says_so():
    answer = _withdraw()
    assert answer["ok"] is True
    assert answer["profile"] == "agent"
    assert answer["total"] == 3
    assert "nextCursor" not in answer


def test_the_agent_query_drops_prose_and_names_it():
    agent, full = _withdraw(), _withdraw(profile="full")
    for key in ("question", "precisionNote", "assumptions"):
        assert key in full and key not in agent
    assert set(agent["omitted"]) <= set(full)
    # every id the next step acts on is kept
    assert agent["withdrawalOrder"] == full["withdrawalOrder"]
    assert [c["component"] for c in agent["cascade"]] == \
        [c["component"] for c in full["cascade"]]


def test_the_full_profile_carries_no_marker_and_no_paging():
    full = _withdraw(profile="full")
    assert "profile" not in full and "nextCursor" not in full
    assert len(full["cascade"]) == 3


def test_a_limit_pages_the_list_and_the_cursor_resumes_it():
    first = _withdraw(limit=2)
    assert [c["component"] for c in first["cascade"]] == ["C1", "C2"]
    assert first["total"] == 3 and first["limit"] == 2
    second = _withdraw(limit=2, cursor=first["nextCursor"])
    assert [c["component"] for c in second["cascade"]] == ["C3"]
    assert "nextCursor" not in second


def test_a_clean_check_keeps_the_verdict_and_drops_passing_rows():
    agent = _call("revl_check", {"source": CLEAN})
    assert agent["ok"] is True and agent["verdict"] == "passed"
    assert agent["selfCheck"]["admissible"] is True
    assert agent["selfCheck"]["guarantees"] == []
    assert agent["selfCheck"]["summary"] == {"pass": 9, "fail": 0,
                                             "unchecked": 0}


def test_a_refused_check_keeps_code_line_and_fix():
    agent = _call("revl_check", {"source": REFUSED})
    full = _call("revl_check", {"source": REFUSED, "profile": "full"})
    a, f = agent["diagnostics"][0], full["diagnostics"][0]
    assert "guarantee" in f and "guarantee" not in a
    for key in ("code", "line", "file", "expected", "actual"):
        assert a[key] == f[key]
    assert a.get("fix") == f.get("fix")
    assert agent["verdict"] == full["verdict"]


def test_a_long_message_is_cut_to_the_documented_length():
    text = "x" * (answer_profile.MESSAGE_LIMIT + 50)
    cut = answer_profile.bounded(text)
    assert len(cut) == answer_profile.MESSAGE_LIMIT
    assert cut.endswith(answer_profile.ELLIPSIS)
    assert answer_profile.bounded("short") == "short"


def test_bad_options_are_usage_refusals():
    for options in ({"profile": "terse"}, {"limit": 0}, {"limit": "2"},
                    {"cursor": "abc"}, {"profile": "full", "limit": 2},
                    {"cursor": "99"}):
        answer = _withdraw(**options)
        assert answer["ok"] is False, options
        assert answer["diagnostics"][0]["category"] == "usage", options


def test_the_options_are_declared_only_on_profiled_verbs():
    listed = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                     "params": {"all": True}})["result"]["tools"]
    for tool in listed:
        props = tool["inputSchema"]["properties"]
        if tool["name"] in answer_profile.PAGED:
            assert set(answer_profile.OPTIONS) <= set(props), tool["name"]
        elif tool["name"] in ("revl_ship", "revl_plan"):
            assert "profile" not in props
