# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Generates the manifest of the `tessdata_fast` languages and scripts.

The component manager (`gclaude_indexer/components.py`) only downloads
what is in the manifest, with the SHA-256 checked. GitHub does not publish
the SHA-256 of the files, only the git SHA-1: this script lists the tree of
the pinned commit, downloads each `.traineddata` (root and `script/`) and
computes the SHA-256 while the file streams by, writing nothing to disk
besides the manifest and the progress. It is the **only** place in the
project that reaches the network for this; the test suite never runs it.

Before accepting a hash, it checks the size and the SHA-1 of the git blob
against the tree, so that a truncated response does not pin a wrong hash,
and refuses the result if `por`, `eng`, `spa` or `osd` do not match the
long-standing hashes (`install.ps1`).

    python tools/generate_tessdata_manifest.py
    python tools/generate_tessdata_manifest.py --progress C:\\Temp\\tessdata-progress.json

The progress can be resumed: what was already checked is not downloaded again.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

COMMIT = "65727574dfcd264acbb0c3e07860e4e9e9b22185"
REPO = "tesseract-ocr/tessdata_fast"
TREE_URL = f"https://api.github.com/repos/{REPO}/git/trees/{COMMIT}?recursive=1"
FILE_URL = f"https://raw.githubusercontent.com/{REPO}/{COMMIT}/"
DESTINATION = ROOT / "gclaude_indexer" / "manifests" / "tessdata_fast.json"
# The four long-standing ones (`install.ps1`): changing any of them would
# swap the file that existing installations have already checked.
LONG_STANDING_HASHES = {
    "por": "c4932b937207a9514b7514d518b931a99938c02a28a5a5a553f8599ed58b7deb",
    "eng": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
    "spa": "6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464",
    "osd": "9cf5d576fcc47564f11265841e5ca839001e7e6f38ff7f7aacf46d15a96b00ff",
}
_TIMEOUT_S = 300
_HEADERS = {"User-Agent": "gclaude-indexer-manifest-generator"}


def _open(url: str):
    return urllib.request.urlopen(urllib.request.Request(url, headers=_HEADERS), timeout=_TIMEOUT_S)


def _tree() -> list[dict]:
    with _open(TREE_URL) as response:
        data = json.load(response)
    if data.get("truncated"):
        raise SystemExit("the GitHub API returned a truncated tree")
    return [
        item for item in data["tree"]
        if item["type"] == "blob" and item["path"].endswith(".traineddata")
        and item["path"].count("/") <= 1
        and (item["path"].count("/") == 0 or item["path"].startswith("script/"))
    ]


def _license() -> str:
    with _open(FILE_URL + "LICENSE") as response:
        text = response.read(4096).decode("utf-8", "replace")
    if "Apache License" in text and "Version 2.0" in text:
        return "Apache-2.0"
    raise SystemExit("licence of tessdata_fast not recognised; check the LICENSE of the repository")


def _check(item: dict) -> str:
    """SHA-256 of the file, after checking the size and the SHA-1 of the blob."""
    size = int(item["size"])
    sha256 = hashlib.sha256()
    blob = hashlib.sha1(f"blob {size}\0".encode("ascii"))
    read = 0
    with _open(FILE_URL + item["path"]) as response:
        for block in iter(lambda: response.read(1 << 20), b""):
            read += len(block)
            if read > size:
                raise ValueError(f"{item['path']}: larger than the size in the tree")
            sha256.update(block)
            blob.update(block)
    if read != size:
        raise ValueError(f"{item['path']}: {read} bytes, the tree says {size}")
    if blob.hexdigest() != item["sha"]:
        raise ValueError(f"{item['path']}: the SHA-1 of the blob does not match the tree")
    return sha256.hexdigest()


def _entry(item: dict, sha256: str, license_name: str) -> dict:
    path = item["path"]
    language = path[: -len(".traineddata")]
    return {
        "name": f"tessdata/{language}",
        "url": FILE_URL + path,
        "sha256": sha256,
        "size": int(item["size"]),
        "license": license_name,
        "kind": "file",
        "target": f"tessdata/{path}",
    }


def main(argv: list[str] | None = None) -> int:
    # No abbreviations: each option has two spellings, and a short form that
    # fits both, or another option added later, would be ambiguous.
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    # The Portuguese spellings are the ones written down in older notes and
    # scripts: they stay as aliases. The default file keeps its name so that
    # a download interrupted under the old command can still be resumed.
    parser.add_argument(
        "--progress", "--progresso", dest="progress", type=Path,
        default=Path(tempfile.gettempdir()) / "gclaude-tessdata-manifesto-progresso.json",
        help="progress file (resumable); stays outside the repository",
    )
    parser.add_argument("--parallel", "--paralelos", dest="parallel", type=int, default=6,
                        help="simultaneous downloads (default: 6)")
    args = parser.parse_args(argv)

    items = _tree()
    license_name = _license()
    progress: dict[str, str] = {}
    if args.progress.is_file():
        progress = json.loads(args.progress.read_text(encoding="utf-8"))
    # An old entry is valid only for the same blob.
    valid = {item["path"]: item for item in items}
    progress = {
        path: data for path, data in progress.items()
        if path in valid and isinstance(data, dict) and data.get("sha") == valid[path]["sha"]
    }

    pending = [item for item in items if item["path"] not in progress]
    print(f"{len(items)} files, {len(pending)} to check", flush=True)
    failures = []
    with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
        futures = {pool.submit(_check, item): item for item in pending}
        for done, future in enumerate(as_completed(futures), start=1):
            item = futures[future]
            try:
                progress[item["path"]] = {"sha": item["sha"], "sha256": future.result()}
            except Exception as exc:  # noqa: BLE001 - reported and repeatable
                failures.append(f"{item['path']}: {exc}")
                continue
            args.progress.write_text(json.dumps(progress, indent=0, sort_keys=True), encoding="utf-8")
            print(f"[{done}/{len(pending)}] {item['path']}", flush=True)
    if failures:
        print("\n".join(failures), file=sys.stderr)
        print("run it again to finish (the progress was saved)", file=sys.stderr)
        return 1

    entries = sorted(
        (_entry(item, progress[item["path"]]["sha256"], license_name) for item in items),
        key=lambda entry: entry["name"],
    )
    by_language = {entry["name"].split("/", 1)[1]: entry["sha256"] for entry in entries}
    for language, expected in LONG_STANDING_HASHES.items():
        if by_language.get(language) != expected:
            raise SystemExit(f"{language}: the hash changed ({by_language.get(language)}); manifest not written")

    manifest = {
        "format": 1,
        "source": f"https://github.com/{REPO}/tree/{COMMIT}",
        "generated_by": "tools/generate_tessdata_manifest.py",
        "components": entries,
    }
    DESTINATION.parent.mkdir(parents=True, exist_ok=True)
    DESTINATION.write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(entries)} entries in {DESTINATION}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
