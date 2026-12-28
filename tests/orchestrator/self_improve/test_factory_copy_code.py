"""The evaluator reads a finished workflow's code from the factory's own local copy.

When the evaluation runs (right after the Draft MR opens) the version is not saved yet, so the copy
has ``refs/factory/<workflow>/iter-N`` but no ``final``. Successful engineering runs store no patch,
so before this the judge saw no code at all whenever the app could not run live.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

from gtaf_factory.orchestrator.self_improve import pipeline
from gtaf_factory.orchestrator.self_improve.live.runtime import GitReader, LocalRuntime


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "HOME": str(repo.parent),
            "PATH": "/usr/bin:/bin:/usr/local/bin",
        },
    )
    return out.stdout.strip()


def _copy_with_iterations(
    tmp_path: Path, workflow_id: uuid.UUID, iterations: int
) -> tuple[Path, str, str]:
    """A local copy holding the base and ``iterations`` commits under refs/factory/<wf>/iter-N."""
    repo = tmp_path / "copy" / "repo"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src" / "search.js").write_text("export const search = () => [];\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", f"refs/factory/{workflow_id}/base", base)
    head = base
    for n in range(1, iterations + 1):
        (repo / "src" / "search.js").write_text(f"export const search = (q) => [q, {n}];\n")
        _git(repo, "commit", "-qam", f"iteration {n}")
        head = _git(repo, "rev-parse", "HEAD")
        _git(repo, "update-ref", f"refs/factory/{workflow_id}/iter-{n}", head)
    # The factory moves its working branch back; the iterations stay reachable only by their refs.
    _git(repo, "reset", "-q", "--hard", base)
    return repo, base, head


def _dossier(workflow_id: uuid.UUID, base: str | None, head: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        workflow_id=workflow_id,
        project_path="group/app",
        base_sha=base,
        head_sha=head,
        raw_statement="make the search work",
    )


def test_refs_put_final_first_then_newest_iteration(tmp_path: Path) -> None:
    wf = uuid.uuid4()
    repo, _base, head = _copy_with_iterations(tmp_path, wf, 11)
    order = [r.rsplit("/", 1)[-1] for r in pipeline._workflow_refs(repo, wf)]
    assert order[:3] == ["iter-11", "iter-10", "iter-9"]  # numeric, not text order
    assert order[-1] == "base"
    _git(repo, "update-ref", f"refs/factory/{wf}/final", head)
    assert pipeline._workflow_refs(repo, wf)[0] == f"refs/factory/{wf}/final"


def test_refs_of_an_unknown_workflow_fall_back_to_final(tmp_path: Path) -> None:
    repo, _base, _head = _copy_with_iterations(tmp_path, uuid.uuid4(), 1)
    other = uuid.uuid4()
    assert pipeline._workflow_refs(repo, other) == [f"refs/factory/{other}/final"]


def test_a_demo_copy_can_fetch_the_change_before_the_version_is_saved(
    tmp_path: Path, monkeypatch
) -> None:
    wf = uuid.uuid4()
    repo, base, head = _copy_with_iterations(tmp_path, wf, 3)
    demo = tmp_path / "demo"
    # --no-local: transfer only what branches reach, like a separate demo copy would hold.
    subprocess.run(["git", "clone", "-q", "--no-local", str(repo), str(demo)], check=True)
    reader = GitReader(LocalRuntime(), str(demo))
    assert reader.has_commit(base) and not reader.has_commit(head)

    monkeypatch.setattr(pipeline, "_factory_copy_repos", lambda dossier: [repo])
    sources = pipeline.factory_copy_sources(_dossier(wf, base, head))
    assert all(ref.startswith(f"refs/factory/{wf}/") for _, ref in sources)
    assert not any(ref.endswith("/final") for _, ref in sources)  # no saved version yet
    remote, ref = sources[0]
    assert reader.fetch(remote, ref).ok
    assert reader.has_commit(head)


def test_the_judge_reads_the_final_code_from_the_local_copy(tmp_path: Path, monkeypatch) -> None:
    wf = uuid.uuid4()
    repo, base, head = _copy_with_iterations(tmp_path, wf, 2)
    monkeypatch.setattr(pipeline, "_factory_copy_repos", lambda dossier: [repo])

    view = pipeline.code_view_from_factory_copy(_dossier(wf, base, head))
    assert view is not None
    assert "+export const search = (q) => [q, 2];" in view.diff_text
    assert "src/search.js [CHANGED]" in view.excerpts
    assert view.head_sha == head


def test_no_code_view_without_both_commits(tmp_path: Path, monkeypatch) -> None:
    wf = uuid.uuid4()
    repo, base, _head = _copy_with_iterations(tmp_path, wf, 1)
    monkeypatch.setattr(pipeline, "_factory_copy_repos", lambda dossier: [repo])
    assert pipeline.code_view_from_factory_copy(_dossier(wf, base, "f" * 40)) is None
    assert pipeline.code_view_from_factory_copy(_dossier(wf, None, None)) is None
    monkeypatch.setattr(pipeline, "_factory_copy_repos", lambda dossier: [])
    assert pipeline.code_view_from_factory_copy(_dossier(wf, base, _head)) is None
