"""CI-гейт проверяем без сервера: временный git и файлы итогов раннера."""
import os
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest


BASH = shutil.which("bash")
# Без git/bash ворота не проверить. Локально — пропуск; в CI (GitHub ставит CI=true,
# раннер VPS — FRUNZE_CI=1) — ошибка: иначе пропажа git из образа молча выключила бы
# все тесты ворот, а прогон остался бы зелёным (ревью Codex 11.12.2026).
_MISSING = [t for t in ("bash", "git") if shutil.which(t) is None]
if _MISSING and (os.environ.get("CI") or os.environ.get("FRUNZE_CI")):
    raise RuntimeError(f"в CI нет {', '.join(_MISSING)}: тесты ворот деплоя не могут идти")
pytestmark = pytest.mark.skipif(bool(_MISSING), reason="bash или git отсутствует в PATH")
ROOT = Path(__file__).resolve().parents[1]
GATE = (ROOT / "scripts/ci/deploy_gate.sh").read_text(encoding="utf-8")


@pytest.fixture
def sandbox(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    runs = tmp_path / "runs"
    runs.mkdir()
    log = tmp_path / "deploy-gate.log"
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("GIT_", "DEPLOY_SKIP_")) or key in ("BASH_ENV", "ENV"):
            env.pop(key)
    env.update(
        CI_RUNS_DIR=runs.as_posix(), DEPLOY_GATE_LOG=log.as_posix(),
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Gate test", GIT_AUTHOR_EMAIL="gate@example.invalid",
        GIT_COMMITTER_NAME="Gate test", GIT_COMMITTER_EMAIL="gate@example.invalid",
    )

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, env=env, check=True,
            capture_output=True, text=True, encoding="utf-8", timeout=20,
        ).stdout.strip()

    def commit(path, text="changed\n"):
        dest = repo / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        git("add", "--all")
        git("-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
            "commit", "-qm", "fixture")
        return git("rev-parse", "HEAD")

    def run(mode, sha, state="DONE", rc="0", suffix="20261211000000-deadbeef"):
        directory = runs / f"{mode}-{sha[:12]}-{suffix}"
        directory.mkdir()
        for name, value in (("state", state), ("rc", rc)):
            if value is not None:
                (directory / name).write_text(value + "\n", encoding="utf-8")
        return directory

    def gate(sha, **extra_env):
        return subprocess.run(
            [BASH, "-s", "--", sha], input=GATE, cwd=repo,
            env={**env, **extra_env}, capture_output=True, text=True,
            encoding="utf-8", timeout=20,
        )

    git("init", "-q")
    git("config", "core.autocrlf", "false")
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY app.py /app/\nCOPY docs/kb.md /docs/\n",
                                     encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs/kb.md").write_text("runtime knowledge\n", encoding="utf-8")
    sha = commit("app.py", "print('fixture')\n")
    return SimpleNamespace(repo=repo, runs=runs, log=log, env=env, git=git,
                           commit=commit, run=run, gate=gate, sha=sha)


def refused(result):
    assert result.returncode != 0, result.stdout + result.stderr
    assert "Деплой запрещён" in result.stderr
    assert "scripts/ci/vps.sh full " in result.stderr
    assert "scripts/ci/vps.sh pg " in result.stderr


@pytest.mark.parametrize("length", [7, 12, 40])
def test_green_full_and_pg(sandbox, length):
    s = sandbox
    s.run("full", s.sha)
    s.run("pg", s.sha)
    result = s.gate(s.sha[:length])
    assert result.returncode == 0, result.stderr
    assert s.sha in result.stdout


def test_only_full_refused(sandbox):
    sandbox.run("full", sandbox.sha)
    result = sandbox.gate(sandbox.sha)
    refused(result)
    assert "DONE/rc=0: pg" in result.stderr


@pytest.mark.parametrize("state,rc", [
    ("DONE", "1"), ("RUNNING", "0"), ("QUEUED", "0"),
    (None, "0"), ("DONE", None), ("", "0"), ("DONE", ""),
])
def test_incomplete_or_failed_run_refused(sandbox, state, rc):
    sandbox.run("full", sandbox.sha)
    sandbox.run("pg", sandbox.sha, state=state, rc=rc)
    refused(sandbox.gate(sandbox.sha))


def test_any_green_run_is_sufficient(sandbox):
    s = sandbox
    s.run("full", s.sha)
    s.run("full", s.sha, rc="1", suffix="20261211000001-cafebabe")
    s.run("pg", s.sha)
    assert s.gate(s.sha).returncode == 0


@pytest.mark.parametrize("path", ["ai/x.json", "docs/guide.txt", "docs/other.md", "README.md"])
def test_docs_only_child_uses_tested_commit(sandbox, path):
    s = sandbox
    s.run("full", s.sha)
    s.run("pg", s.sha)
    target = s.commit(path)
    result = s.gate(target)
    assert result.returncode == 0, result.stderr
    assert f"проверенный коммит {s.sha}" in result.stdout


def test_code_change_refused(sandbox):
    s = sandbox
    s.run("full", s.sha)
    s.run("pg", s.sha)
    refused(s.gate(s.commit("app.py")))


@pytest.mark.parametrize("path", ["nested/note.md", "knowledge/x.md", "app/note.md"])
def test_nested_markdown_is_not_documentation(sandbox, path):
    s = sandbox
    s.run("full", s.sha)
    s.run("pg", s.sha)
    refused(s.gate(s.commit(path)))


def test_copied_docs_refused_using_target_not_checkout(sandbox):
    s = sandbox
    s.run("full", s.sha)
    s.run("pg", s.sha)
    target = s.commit("docs/kb.md")
    # A stale/edited checkout must not weaken the target's image inputs.
    (s.repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    result = s.gate(target)
    refused(result)
    assert "shipped path 'docs/kb.md'" in result.stderr


@pytest.mark.parametrize("copy", [
    "COPY docs/ /docs/",
    "ADD ./docs/ /docs/",
    "COPY --chown=1000:1000 --chmod=644 docs/kb.md docs/other.md /docs/",
    'COPY ["docs/kb.md", "/docs/kb.md"]',
    'ADD --chown=1000 ["docs/kb.md", "/docs/kb.md"]',
    "COPY docs/other.md \\\n    docs/kb.md /docs/",
    "COPY . /app/",
    "COPY /docs/kb.md /docs/",
    "COPY --link docs/kb.md /docs/",
    "copy\t--chown=1000\tdocs/kb.md /docs/",
])
def test_image_source_forms_refuse_docs_change(sandbox, copy):
    s = sandbox
    base = s.commit("Dockerfile", "FROM scratch\n" + copy + "\n")
    s.run("full", base)
    s.run("pg", base)
    result = s.gate(s.commit("docs/kb.md"))
    refused(result)
    assert "shipped path 'docs/kb.md'" in result.stderr


def test_stage_copy_and_directory_prefix_do_not_block_unshipped_docs(sandbox):
    s = sandbox
    base = s.commit("Dockerfile", "FROM scratch\nCOPY docs/kb /kb/\n"
                    "COPY --chown=1000 --from=builder docs/kb.md /docs/\n")
    s.run("full", base)
    s.run("pg", base)
    result = s.gate(s.commit("docs/kb.md"))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("dockerfile", [None, "", "not a Dockerfile\n",
    'FROM scratch\nCOPY ["docs/kb.md",\n', "FROM scratch\nCOPY docs/kb.md\n",
    "FROM scratch\nCOPY docs/ \\\n", "FROM scratch\nCOPY $SOURCE /docs/\n",
    "FROM scratch\nCOPY docs/*.md /docs/\n",
])
def test_unreadable_or_unparseable_dockerfile_refuses_shortcut(sandbox, dockerfile):
    s = sandbox
    if dockerfile is None:
        s.git("rm", "Dockerfile")
        base = s.commit("README.md", "base\n")
    else:
        base = s.commit("Dockerfile", dockerfile)
    s.run("full", base)
    s.run("pg", base)
    target = s.commit("README.md")
    # Even a readable working-tree Dockerfile cannot repair the target object.
    (s.repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    result = s.gate(target)
    refused(result)
    assert "cannot read/parse target Dockerfile" in result.stderr


def test_deleted_copied_docs_are_in_full_diff(sandbox):
    s = sandbox
    s.run("full", s.sha)
    s.run("pg", s.sha)
    s.git("rm", "docs/kb.md")
    result = s.gate(s.commit("docs/other.md"))
    refused(result)
    assert "shipped path 'docs/kb.md'" in result.stderr


def test_renaming_code_to_markdown_refused(sandbox):
    s = sandbox
    s.run("full", s.sha)
    s.run("pg", s.sha)
    (s.repo / "app.py").rename(s.repo / "app.md")
    refused(s.gate(s.commit("README.md")))


def test_results_from_different_commits_do_not_combine(sandbox):
    s = sandbox
    s.run("full", s.sha)
    target = s.commit("README.md")
    s.run("pg", target)
    refused(s.gate(target))


def test_only_last_30_first_parent_ancestors(sandbox):
    s = sandbox
    s.run("full", s.sha)
    s.run("pg", s.sha)
    for i in range(30):
        target = s.commit("README.md", str(i))
    assert s.gate(target).returncode == 0
    refused(s.gate(s.commit("README.md", "outside window")))


def test_tested_side_parent_is_not_used(sandbox):
    s = sandbox
    s.git("checkout", "-qb", "side")
    side = s.commit("docs/side.md")
    s.run("full", side)
    s.run("pg", side)
    s.git("checkout", "-qb", "mainline", s.sha)
    s.commit("docs/main.md")
    s.git("-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
          "merge", "--no-ff", "-qm", "fixture merge", "side")
    refused(s.gate(s.git("rev-parse", "HEAD")))


def test_override_without_reason_refused(sandbox):
    refused(sandbox.gate(sandbox.sha, DEPLOY_SKIP_CI_GATE="1"))
    assert not sandbox.log.exists()


def test_override_with_reason_is_logged(sandbox):
    s = sandbox
    s.log.write_text("previous entry\n", encoding="utf-8")
    result = s.gate(s.sha, DEPLOY_SKIP_CI_GATE="1", DEPLOY_SKIP_REASON="срочный\nоткат")
    assert result.returncode == 0, result.stderr
    assert "!!! ВНИМАНИЕ" in result.stderr
    lines = s.log.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "previous entry"
    assert len(lines) == 2
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\t" + s.sha + r"\tсрочный откат", lines[1])


def test_override_log_write_failure_refused(sandbox):
    refused(sandbox.gate(sandbox.sha, DEPLOY_SKIP_CI_GATE="1",
                        DEPLOY_SKIP_REASON="test", DEPLOY_GATE_LOG=sandbox.repo.as_posix()))


@pytest.mark.parametrize("sha", ["", "HEAD", "--help", "123456", "a" * 41, "f" * 40])
def test_bad_sha_refused(sandbox, sha):
    result = sandbox.gate(sha)
    refused(result)
    assert "scripts/ci/vps.sh full <ref>" in result.stderr


@pytest.mark.parametrize("bootstrap", [False, True])
@pytest.mark.parametrize("green", [False, True])
def test_deploy_integration_before_checkout(sandbox, bootstrap, green):
    s = sandbox
    target = s.commit("scripts/ci/deploy_gate.sh", GATE)
    s.git("update-ref", "refs/remotes/origin/deploy-test", target)
    if bootstrap:
        # Целевой коммит уже доступен, но текущий checkout ещё без гейта.
        s.git("checkout", "--detach", s.sha)
    if green:
        s.run("full", target)
        s.run("pg", target)
    deploy = (ROOT / "scripts/deploy_prod.sh").read_text(encoding="utf-8")
    block = deploy.split('git fetch -q origin "$BRANCH"\n', 1)[1].split(
        'git checkout -q -B "$BRANCH" "origin/$BRANCH"', 1)[0]
    result = subprocess.run(
        [BASH, "-s"], input='set -euo pipefail\nAPP_DIR=$PWD\nBRANCH=deploy-test\n'
        + block + '\nprintf checkout-reached\n', cwd=s.repo, env=s.env,
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert result.returncode == (0 if green else 1), result.stderr
    assert ("checkout-reached" in result.stdout) == green
