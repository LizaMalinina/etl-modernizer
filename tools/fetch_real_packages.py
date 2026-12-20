"""Download the corpus of real, publicly available SSIS packages.

Every repository below is published under the MIT licence. Files are fetched
at a pinned commit so that results are repeatable, and written to
.cache/real_packages/<owner>__<repo>/<path in repo>. Nothing is executed.

    python tools/fetch_real_packages.py [--out .cache/real_packages]

A small selection of these packages is kept in tests/fixtures/real with
attribution; this script fetches all of them for a full run of
tools/corpus_report.py.
"""
from __future__ import annotations

import argparse
import json
import urllib.parse
import urllib.request
from pathlib import Path

# (owner/repo, commit, licence, where the licence is stated)
CORPUS = [
    ("microsoft/sql-server-samples", "f0c567a6bd948c94685f3b7fbe6fedbebfe1c883", "MIT", "license.txt"),
    ("PacktPublishing/SQL-Server-2017-Integration-Services-Cookbook", "de3ca78b4c3078068afba192020b5841b974daa3", "MIT", "LICENSE"),
    ("PacktPublishing/ETL-with-Azure-Cookbook", "1f84f01d8a71a5a7a0992115dedf174b184403fc", "MIT", "LICENSE"),
    ("PacktPublishing/Azure-Data-Engineering-Cookbook", "1291f97df2ed4ee6c22e09a04fcfc69ea0f845b7", "MIT", "LICENSE"),
]
AGENT = {"User-Agent": "etl-modernizer-corpus-fetch"}


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=AGENT), timeout=120) as r:
        return r.read()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", type=Path, default=Path(".cache/real_packages"))
    out = ap.parse_args().out
    total = 0
    for repo, sha, licence, _where in CORPUS:
        tree = json.loads(get(f"https://api.github.com/repos/{repo}/git/trees/{sha}?recursive=1"))
        if tree.get("truncated"):
            raise SystemExit(f"{repo}: tree listing truncated, cannot enumerate packages")
        blobs = [t["path"] for t in tree["tree"] if t["type"] == "blob"]
        paths = [p for p in blobs if p.lower().endswith(".dtsx")]
        folders = {p.rsplit("/", 1)[0] for p in paths}
        # project connection managers and parameters that sit next to the packages
        extras = [p for p in blobs if p.lower().endswith((".conmgr", ".params")) and p.rsplit("/", 1)[0] in folders]
        base = out / repo.replace("/", "__")
        for p in paths + extras:
            target = base / p
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(get(f"https://raw.githubusercontent.com/{repo}/{sha}/{urllib.parse.quote(p)}"))
        print(f"{repo}@{sha[:10]} ({licence}): {len(paths)} packages, {len(extras)} project files")
        total += len(paths)
    print(f"{total} packages in {out}")


if __name__ == "__main__":
    main()
