from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "daily-update.yml"


def _extract_step_run_block(workflow_text: str, step_name: str) -> str:
    """Extract the indented `run: |` shell script for a named workflow step."""
    lines = workflow_text.splitlines()
    step_header = f"- name: {step_name}"
    start_idx = None
    for i, line in enumerate(lines):
        if line.strip() == step_header:
            start_idx = i
            break
    assert start_idx is not None, f"Step {step_name!r} not found in daily-update.yml"

    run_idx = None
    run_indent = 0
    for i in range(start_idx + 1, len(lines)):
        stripped = lines[i].lstrip()
        if stripped.startswith("- name:"):
            break
        if stripped == "run: |":
            run_idx = i
            run_indent = len(lines[i]) - len(stripped)
            break
    assert run_idx is not None, f"`run: |` block not found for step {step_name!r}"

    block_lines: list[str] = []
    for i in range(run_idx + 1, len(lines)):
        line = lines[i]
        if line.strip() == "":
            block_lines.append("")
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= run_indent:
            break
        block_lines.append(line)

    return textwrap.dedent("\n".join(block_lines)).strip() + "\n"


def test_daily_workflow_has_no_secrets_in_if_expressions() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    for lineno, line in enumerate(text.splitlines(), start=1):
        if re.match(r"^\s*if\s*:", line):
            assert "secrets." not in line, (
                f"Line {lineno} references `secrets.*` inside an `if:` expression: {line}"
            )


def test_daily_workflow_preserves_permissions_and_existing_steps() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    # Permissions
    assert "contents: write" in text
    assert "pages: write" in text
    assert "id-token: write" in text
    assert "issues: write" in text

    # Existing steps & deploy job preserved
    assert "Restore SQLite state cache" in text
    assert "Upload per-run audit artifacts" in text
    assert "Configure GitHub Pages" in text
    assert "Upload static site artifact for GitHub Pages" in text
    assert "Fail step if any collector or pipeline step failed" in text
    assert "Notify failure via Webhook (optional)" in text
    assert "Raise visible GitHub Issue alert on failure" in text
    assert "Deploy to GitHub Pages" in text

    # Webhook step uses `if: failure()` and passes secret via env
    assert re.search(
        r"- name: Notify failure via Webhook \(optional\)\n\s+if: failure\(\)\n",
        text,
    )
    assert "ALERT_WEBHOOK_URL: ${{ secrets.DEALINTEL_ALERT_WEBHOOK_URL }}" in text


@pytest.mark.parametrize("webhook_value", [None, "", "   "])
def test_webhook_inline_script_exits_cleanly_when_unset_or_empty(
    webhook_value: str | None,
) -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    run_block = _extract_step_run_block(text, "Notify failure via Webhook (optional)")
    match = re.search(r"<<'PY'\n(.*?)\nPY\s*$", run_block, re.DOTALL)
    assert match is not None, "Inline Python script not found in webhook step"
    py_script = match.group(1)

    env = dict(os.environ)
    env["RUN_URL"] = "https://github.com/571242/DealIntel-Center/actions/runs/12345"
    if webhook_value is None:
        env.pop("ALERT_WEBHOOK_URL", None)
    else:
        env["ALERT_WEBHOOK_URL"] = webhook_value

    proc = subprocess.run(
        [sys.executable, "-c", py_script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "skipping webhook alert" in proc.stdout.lower()


def test_commit_step_stages_only_data_and_skips_when_unchanged(tmp_path: Path) -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    commit_script = _extract_step_run_block(text, "Commit and push daily brief data")

    assert "git add -- data/" in commit_script
    assert "git diff --cached --quiet" in commit_script
    assert "[skip ci]" in commit_script

    bare_remote = tmp_path / "remote.git"
    work_repo = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
    subprocess.run(
        ["git", "clone", str(bare_remote), str(work_repo)],
        check=True,
        capture_output=True,
    )

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=work_repo,
            capture_output=True,
            text=True,
            check=True,
        )

    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")
    (work_repo / ".gitignore").write_text(
        (REPO_ROOT / ".gitignore").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (work_repo / "README.md").write_text("# DealIntel\n", encoding="utf-8")
    git("add", ".gitignore", "README.md")
    git("commit", "-m", "initial commit")
    git("push", "-u", "origin", "HEAD")

    initial_sha = git("rev-parse", "HEAD").stdout.strip()

    # Case 1: data/ does not exist yet -> exits 0, no commit
    res1 = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", commit_script],
        cwd=work_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res1.returncode == 0, res1.stderr
    assert git("rev-parse", "HEAD").stdout.strip() == initial_sha

    # Case 2: data/ has a new brief file, plus untracked/ignored files outside data/
    (work_repo / "data").mkdir()
    (work_repo / "data" / "brief-2027-01-01.json").write_text('{"items": []}\n', encoding="utf-8")
    (work_repo / "storage").mkdir()
    (work_repo / "storage" / "dealintel.db").write_text("db", encoding="utf-8")
    (work_repo / "site").mkdir()
    (work_repo / "site" / "index.html").write_text("<html></html>", encoding="utf-8")
    (work_repo / "README.md").write_text("# DealIntel updated\n", encoding="utf-8")

    res2 = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", commit_script],
        cwd=work_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr

    new_sha = git("rev-parse", "HEAD").stdout.strip()
    assert new_sha != initial_sha
    commit_msg = git("log", "-1", "--pretty=%s").stdout.strip()
    assert "[skip ci]" in commit_msg

    committed_files = git(
        "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"
    ).stdout.splitlines()
    assert committed_files == ["data/brief-2027-01-01.json"]

    # Remote received the pushed commit
    remote_sha = subprocess.run(
        ["git", "--git-dir", str(bare_remote), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert remote_sha == new_sha

    # Case 3: Re-running with unchanged data/ -> exits 0, no new commit
    res3 = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", commit_script],
        cwd=work_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res3.returncode == 0, res3.stderr
    assert git("rev-parse", "HEAD").stdout.strip() == new_sha
