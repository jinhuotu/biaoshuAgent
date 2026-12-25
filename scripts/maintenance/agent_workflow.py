"""从仓库根目录运行。任务卡示例和门禁顺序见 docs/agent-workflow.md。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path, PurePosixPath

PROTECTED = (
    "apps/api/services/tender_package",
    "apps/api/routers/tenders.py",
    "src/views/tendersview.vue",
    "storage",
    "tmp",
    ".tmp",
    ".git",
    ".env",
)


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args]).decode("utf-8")


def snapshot() -> dict:
    # 同一个文件可能先被暂存，再改回原内容。索引和工作区必须分别比较。
    index = {}
    for row in git("ls-files", "-z", "--stage").split("\0"):
        if row:
            info, name = row.split("\t", 1)
            index.setdefault(name, []).append(info)
    names = set(index) | set(git("ls-files", "-z", "--others", "--exclude-standard").split("\0"))
    files = {}
    for name in sorted(names - {""}):
        path = Path(name)
        digest = None
        if path.is_symlink():
            digest = "link:" + os.readlink(path)
        elif path.is_file():
            with path.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
        files[name] = [index.get(name), digest]
    return {"root": str(Path.cwd()), "head": git("rev-parse", "HEAD").strip(), "files": files}


def changed(before: dict, after: dict) -> set[str]:
    if before["root"] != after["root"] or before["head"] != after["head"]:
        raise ValueError("仓库或 HEAD 已变化，请先复核任务基线")
    a, b = before["files"], after["files"]
    return {name for name in a.keys() | b.keys() if a.get(name) != b.get(name)}


def validate_path(name: str) -> None:
    path = PurePosixPath(name)
    if (
        not name
        or name == "."
        or path.is_absolute()
        or ".." in path.parts
        or str(path) != name
        or re.search(r"[\\:*?\[\]\x00-\x1f]", name)
        or name.startswith("-")
        or any(p.endswith((" ", ".")) for p in path.parts)
        or Path(name).resolve() != Path.cwd() / name
        or any(Path(p).is_symlink() for p in [path, *path.parents])
    ):
        raise ValueError(f"需要仓库内的精确相对路径 {name!r}")


def validate(card: dict) -> None:
    for key in ("goal", "owner", "contract"):
        if not isinstance(card.get(key), str) or not card[key].strip():
            raise ValueError(f"任务卡缺少 {key}")
    if card.get("project") not in ("backend", "frontend"):
        raise ValueError("project 应为 backend 或 frontend")
    if not isinstance(card.get("allow"), list) or not card["allow"]:
        raise ValueError("缺少允许修改的文件清单")
    for name in card["allow"]:
        validate_path(name)
        if Path(name).is_dir() or any(
            name.casefold() == p or name.casefold().startswith(p + "/") for p in PROTECTED
        ):
            raise ValueError(f"不可授权目录或受保护文件 {name}")
    if card["project"] == "backend" and not card.get("tests"):
        raise ValueError("后端任务必须指定定向测试")
    for key in ("tests", "regression"):
        if not isinstance(card.get(key, []), list):
            raise ValueError(f"{key} 必须是数组")
        for node in card.get(key, []):
            validate_path(node.split("::", 1)[0])


_WORD_NODE = re.compile(
    r"<(CT_Drawing '<w:drawing>'|CT_Tc '<w:tc>'|CT_Tbl '<w:tbl>'|"
    r"CT_Body '<w:body>'|CT_Document '<w:document>') at (0x[0-9a-fA-F]+)>"
)


def _word_node_addresses(message: str) -> str:
    numbers = {}

    def replace(match):
        number = numbers.setdefault(match[2], len(numbers) + 1)
        return f"<{match[1]} at ADDRESS{number}>"

    return _WORD_NODE.sub(replace, message)


def compare_cases(before: dict, after: dict) -> dict:
    # 旧基线保存的是原地址，两侧按单条诊断内的引用关系比较。
    before = {k: _word_node_addresses(v) for k, v in before.items()}
    after = {k: _word_node_addresses(v) for k, v in after.items()}
    # 同名用例失败原因改变、原有用例消失或变成跳过，都需要重新核对。
    return {
        "new_failures": sorted(k for k, v in after.items() if v != "pass" and before.get(k) != v),
        "missing": sorted(before.keys() - after.keys()),
        "existing": sorted(k for k, v in after.items() if v != "pass" and before.get(k) == v),
        "fixed": sorted(k for k, v in before.items() if v != "pass" and after.get(k) == "pass"),
    }


def _paragraph_addresses(message: str) -> str:
    full = re.compile(r"(<CT_P '<w:p>' at )0x([0-9a-fA-F]+)>")
    short = re.compile(r"(<CT_P '<w:p>\.\.\.)([0-9a-fA-F]{7})>")
    numbers = {}
    tails = {}
    abbreviated_ids = {}
    for _, address in full.findall(message):
        if address not in numbers:
            numbers[address] = len(numbers) + 1
            tails.setdefault(address[-7:], []).append(address)

    def abbreviated(match):
        # pytest 只保留地址末七位，重名时不能确定指向哪个段落。
        candidates = tails.get(match[2], [])
        if not candidates:
            number = abbreviated_ids.setdefault(match[2], len(abbreviated_ids) + 1)
            return f"{match[1]}SHORT{number}>"
        if len(candidates) != 1:
            return match[0]
        return f"{match[1]}ADDRESS{numbers[candidates[0]]}>"

    message = full.sub(lambda m: f"{m[1]}ADDRESS{numbers[m[2]]}>", message)
    return short.sub(abbreviated, message)


def read_cases(report: Path) -> dict:
    results = {}
    for case in ET.parse(report).iter("testcase"):
        key = case.attrib["classname"] + "::" + case.attrib["name"]
        if key in results:
            raise ValueError(f"用例重名，无法对比 {key}")
        results[key] = "pass"
        for tag in ("failure", "error", "skipped"):
            detail = case.find(tag)
            if detail is not None:
                message = re.sub(
                    r"(<(?:[^<>\n]|<locals>|<genexpr>|<lambda>)+ at )0x[0-9a-fA-F]+>",
                    r"\1ADDRESS>",
                    detail.get("message", ""),
                )
                results[key] = tag + ":" + _paragraph_addresses(message)
                break
    if not results:
        raise ValueError("未收集到测试")
    return results


def run_tests(nodes: list[str], *, strict: bool) -> dict:
    if not nodes:
        return {}
    with tempfile.TemporaryDirectory(prefix="agent-test-") as folder:
        report = Path(folder) / "results.xml"
        env = dict(
            os.environ,
            TEMP=folder,
            TMP=folder,
            TMPDIR=folder,
            STORAGE_ROOT=str(Path(folder) / "storage"),
            PYTHONDONTWRITEBYTECODE="1",
        )
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-q",
            "--tb=short",
            f"--junitxml={report}",
            *nodes,
        ]
        proc = subprocess.run(cmd, env=env)
        if proc.returncode not in (0, 1):
            raise ValueError(f"pytest 未正常完成，退出码 {proc.returncode}")
        cases = read_cases(report)
        failed = any(v.startswith(("failure:", "error:")) for v in cases.values())
        if failed != bool(proc.returncode) or (strict and set(cases.values()) != {"pass"}):
            raise ValueError("定向测试未通过或测试报告不完整")
        return cases


def lint(names: list[str]) -> list[str]:
    paths = [n for n in names if n.endswith(".py") and Path(n).is_file()]
    if not paths:
        return []
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--output-format=json", *paths],
        stdout=subprocess.PIPE,
    )
    if proc.returncode not in (0, 1):
        raise ValueError("Ruff 执行失败")
    issues = []
    for item in json.loads(proc.stdout):
        path = Path(item["filename"]).relative_to(Path.cwd())
        line = path.read_text(encoding="utf-8-sig").splitlines()[item["location"]["row"] - 1]
        fingerprint = hashlib.sha256(line.strip().encode()).hexdigest()[:16]
        issues.append(f"{path.as_posix()} {item['code']} {item['message']} {fingerprint}")
    return issues


def checks(card: dict, before: dict | None) -> dict:
    if card["project"] == "frontend":
        if not Path("package.json").is_file():
            raise ValueError("请从前端仓库根目录运行")
        if before is not None:
            npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
            if not npm:
                raise ValueError("未找到 npm")
            build = subprocess.run([npm, "run", "build"])
            tests = subprocess.run([npm, "test"])
            if build.returncode or tests.returncode:
                raise ValueError(f"build={build.returncode}, test={tests.returncode}")
        return {}
    subprocess.run([sys.executable, "-B", "scripts/protected_baseline.py", "--check"], check=True)
    ensure_imports()
    issues = lint(card["allow"])
    if before is not None:
        added = Counter(issues) - Counter(before["lint"])
        if added:
            raise ValueError("新增 Ruff 问题\n" + "\n".join(added))
        run_tests(card["tests"], strict=True)
    cases = run_tests(card.get("regression", []), strict=False)
    subprocess.run([sys.executable, "-B", "scripts/protected_baseline.py", "--check"], check=True)
    if before is not None:
        diff = compare_cases(before["cases"], cases)
        print(json.dumps(diff, ensure_ascii=False))
        if diff["new_failures"] or diff["missing"]:
            raise ValueError("回归结果变差")
    return {"lint": issues, "cases": cases}


def ensure_imports() -> None:
    import ast

    root = Path("apps/api/services/cablepkg")
    if not root.is_dir():
        raise ValueError("未找到 cablepkg，请确认仓库根目录")
    for path in root.rglob("*.py"):
        if path.name == "adapters.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            modules = []
            if isinstance(node, ast.ImportFrom):
                modules = [f"{node.module or ''}.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.Import):
                modules = [n.name for n in node.names]
            if any("services.tenders" in m or "services.tender_package" in m for m in modules):
                raise ValueError(f"禁止导入 {path}:{node.lineno}")


def round_state(action, path, card, tree, reason="", reviewer="", evidence=""):
    # 单独保存每次尝试。启动外部命令前占用次数，崩溃或失败也不会退回。
    def record(suffix):
        return path.with_suffix("." + suffix + ".json")

    def write(target, value):
        with target.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=True)

    def read_record(target):
        return json.loads(target.read_bytes())

    def ensure(ok, message):
        if not ok:
            raise ValueError(message)

    token = hashlib.sha256(json.dumps([card, tree], sort_keys=True).encode()).hexdigest()
    attempts = [record(f"try{i}") for i in range(1, 4) if record(f"try{i}").exists()]
    reviews = [p for p in (record("watch"), record("watch2")) if p.exists()]
    count = len(attempts)
    success = record(f"pass{count}")
    done = record("finished")
    watch = reviews[-1] if reviews else None
    reviewed = record(f"reviewed{len(reviews)}")
    valid = count > 0 and success.exists() and read_record(success) == token
    if action == "status":
        verified = valid and reviewed.exists() and read_record(reviewed) == token
        print(json.dumps(dict(attempts=count, reviews=len(reviews), finished=done.exists(),
                              checkedSnapshot=valid, readOnlyVerified=verified)))
        return
    ensure(not done.exists(), "任务已结束，停止检查")
    if action == "check":
        ensure(count < 3 and len(reviews) < 2, "验收或复核次数已达上限，停止并交接")
        if watch and read_record(watch).get("attempt"):
            ensure(reviewed.exists(), "先结束本轮只读核验")
        if count >= 2 and not success.exists() and not record(f"pass{count-1}").exists():
            last = [read_record(p)["token"] for p in attempts[-2:]]
            ensure(last[0] != last[1], "连续两次无进展，停止并交接")
        if attempts and read_record(attempts[-1])["token"] == token:
            ensure(reason.strip(), "同一快照禁止重复验收，证据失效须说明 --reason")
        write(record(f"try{count+1}"), dict(token=token, reason=reason.strip()))
        return lambda: write(record(f"pass{count+1}"), token)
    if action == "watch":
        ensure(len(reviews) < 2, "独立复核最多两轮")
        if count:
            ensure(valid, "需要当前快照通过验收")
        if watch:
            previous = read_record(watch)
            ensure(reviewed.exists() and count > previous.get("attempt", 0),
                   "不得重复复核，须完成原只读核验并重新验收")
        write(record("watch2" if watch else "watch"), dict(card=card, tree=tree, attempt=count))
        return
    ensure(watch, "缺少只读快照")
    data = read_record(watch)
    ensure(data["card"] == card and data["tree"] == tree, "复核快照或任务卡变化")
    ensure(data.get("attempt", 0) == count, "复核轮次失效")
    if action == "unchanged":
        if not reviewed.exists():
            write(reviewed, token)
        return
    ensure(action == "finish" and valid and reviewed.exists() and read_record(reviewed) == token,
           "缺少本轮验收或独立只读核验")
    ensure(reviewer.strip() and reviewer.strip().casefold() != card["owner"].strip().casefold()
           and evidence.strip().startswith("PASS ") and evidence.strip()[5:].strip(),
           "须提供独立复核者和 PASS 依据")
    write(done, dict(reviewer=reviewer.strip(), evidence=evidence.strip(), token=token))


def main(action: str, card_path: Path, reason="", reviewer="", evidence="") -> None:
    if git("rev-parse", "--show-prefix").strip():
        raise ValueError("请从仓库根目录运行")
    card = json.loads(card_path.read_text(encoding="utf-8-sig"))
    validate(card)
    state = card_path.with_suffix(".baseline.json")
    if action == "unchanged":
        second = card_path.with_suffix(".watch2.json")
        state = second if second.exists() else card_path.with_suffix(".watch.json")
    if state.resolve().is_relative_to(Path.cwd()) and not state.resolve().is_relative_to(
        Path.cwd() / "tmp" / "agents"
    ):
        raise ValueError("任务卡请放在仓库外或 tmp/agents 下")
    for name in card["allow"]:
        if subprocess.run(["git", "check-ignore", "-q", "--", name]).returncode != 1:
            raise ValueError(f"无法跟踪授权路径 {name}")
    current = snapshot()
    if action == "watch":
        if state.exists():
            baseline = json.loads(state.read_bytes())
            if baseline["card"] != card or changed(baseline["tree"], current) - set(card["allow"]):
                raise ValueError("任务卡变化或越界写入")
        round_state(action, card_path, card, current)
        print("已记录只读快照")
        return
    if action == "begin":
        if state.exists():
            raise ValueError("已有基线，请为新任务或新一轮只读检查使用不同文件名")
        report = checks(card, None)
        if changed(current, snapshot()):
            raise ValueError("建立基线时工作区发生变化")
        with state.open("x", encoding="utf-8") as out:
            json.dump(dict(card=card, tree=current, **report), out, ensure_ascii=False)
        print("已记录", state)
        return
    before = json.loads(state.read_text(encoding="utf-8"))
    if card != before["card"]:
        raise ValueError("任务卡内容已变更")
    delta = changed(before["tree"], current)
    allowed = set(card["allow"]) if action != "unchanged" else set()
    print("变更", sorted(delta))
    if delta - allowed:
        raise ValueError(f"越界写入 {sorted(delta - allowed)}")
    mark_pass = round_state(action, card_path, card, current, reason, reviewer, evidence)
    if action == "check":
        checks(card, before)
        if changed(current, snapshot()):
            raise ValueError("验收期间工作区发生变化")
        if json.loads(card_path.read_text(encoding="utf-8-sig")) != card:
            raise ValueError("验收期间任务卡变化")
        mark_pass()
    if action != "status":
        print("PASS", action)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices="begin check watch unchanged status finish".split())
    parser.add_argument("card", type=Path)
    parser.add_argument("--reason", default="")
    parser.add_argument("--reviewer", default="")
    parser.add_argument("--evidence", default="")
    args = parser.parse_args()
    try:
        main(args.action, args.card, args.reason, args.reviewer, args.evidence)
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        ET.ParseError,
        subprocess.CalledProcessError,
    ) as exc:
        sys.exit(f"FAIL {exc}")
