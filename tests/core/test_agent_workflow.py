"""协作门禁在独立的 Git 测试仓库里验证，不依赖开发者当前的索引。"""

import json
import subprocess
import tomllib
from pathlib import Path

import pytest
from scripts.maintenance import agent_workflow as flow


def test_standard_collection_keeps_shared_tests_without_retired_paths():
    root = Path(__file__).resolve().parents[2]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    paths = {root / path for path in config["tool"]["pytest"]["ini_options"]["testpaths"]}
    assert {root / "tests", root / "apps/api/services/tender_package"} <= paths

    assert all(path.exists() for path in paths)
    assert not any("cablepkg" in path.relative_to(root).parts for path in paths)
    shared = (
        "test_shared_tools.py",
        "forms/test_form_pagination.py",
        "forms/test_form_reconcile.py",
        "materials/test_material_binding.py",
        "materials/test_word_materials.py",
        "company_library/test_image_quality.py",
        "technical/test_scoring_source.py",
    )
    for name in shared:
        case = root / "tests/tenders" / name
        assert case.is_file()
        assert any(case.is_relative_to(path) for path in paths)


def git(*args):
    subprocess.run(["git", *args], check=True)


@pytest.fixture
def card(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    git("init", "-q")
    Path(".gitignore").write_text("tmp/\n", encoding="utf-8")
    Path("old.py").write_text("value = 1\n", encoding="utf-8")
    git("add", ".")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "fixture",
    )
    Path("old.py").write_text("value = 2\n", encoding="utf-8")
    Path("已有文件.md").write_text("原始草稿", encoding="utf-8")
    path = tmp_path / "task.json"
    path.write_text(
        json.dumps(
            {
                "project": "backend",
                "goal": "测试",
                "contract": "无接口变动",
                "owner": "backend-worker",
                "allow": ["old.py"],
                "tests": ["tests/test_x.py"],
            }
        ),
        encoding="utf-8",
    )
    return path


def test_staged_only_untracked_and_preexisting_dirty_changes(card):
    initial = flow.snapshot()
    assert flow.changed(initial, flow.snapshot()) == set()
    git("add", "old.py")
    assert flow.changed(initial, flow.snapshot()) == {"old.py"}
    staged = flow.snapshot()
    Path("old.py").write_text("value = 3\n", encoding="utf-8")
    Path("已有文件.md").write_text("第二次编辑", encoding="utf-8")
    Path("new.txt").write_text("new", encoding="utf-8")
    assert flow.changed(staged, flow.snapshot()) == {"已有文件.md", "old.py", "new.txt"}
    git("mv", "old.py", "renamed.py")
    assert flow.changed(staged, flow.snapshot()) == {
        "old.py",
        "renamed.py",
        "new.txt",
        "已有文件.md",
    }


@pytest.mark.parametrize(
    "name",
    [
        "../x.py",
        "*.py",
        "C:/x.py",
        "apps/api/routers/tenders.py",
        "apps/api/services/tender_package/x.py",
        "src/views/TendersView.vue",
        "storage/cable-seed/parameters.json",
        "tmp/result",
        ".git/config",
    ],
)
def test_invalid_or_protected_paths(card, name):
    data = json.loads(card.read_text(encoding="utf-8"))
    with pytest.raises(ValueError):
        flow.validate(dict(data, allow=[name]))


def test_guard_is_stricter_than_worker_and_card_cannot_change(card, monkeypatch):
    monkeypatch.setattr(flow, "checks", lambda *_: {})
    flow.main("begin", card)
    with pytest.raises(ValueError, match="已有基线"):
        flow.main("begin", card)
    flow.main("watch", card)
    flow.main("unchanged", card)
    Path("old.py").write_text("value = 4\n", encoding="utf-8")
    flow.main("check", card)
    with pytest.raises(ValueError, match="越界写入"):
        flow.main("unchanged", card)
    Path("extra.py").touch()
    with pytest.raises(ValueError, match="extra.py"):
        flow.main("check", card)
    data = json.loads(card.read_text(encoding="utf-8"))
    data["allow"].append("extra.py")
    card.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="任务卡内容"):
        flow.main("check", card)


def test_changed_failures_removed_and_skipped_cases_are_not_a_pass():
    before = {
        "a": "pass",
        "b": "error:old",
        "c": "pass",
        "d": "failure:old",
        "e": "failure:old",
        "f": "pass",
    }
    after = {
        "a": "skipped:reason",
        "b": "error:old",
        "d": "failure:new",
        "e": "pass",
        "f": "failure:bad",
    }
    assert flow.compare_cases(before, after) == {
        "new_failures": ["a", "d", "f"],
        "missing": ["c"],
        "fixed": ["e"],
        "existing": ["b"],
    }


@pytest.mark.parametrize("obj", ["X object", "generator object f.&lt;locals&gt;.&lt;genexpr&gt;"])
def test_diagnostic_keeps_literal_hex_but_ignores_object_addresses(tmp_path, obj):
    def report(literal, address):
        path = tmp_path / "junit.xml"
        path.write_text(
            '<testsuite><testcase classname="A" name="T">'
            f'<failure message="expected {literal} for &lt;{obj} at {address}&gt;"/>'
            "</testcase></testsuite>",
            encoding="utf-8",
        )
        return flow.read_cases(path)

    before = report("0x01", "0xAABB")
    assert flow.compare_cases(before, report("0x01", "0xCCDD"))["existing"] == ["A::T"]
    assert flow.compare_cases(before, report("0x02", "0xCCDD"))["new_failures"] == ["A::T"]


def test_runner_strict_vs_regression(card):
    Path("test_sample.py").write_text("def test_fail():\n    assert 2 == 3\n", encoding="utf-8")
    result = flow.run_tests(["test_sample.py"], strict=False)
    assert list(result) == ["test_sample::test_fail"]
    assert result["test_sample::test_fail"].startswith("failure:")
    with pytest.raises(ValueError, match="定向测试"):
        flow.run_tests(["test_sample.py"], strict=True)
    with pytest.raises(ValueError, match="未正常完成"):
        flow.run_tests(["test_no_file.py"], strict=False)


def test_frontend_build_failure_still_collects_tests_and_blocks(card, monkeypatch):
    Path("package.json").write_text("{}", encoding="utf-8")
    calls = []

    def run(cmd):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 2 if "build" in cmd else 0)

    monkeypatch.setattr(flow.shutil, "which", lambda _: "npm")
    monkeypatch.setattr(flow.subprocess, "run", run)
    with pytest.raises(ValueError, match="build=2, test=0"):
        flow.checks({"project": "frontend"}, {})
    assert calls == [["npm", "run", "build"], ["npm", "test"]]


def test_import_check_includes_imported_submodule(card):
    root = Path("apps/api/services/cablepkg")
    root.mkdir(parents=True)
    (root / "adapters.py").write_text("from api.services import tender_package")
    flow.ensure_imports()
    (root / "bad.py").write_text("from api.services import tenders")
    with pytest.raises(ValueError, match="bad.py:1"):
        flow.ensure_imports()


def test_word_paragraph_addresses_preserve_identity_and_diagnostic_text(tmp_path):
    from xml.etree import ElementTree as ET

    path = tmp_path / "paragraph.xml"

    def diagnostic(message):
        case = ET.Element("testcase", classname="Word", name="paragraph")
        ET.SubElement(case, "failure", message=message)
        ET.ElementTree(case).write(path, encoding="utf-8")
        return flow.read_cases(path)["Word::paragraph"]

    a = "<CT_P '<w:p>' at 0x24c843d0a00>"
    b = "<CT_P '<w:p>' at 0x1940edcbed0>"
    short_a = "<CT_P '<w:p>...43d0a00>"
    short_b = "<CT_P '<w:p>...edcbed0>"
    before = diagnostic(f"assert {short_a} is {a} and {b} is not {a}")
    assert before == diagnostic(f"assert {short_b} is {b} and {a} is not {b}")
    assert before != diagnostic(f"assert {short_b} is {a} and {b} is not {a}")
    assert before != diagnostic(f"assert {short_a} is {a} and {a} is not {a}")
    assert before != diagnostic(f"assert {short_a} is {a} and {b} is {a}")

    same_tail = "<CT_P '<w:p>' at 0x355543d0a00>"
    assert diagnostic(f"{a} {same_tail}") != diagnostic(f"{a} {a}")
    assert short_a in diagnostic(f"{a} {same_tail} {short_a}")
    assert diagnostic(f"{short_a} {short_a}") == diagnostic(f"{short_b} {short_b}")
    assert diagnostic(f"{short_a} {short_a}") != diagnostic(f"{short_a} {short_b}")
    literal = "expected 42 0x24c843d0a00 <CT_R '<w:r>' at 0x24c843d0a00>"
    assert diagnostic(literal) == "failure:" + literal


def test_budget_stops_duplicate_review_and_finished_task(card, monkeypatch):
    calls = []
    monkeypatch.setattr(flow, "checks", lambda *args: calls.append(args) or {})
    flow.main("begin", card)
    flow.main("check", card)
    with pytest.raises(ValueError, match="重复验收"):
        flow.main("check", card)
    assert len(calls) == 2
    flow.main("watch", card)
    with pytest.raises(ValueError):
        flow.main("check", card, reason="环境变化")
    flow.main("unchanged", card)
    with pytest.raises(ValueError, match="重复复核"):
        flow.main("watch", card)
    Path("old.py").write_text("value = 5\n", encoding="utf-8")
    with pytest.raises(ValueError):
        flow.main("finish", card, reviewer="review", evidence="PASS old")
    flow.main("check", card)
    flow.main("watch", card)
    with pytest.raises(ValueError):
        flow.main("finish", card, reviewer="review", evidence="PASS premature")
    flow.main("unchanged", card)
    with pytest.raises(ValueError):
        flow.main("watch", card)
    with pytest.raises(ValueError):
        flow.main("finish", card, reviewer="backend-worker", evidence="PASS self")
    flow.main("finish", card, reviewer="review", evidence="PASS fixture")
    for op in ("check", "watch", "finish"):
        with pytest.raises(ValueError, match="任务已结束"):
            flow.main(op, card, reason="no")
    assert len(calls) == 3


def test_budget_counts_failed_checks_before_execution(card, monkeypatch):
    def fail(_, previous):
        if previous:
            raise ValueError("fixture")
        return {}

    monkeypatch.setattr(flow, "checks", fail)
    flow.main("begin", card)
    for i in range(3):
        Path("old.py").write_text(f"value = {i+5}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="fixture"):
            flow.main("check", card)
    with pytest.raises(ValueError, match="上限"):
        flow.main("check", card, reason="more")
    with pytest.raises(ValueError, match="验收"):
        flow.main("watch", card)


def test_budget_stops_two_failures_without_progress(card, monkeypatch):
    monkeypatch.setattr(flow, "checks", lambda *_: {})
    flow.main("begin", card)

    def fail(*_):
        raise ValueError("fixture")

    monkeypatch.setattr(flow, "checks", fail)
    for _ in range(2):
        with pytest.raises(ValueError, match="fixture"):
            flow.main("check", card, reason="环境复核")
    with pytest.raises(ValueError, match="无进展"):
        flow.main("check", card, reason="again")


@pytest.mark.parametrize(
    "node",
    ["CT_Drawing '<w:drawing>'", "CT_Tc '<w:tc>'", "CT_Tbl '<w:tbl>'",
     "CT_Body '<w:body>'", "CT_Document '<w:document>'"],
)
def test_word_scan_diagnostics_keep_relationships_and_values(node):
    a = f"<{node} at 0x1234>"
    b = f"<{node} at 0x5678>"
    old = {"scan": f"failure:assert 2 == 1 {a} {b} {a} 0xabcd"}
    current = f"failure:assert 2 == 1 {b} {a} {b} 0xabcd"
    assert flow.compare_cases(old, {"scan": current})["existing"] == ["scan"]
    for different in (
        current.replace(a, b),
        current.replace("2", "3", 1),
        current.replace("0xabcd", "0xdddd"),
        current.replace(node, "CT_P '<w:p>'"),
        current.replace(node, "CT_Tbl '<w:tc>'"),
    ):
        assert flow.compare_cases(old, {"scan": different})["new_failures"] == ["scan"]

    mismatch = "failure:<CT_Tbl '<w:tc>' at 0x1234>"
    changed = mismatch.replace("1234", "5678")
    assert flow.compare_cases({"scan": mismatch}, {"scan": changed})["new_failures"] == ["scan"]

