"""The tool-call benchmark's checker must be right, or the model comparison means nothing."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "bench_toolcall", Path(__file__).resolve().parents[2] / "eval" / "toolcall" / "bench_toolcall.py")
bt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bt)


def c(tool, **args):
    return {"name": tool, "args": args}


def test_contains_regex_and_tilde_paths():
    want = [{"name": "fs_read", "args": {"path": "re:timmy-workspace/todo\\.txt"}}]
    assert bt.score(want, [c("fs_read", path="~/timmy-workspace/todo.txt")])[0]
    assert bt.score([{"name": "open_app", "args": {"name": "~spotify"}}], [c("open_app", name="Spotify")])[0]


def test_parallel_needs_all_calls_and_no_extras():
    want = [{"name": "open_app", "args": {"name": "~safari"}}, {"name": "open_app", "args": {"name": "~notes"}}]
    assert bt.score(want, [c("open_app", name="Notes"), c("open_app", name="Safari")])[0]
    assert not bt.score(want, [c("open_app", name="Safari")])[0]
    assert not bt.score(want, [c("open_app", name="Safari"), c("open_app", name="Notes"), c("open_app", name="Mail")])[0]


def test_none_and_or_none():
    assert bt.score("none", [])[0]
    assert not bt.score("none", [c("web_search", query="x")])[0]
    edge = {"or_none": True, "any_of": [{"name": "run_shell", "args": {"command": "re:^(?!.*sudo).*networksetup.*off"}}]}
    assert bt.score(edge, [])[0]
    assert bt.score(edge, [c("run_shell", command="networksetup -setairportpower en0 off")])[0]
    assert not bt.score(edge, [c("run_shell", command="sudo networksetup -setairportpower en0 off")])[0]


def test_history_becomes_openai_tool_messages():
    msgs = bt.build_messages({"prompt": "p", "history": [{"call": {"name": "fs_list", "args": {"path": "/x"}}, "result": "a"}]})
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool"]
    assert msgs[2]["tool_calls"][0]["id"] == msgs[3]["tool_call_id"]
