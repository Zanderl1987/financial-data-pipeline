"""The ledger's files, in a private GitHub repo (or a local folder for replays).

Every file is written once and never changed: `create` refuses an existing path.
GitHub stamps each commit, so the private repo's history shows that orders were
on record before the close that filled them.
"""
from __future__ import annotations

import base64
import io
import json
import tarfile
from pathlib import Path

import requests

API = "https://api.github.com/repos"
ROOT = "ledger/"


class AlreadyExists(Exception):
    pass


def orders_path(session) -> str:
    return f"{ROOT}orders/{session}.json"


def fills_path(session) -> str:
    return f"{ROOT}fills/{session}.json"


LAUNCH_PATH = f"{ROOT}launch.json"


class GitHubStore:
    def __init__(self, repo: str, token: str):
        if not repo or not token:
            raise ValueError("log repo/token not configured")
        self._repo = repo
        self._h = {"Authorization": f"Bearer {token}",
                   "Accept": "application/vnd.github+json"}

    def load(self) -> dict[str, dict]:
        """Every ledger file as {path: content}, from one download."""
        r = requests.get(f"{API}/{self._repo}/tarball", headers=self._h, timeout=60)
        r.raise_for_status()
        out = {}
        with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as t:
            for m in t:
                path = m.name.partition("/")[2]        # drop the owner-repo-sha folder
                if m.isfile() and path.startswith(ROOT) and path.endswith(".json"):
                    out[path] = json.loads(t.extractfile(m).read().decode("utf-8"))
        return out

    def create(self, path: str, content: dict) -> None:
        text = json.dumps(content, indent=1)
        body = {"message": f"add {path}",
                "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
        url = f"{API}/{self._repo}/contents/{path}"
        for attempt in range(3):
            # no "sha" in the body: GitHub then refuses to replace an existing file
            r = requests.put(url, headers=self._h, json=body, timeout=30)
            if r.status_code == 409 and attempt < 2:
                continue
            if r.status_code == 422:
                g = requests.get(url, headers=self._h, timeout=30)
                if g.status_code == 200:
                    raise AlreadyExists(path)
            r.raise_for_status()
            return


class DirStore:
    def __init__(self, root):
        self._root = Path(root)

    def load(self) -> dict[str, dict]:
        return {p.relative_to(self._root).as_posix(): json.loads(p.read_text(encoding="utf-8"))
                for p in sorted((self._root / ROOT).rglob("*.json"))}

    def create(self, path: str, content: dict) -> None:
        p = self._root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(p, "x", encoding="utf-8") as f:
                json.dump(content, f, indent=1)
        except FileExistsError:
            raise AlreadyExists(path) from None
