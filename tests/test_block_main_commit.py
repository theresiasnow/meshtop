"""The PreToolUse guard refuses `git commit` on main, judged on the repo the command targets."""

import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".claude" / "hooks" / "block-main-commit.py"
spec = importlib.util.spec_from_file_location("block_main_commit", SCRIPT)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


def _repo(path: Path, branch: str) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    _git(path, "commit", "-q", "--allow-empty", "-m", "init")
    if branch != "main":
        _git(path, "switch", "-q", "-c", branch)
    return path


def _payload(command: str, cwd: Path) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


@pytest.fixture
def on_main(tmp_path):
    return _repo(tmp_path / "main_repo", "main")


@pytest.fixture
def on_feature(tmp_path):
    return _repo(tmp_path / "feature_repo", "fix/thing")


# ── which commands count as a commit, and where ──────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m x",
        "git add a && git commit -m x",
        "git -c user.name=t commit -m x",
        "git --no-pager commit",
        "git commit -m \"$(cat <<'EOF'\nfix: x\n\nbody\nEOF\n)\"",
    ],
)
def test_commit_commands_are_recognised(command, tmp_path):
    assert guard.commit_targets(command, tmp_path) == [tmp_path]


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git log --oneline",
        'echo "git commit is blocked on main"',
        "git push origin HEAD",
        "uv run python -m commitizen check",
        "git add commit.txt",
        "ls | grep commit",
    ],
)
def test_other_commands_are_ignored(command, tmp_path):
    assert guard.commit_targets(command, tmp_path) == []


def test_dash_c_and_cd_change_the_target(tmp_path):
    other = tmp_path / "other"
    assert guard.commit_targets(f'git -C "{other.as_posix()}" commit -m x', tmp_path) == [other]
    assert guard.commit_targets(f"git -C {other.as_posix()} commit -m x", tmp_path) == [other]
    assert guard.commit_targets(f"cd {other.as_posix()} && git commit -m x", tmp_path) == [other]
    assert guard.commit_targets("cd sub && git commit -m x", tmp_path) == [tmp_path / "sub"]


# ── the decision, on real repos ───────────────────────────────────────────────


def test_commit_on_main_is_denied(on_main):
    reason = guard.decide(_payload("git commit -m x", on_main))
    assert reason and "main" in reason and "feat/*" in reason


def test_commit_on_a_feature_branch_is_allowed(on_feature):
    assert guard.decide(_payload("git commit -m x", on_feature)) is None


def test_non_commit_commands_are_allowed_on_main(on_main):
    assert guard.decide(_payload("git status && ls", on_main)) is None


def test_the_target_repo_decides_not_the_session_directory(on_main, on_feature):
    # session sits on main, but the commit targets a repo on a feature branch: allowed
    assert guard.decide(_payload(f"git -C {on_feature.as_posix()} commit -m x", on_main)) is None
    # session sits on a feature branch, but the commit targets a repo on main: denied
    assert guard.decide(_payload(f"git -C {on_main.as_posix()} commit -m x", on_feature))
    assert guard.decide(_payload(f"cd {on_main.as_posix()} && git commit -m x", on_feature))


def test_a_compound_command_with_one_main_commit_is_denied(on_main, on_feature):
    cmd = f"git -C {on_feature.as_posix()} commit -m a && git -C {on_main.as_posix()} commit -m b"
    assert guard.decide(_payload(cmd, on_feature))


def test_master_is_protected_too(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    assert guard.decide(_payload("git commit -m x", repo))


def test_a_directory_that_is_not_a_repo_is_allowed(tmp_path):
    assert guard.decide(_payload("git commit -m x", tmp_path)) is None


# ── the hook protocol ─────────────────────────────────────────────────────────


def _run_main(monkeypatch, capsys, payload) -> tuple[int, str, str]:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    code = guard.main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_denial_is_a_pretooluse_deny_that_does_not_halt_the_turn(on_main, monkeypatch, capsys):
    code, out, _ = _run_main(monkeypatch, capsys, _payload("git commit -m x", on_main))
    assert code == 0
    body = json.loads(out)
    assert body["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert body["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert "main" in body["hookSpecificOutput"]["permissionDecisionReason"]
    assert "continue" not in body  # `continue: false` is what stopped the whole turn


def test_allowed_commands_print_nothing(on_feature, monkeypatch, capsys):
    code, out, err = _run_main(monkeypatch, capsys, _payload("git commit -m x", on_feature))
    assert (code, out, err) == (0, "", "")


def test_unparseable_input_fails_open(monkeypatch, capsys):
    code, out, err = _run_main(monkeypatch, capsys, "not json")
    assert code == 0 and out == ""
    assert "allowing" in err
