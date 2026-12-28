"""Small JavaScript projects for the quality checks' tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

AUTH_TS = """\
const KEY = "token";
export function getAccessToken(): string | null {
  return sessionStorage.getItem(KEY);
}
export async function refreshAccessToken(): Promise<string | null> {
  const r = await fetch("/api/auth/refresh/", { method: "POST" });
  return r.ok ? "new" : null;
}
/** A fetch wrapper that automatically refreshes the JWT access token on 401. */
export async function authenticatedFetch(input: string, init?: RequestInit): Promise<Response> {
  const doFetch = (token: string | null) => {
    const headers = new Headers(init?.headers);
    if (token) {
      headers.set("Authorization", `Bearer ${token}`);
    }
    return fetch(input, { ...init, headers });
  };
  let response = await doFetch(getAccessToken());
  if (response.status === 401) {
    const fresh = await refreshAccessToken();
    if (fresh) {
      response = await doFetch(fresh);
    }
  }
  return response;
}
"""


def client(name: str) -> str:
    """An API client file that uses the helper four times."""
    return 'import { authenticatedFetch } from "@/api/auth";\n' + "".join(
        f'export async function {name}{i}() {{ return authenticatedFetch("/api/{name}/{i}"); }}\n'
        for i in range(4)
    )


BYPASS_TS = """\
import { getAccessToken } from "@/api/auth";
export async function getSession(id: string) {
  const token = getAccessToken();
  const response = await fetch(`/api/whiteboard/${id}/`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  return response.json();
}
export async function saveState(id: string) {
  const token = getAccessToken();
  return fetch(`/api/whiteboard/${id}/states/`, {
    method: "POST",
    headers: { Authorization: `Bearer ${token}` },
  });
}
"""


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def write(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def project(tmp_path: Path, **extra: str) -> tuple[Path, str]:
    """A repo with the helper, two clients that use it and a file that bypasses it; the commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    write(
        repo,
        {
            "frontend/src/api/auth.ts": AUTH_TS,
            "frontend/src/api/rubrics.ts": client("rubrics"),
            "frontend/src/api/school.ts": client("school"),
            "frontend/src/api/whiteboardService.ts": BYPASS_TS,
            **extra,
        },
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def commit(repo: Path, files: dict[str, str]) -> None:
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
