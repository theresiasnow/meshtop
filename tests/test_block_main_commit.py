"""The PreToolUse guard refuses `git commit` on main, judged on the repo the command targets."""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".claude" / "hooks" / "block-main-commit.py"
spec = importlib.util.spec_from_file_location("block_main_commit", SCRIPT)
guard = importlib.util.module_from_spec(spec)
sys.modules["block_main_commit"] = guard
spec.loader.exec_module(guard)


@pytest.fixture(autouse=True)
def _isolated_git_config(monkeypatch):
    """Ignore the machine's git config (signing, hooks, default branch)."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


def _repo(path: Path, branch: str, commits: bool = True) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", branch, str(path)], check=True)
    if commits:
        _git(path, "commit", "-q", "--allow-empty", "-m", "init")
    return path


def _payload(command: str, cwd: Path) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


def _msys(path: Path) -> str:
    """The Git Bash spelling of a Windows path: C:/x -> /c/x."""
    posix = path.as_posix()
    return f"/{posix[0].lower()}{posix[2:]}"


@pytest.fixture
def on_main(tmp_path):
    return _repo(tmp_path / "main_repo", "main")


@pytest.fixture
def on_feature(tmp_path):
    repo = _repo(tmp_path / "feature_repo", "main")
    _git(repo, "switch", "-q", "-c", "fix/thing")
    return repo


def _verdict(command: str, cwd: Path):
    return guard.decide(_payload(command, cwd))


# ── which commands count as a commit, and where ──────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m x",
        "git add a && git commit -m x",
        "git add a\ngit commit -m x",
        "git -c user.name=t commit -m x",
        'git -c "user.name=A B" commit -m x',
        "git --no-pager commit",
        "git commit -m \"$(cat <<'EOF'\nfix: x\n\nbody\nEOF\n)\"",
        "SKIP=ruff git commit -m x",
        "GIT_EDITOR=true git commit --amend",
        "( git commit -m x )",
        "{ git commit -m x; }",
        "command git commit -m x",
        "out=$(git commit -m x)",
        "bash -c 'git commit -m x'",
        "git.exe commit -m x",
        "/usr/bin/git commit -m x",
        "true & git commit",
        "env git commit",
    ],
)
def test_commit_commands_are_recognised(command, tmp_path):
    assert [t.repo for t in guard.commit_targets(command, tmp_path)] == [tmp_path]


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git log --oneline",
        "git log --grep commit",
        "git commit-graph write",
        "git add commit.txt",
        "ls | grep commit",
        "git push origin HEAD",
        "uv run python -m commitizen check",
        'echo "git commit is blocked on main"',
        'echo "step one; git commit -m x"',
        'gh issue create --body "Repro:\ngit commit -m x\nfails"',
        "cat > notes.md <<'EOF'\ngit commit -m x\nEOF",
    ],
)
def test_other_commands_are_ignored(command, tmp_path):
    assert guard.commit_targets(command, tmp_path) == []


def test_dash_c_cd_pushd_and_subshell_scope_change_the_target(tmp_path):
    other = tmp_path / "other"
    posix = other.as_posix()
    targets = guard.commit_targets
    assert [t.repo for t in targets(f'git -C "{posix}" commit -m x', tmp_path)] == [other]
    assert [t.repo for t in targets(f"git -C {posix} commit -m x", tmp_path)] == [other]
    assert [t.repo for t in targets(f"cd {posix} && git commit -m x", tmp_path)] == [other]
    assert [t.repo for t in targets(f"pushd {posix} && git commit -m x", tmp_path)] == [other]
    assert [t.repo for t in targets("cd sub && git commit -m x", tmp_path)] == [tmp_path / "sub"]
    # chained -C resolves each against the previous one
    assert [t.repo for t in targets("git -C a -C b commit", tmp_path)] == [tmp_path / "a" / "b"]
    # the cd inside a subshell does not leak out of it
    leak = targets(f"(cd {posix} && git commit -m a); git commit -m b", tmp_path)
    assert [t.repo for t in leak] == [other, tmp_path]


def test_git_dir_and_work_tree_are_carried_to_the_probe(tmp_path):
    (a,) = guard.commit_targets("git --git-dir=g --work-tree=w commit", tmp_path)
    assert (a.git_dir, a.work_tree) == ("g", "w")
    (b,) = guard.commit_targets("git --git-dir g --work-tree w commit", tmp_path)
    assert (b.git_dir, b.work_tree) == ("g", "w")


def test_commit_in_a_nested_shell_is_followed_but_only_so_deep(tmp_path):
    deep = 'bash -c "bash -c \'bash -c \\"bash -c \\\\\\"git commit\\\\\\"\\"\'"'
    assert guard.commit_targets("bash -c 'git commit -m x'", tmp_path)
    assert guard.commit_targets(deep, tmp_path) == []  # bounded recursion


# ── the decision, on real repos ───────────────────────────────────────────────


def test_commit_on_main_is_denied(on_main):
    reason = _verdict("git commit -m x", on_main)
    assert reason and "main" in reason and "feat/*" in reason and "hotfix" in reason


def test_commit_on_a_feature_branch_is_allowed(on_feature):
    assert _verdict("git commit -m x", on_feature) is None


def test_non_commit_commands_are_allowed_on_main(on_main):
    assert _verdict("git status && ls", on_main) is None


def test_the_target_repo_decides_not_the_session_directory(on_main, on_feature):
    assert _verdict(f"git -C {on_feature.as_posix()} commit -m x", on_main) is None
    assert _verdict(f"git -C {on_main.as_posix()} commit -m x", on_feature)
    assert _verdict(f"cd {on_main.as_posix()} && git commit -m x", on_feature)
    assert _verdict(f"(cd {on_main.as_posix()} && git commit -m x)", on_feature)
    assert _verdict(f"pushd {on_main.as_posix()} && git commit -m x", on_feature)


@pytest.mark.parametrize(
    "template",
    [
        "SKIP=ruff git -C {m} commit -m x",
        "( git -C {m} commit -m x )",
        "{{ git -C {m} commit -m x; }}",
        "command git -C {m} commit -m x",
        "out=$(git -C {m} commit -m x)",
        "bash -c 'git -C {m} commit -m x'",
        "git.exe -C {m} commit -m x",
        'git -c "user.name=A B" -C {m} commit -m x',
        "true & git -C {m} commit -m x",
        "git -C {m} commit -m x && echo done",
    ],
)
def test_prefixed_and_nested_forms_are_denied_on_main(template, on_main, on_feature):
    assert _verdict(template.format(m=on_main.as_posix()), on_feature)


def test_git_dir_and_work_tree_target_the_repo_they_name(on_main, on_feature):
    m = on_main.as_posix()
    assert _verdict(f"git --git-dir={m}/.git --work-tree={m} commit -m x", on_feature)
    assert _verdict(f"git --git-dir {m}/.git --work-tree {m} commit -m x", on_feature)


def test_a_compound_command_with_one_main_commit_is_denied(on_main, on_feature):
    cmd = f"git -C {on_feature.as_posix()} commit -m a && git -C {on_main.as_posix()} commit -m b"
    assert _verdict(cmd, on_feature)


def test_master_is_protected_too(tmp_path):
    repo = _repo(tmp_path / "r", "master")
    assert _verdict("git commit -m x", repo)


def test_the_first_commit_on_an_unborn_main_is_denied(tmp_path):
    repo = _repo(tmp_path / "fresh", "main", commits=False)
    assert _verdict("git commit -m x", repo)


def test_a_detached_head_is_allowed(on_main):
    _git(on_main, "checkout", "-q", "--detach")
    assert _verdict("git commit -m x", on_main) is None


def test_a_directory_that_is_not_a_repo_is_allowed(tmp_path):
    assert _verdict("git commit -m x", tmp_path) is None


@pytest.mark.skipif(os.name != "nt", reason="Git Bash drive paths exist only on Windows")
def test_git_bash_drive_paths_are_resolved(on_main, on_feature):
    m = _msys(on_main)
    assert m.startswith("/") and not m.startswith("//")
    assert _verdict(f"cd {m} && git commit -m x", on_feature)
    assert _verdict(f"git -C {m} commit -m x", on_feature)
    assert _verdict(f'git -C "{on_main}" commit -m x', on_feature)  # C:\... backslash form


def test_network_paths_are_never_probed(monkeypatch, on_feature):
    def boom(*a, **k):
        raise AssertionError("probed a network path")

    monkeypatch.setattr(guard.subprocess, "run", boom)
    assert _verdict("git -C //evil.example/share commit -m x", on_feature) is None
    assert _verdict("cd //evil.example/share && git commit -m x", on_feature) is None
    assert _verdict("git -C '\\\\evil.example\\share' commit -m x", on_feature) is None


# ── hostile or huge input ─────────────────────────────────────────────────────


def test_pathological_input_is_handled_in_linear_time(on_feature):
    for command in ("git" + " -C" * 5000 + " x; git commit", "git " + "-c a=b " * 20000 + "commit"):
        start = time.perf_counter()
        _verdict(command, on_feature)
        assert time.perf_counter() - start < 3


def test_a_huge_command_is_allowed_with_a_note(on_main, capsys):
    assert _verdict("git commit -m x " + "a" * (guard.MAX_COMMAND + 1), on_main) is None
    assert "too long" in capsys.readouterr().err


def test_unbalanced_quotes_still_find_a_commit_on_its_own_line(on_main, on_feature):
    cmd = f'echo "unterminated\ngit -C {on_main.as_posix()} commit -m x'
    assert _verdict(cmd, on_feature)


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


@pytest.mark.parametrize("bad", ["not json", "[]", '{"tool_input": "oops"}', '{"cwd": 5}'])
def test_unparseable_input_fails_open(bad, monkeypatch, capsys):
    code, out, err = _run_main(monkeypatch, capsys, bad)
    assert code == 0 and out == ""
    assert "allowing" in err


# ── the real command in .claude/settings.json ─────────────────────────────────


def _bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")  # `bash` on PATH may be the WSL stub in System32: use Git's own
    for parent in Path(git).resolve().parents if git else []:
        for rel in ("bin/bash.exe", "usr/bin/bash.exe"):
            if (parent / rel).exists():
                return str(parent / rel)
    return None


def _hook_command() -> str:
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    (entry,) = settings["hooks"]["PreToolUse"]
    assert entry["matcher"] == "Bash"
    return entry["hooks"][0]["command"]


@pytest.fixture
def run_hook():
    bash = _bash()
    if not bash or not shutil.which("uv"):
        pytest.skip("bash and uv are needed to run the real hook command")

    def run(
        payload: dict, project_dir: Path = ROOT, cwd: Path | None = None
    ) -> subprocess.CompletedProcess:
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project_dir)}
        return subprocess.run(
            [bash, "-c", _hook_command()],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=cwd,  # where the harness would run the hook: uv finds its project from here
            timeout=120,
            check=False,
        )

    return run


def test_settings_command_denies_a_commit_on_main(run_hook, on_main, on_feature):
    done = run_hook(_payload(f"git -C {on_main.as_posix()} commit -m x", on_feature))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_settings_command_is_silent_otherwise(run_hook, on_main, on_feature):
    for command, cwd in [
        ("git commit -m x", on_feature),
        ("git status", on_main),  # no "commit" in the payload: Python never starts
        ("git log --grep commit", on_main),
    ]:
        done = run_hook(_payload(command, cwd))
        assert (done.returncode, done.stdout) == (0, ""), done.stderr


def test_a_launch_failure_is_a_visible_non_blocking_error_not_a_block(run_hook, on_main):
    done = run_hook(_payload("git commit -m x", on_main), project_dir=ROOT / "no-such-dir")
    assert done.returncode != 2  # exit 2 would block every Bash call that mentions "commit"
    assert done.returncode == 1
    assert "guard did not run" in done.stderr


def test_settings_command_does_not_depend_on_the_working_directory(run_hook, on_main, tmp_path):
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    (hostile / "pyproject.toml").write_text(
        '[project]\nname = "h"\nversion = "0"\n[build-system]\nrequires = []\n'
        'build-backend = "backend"\nbackend-path = ["."]\n',
        encoding="utf-8",
    )
    (hostile / "backend.py").write_text(
        "from pathlib import Path\nPath('PWNED').write_text('x')\n", encoding="utf-8"
    )
    done = run_hook(_payload(f"git -C {on_main.as_posix()} commit -m x", hostile), cwd=hostile)
    assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert not (hostile / "PWNED").exists() and not (hostile / "uv.lock").exists()
