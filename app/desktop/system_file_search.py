"""Fast, precision-ranked local Windows/cross-platform file search.

Search strategy (strictly bounded, zero wrong-file guessing):
1. Optional Tier 1: Voidtools Everything CLI (``es.exe``) if installed on PATH
   (<10 ms whole-system NTFS MFT lookup).
2. Tier 2: Pure-Python ``os.scandir`` fast path:
   - First checks ``preferred_dirs`` (remembered folder, then standard user dirs)
     for <5 ms hits.
   - If no high-confidence hit is found (or ``whole_home=True``), runs a pruned,
     time/depth/entry-bounded ``os.scandir`` walk across ``Path.home()`` skipping
     noise/system trees (``.git``, ``.venv``, ``node_modules``, ``AppData``, etc.).

Precision guardrails:
- Rejects pronouns/noise words (``it``, ``that``, ``this``, ``file``, ``folder``)
  so ``"open it"`` can NEVER substring-match ``digitally-signed.jpeg``!
- Substring matching requires ``len(normalized_query) >= 4``.
- Returns tied top matches explicitly so callers ask the user instead of guessing.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

PRONOUN_OR_GENERIC_QUERIES = frozenset(
    {
        "it",
        "that",
        "this",
        "them",
        "those",
        "these",
        "one",
        "it again",
        "same",
        "last",
        "file",
        "the file",
        "that file",
        "this file",
        "same file",
        "last file",
        "folder",
        "the folder",
        "that folder",
        "this folder",
    }
)

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".cache",
        "appdata",
        "application data",
        "local settings",
        "$recycle.bin",
        "system volume information",
    }
)


@dataclass(frozen=True)
class FileMatch:
    path: Path
    score: int
    source: str  # "preferred" | "home_scan" | "everything"


def normalize_tokens(text: str) -> list[str]:
    return [tok for tok in re.split(r"[^a-z0-9]+", (text or "").lower()) if tok]


def is_pronoun_or_generic(query: str) -> bool:
    clean = re.sub(r"[^a-z0-9\s]+", " ", (query or "").lower()).strip()
    clean = re.sub(r"\s+", " ", clean)
    return (not clean) or (clean in PRONOUN_OR_GENERIC_QUERIES)


def score_filename(query: str, candidate: Path) -> int:
    """Return precision match score (0 = reject, 70..100 = valid match)."""
    if is_pronoun_or_generic(query):
        return 0
    q_tokens = normalize_tokens(query)
    q_joined = "".join(q_tokens)
    if not q_tokens or len(q_joined) < 2:
        return 0

    name_tokens = normalize_tokens(candidate.name)
    stem_tokens = normalize_tokens(candidate.stem)
    name_joined = "".join(name_tokens)
    stem_joined = "".join(stem_tokens)

    # Exact full filename (including extension) or exact stem match
    if name_joined == q_joined:
        return 100
    if stem_joined == q_joined:
        return 95
    # All query tokens appear as whole filename tokens (order-independent)
    if all(tok in name_tokens for tok in q_tokens):
        return 85
    # Substring match ONLY allowed when query has >= 4 chars (blocks "it" in "digitally")
    if len(q_joined) >= 4 and (q_joined in stem_joined or q_joined in name_joined):
        return 70
    return 0


def default_user_dirs(home: Path | None = None) -> list[Path]:
    h = home or Path.home()
    candidates = [
        h / "Desktop",
        h / "OneDrive" / "Desktop",
        h / "Downloads",
        h / "Documents",
        h / "OneDrive" / "Documents",
        h / "Music",
        h / "Videos",
        h / "Pictures",
    ]
    out: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        try:
            if p.is_dir():
                key = str(p.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    out.append(p)
        except OSError:
            continue
    return out


def _search_everything_cli(query: str, *, limit: int = 20) -> list[Path]:
    """Query Voidtools Everything CLI (``es.exe``) if installed on PATH."""
    es_bin = shutil.which("es.exe") or shutil.which("es")
    if not es_bin:
        return []
    try:
        proc = subprocess.run(
            [es_bin, "-n", str(limit), query],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode != 0:
            return []
        hits: list[Path] = []
        for line in proc.stdout.splitlines():
            p = Path(line.strip())
            if p.is_file():
                hits.append(p)
        return hits
    except Exception:  # noqa: BLE001
        return []


def search_best_files(
    query: str,
    *,
    preferred_dirs: Iterable[Path] = (),
    include_home_scan: bool = True,
    home: Path | None = None,
    max_depth: int = 5,
    max_scanned: int = 40_000,
    timeout_seconds: float = 3.0,
) -> tuple[FileMatch | None, list[FileMatch]]:
    """Return ``(best_match_or_none, tied_top_matches)`` for ``query``.

    Strictly refuses pronoun/generic queries to prevent opening wrong files.
    """
    if is_pronoun_or_generic(query):
        return None, []

    pref_list = [Path(d) for d in preferred_dirs if d is not None]
    pref_keys = {str(p.resolve()).lower() for p in pref_list if p.exists()}
    first_pref_key = (
        str(pref_list[0].resolve()).lower()
        if (pref_list and pref_list[0].exists())
        else ""
    )

    matches_by_key: dict[str, FileMatch] = {}

    def _record(path: Path, base_score: int, source: str) -> None:
        if base_score <= 0:
            return
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        key = str(resolved).lower()
        parent_key = str(resolved.parent).lower()
        if first_pref_key and parent_key == first_pref_key:
            bonus = 8
        elif parent_key in pref_keys:
            bonus = 3
        else:
            bonus = 0
        fm = FileMatch(path=resolved, score=base_score + bonus, source=source)
        prev = matches_by_key.get(key)
        if prev is None or fm.score > prev.score:
            matches_by_key[key] = fm

    # 1. Fast check in preferred_dirs (remembered folder -> common user roots)
    for folder in pref_list:
        if not folder.is_dir():
            continue
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if entry.name.startswith((".", "~", "$")):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    p = Path(entry.path)
                    sc = score_filename(query, p)
                    if sc > 0:
                        _record(p, sc, "preferred")
        except OSError:
            continue

    # Short-circuit if we already got an exact / full-token hit in preferred dirs!
    if matches_by_key and max(m.score for m in matches_by_key.values()) >= 85:
        return _finalize_matches(matches_by_key)

    # 2. Optional Tier 1 whole-system Everything MFT lookup (<10 ms when installed)
    for p in _search_everything_cli(query, limit=25):
        _record(p, score_filename(query, p), "everything")
    if matches_by_key and max(m.score for m in matches_by_key.values()) >= 85:
        return _finalize_matches(matches_by_key)

    # 3. Pruned os.scandir across home directory (finds files inside subfolders).
    if include_home_scan:
        root = home or Path.home()
        base_depth = len(root.parts)
        deadline = time.monotonic() + timeout_seconds
        stack: list[str] = [str(root)]
        scanned = 0
        while stack and scanned < max_scanned and time.monotonic() <= deadline:
            cur = stack.pop()
            depth = len(Path(cur).parts) - base_depth
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        scanned += 1
                        if scanned > max_scanned:
                            break
                        name = entry.name
                        if name.startswith((".", "~", "$")):
                            continue
                        low = name.lower()
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if depth < max_depth and low not in _SKIP_DIRS:
                                    stack.append(entry.path)
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        p = Path(entry.path)
                        sc = score_filename(query, p)
                        if sc > 0:
                            _record(p, sc, "home_scan")
            except OSError:
                continue

    return _finalize_matches(matches_by_key)


def _finalize_matches(
    matches_by_key: dict[str, FileMatch],
) -> tuple[FileMatch | None, list[FileMatch]]:
    if not matches_by_key:
        return None, []
    ranked = sorted(
        matches_by_key.values(),
        key=lambda m: (m.score, -len(str(m.path))),
        reverse=True,
    )
    top_score = ranked[0].score
    tied = [m for m in ranked if m.score == top_score]
    return ranked[0], tied


def search_entries_scandir(
    target_dir: Path,
    *,
    query: str = "",
    extension: str | None = None,
    recursive: bool = False,
    max_depth: int = 5,
    max_scanned: int = 40_000,
    max_results: int = 50,
    timeout_seconds: float = 4.0,
) -> list[dict[str, str]]:
    """Fast pruned ``os.scandir`` listing/search returning ``{name, path, type}`` dicts."""
    clean_q = (query or "").strip().lower()
    ext_low = extension.lower() if extension else ""
    matches: list[dict[str, str]] = []
    deadline = time.monotonic() + timeout_seconds
    scanned = 0

    if not recursive:
        try:
            with os.scandir(target_dir) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith((".", "~", "$")):
                        continue
                    if ext_low and not name.lower().endswith(ext_low):
                        continue
                    if not clean_q or clean_q in name.lower():
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            is_dir = False
                        matches.append(
                            {
                                "name": name,
                                "path": str(Path(entry.path).resolve()),
                                "type": "folder" if is_dir else "file",
                            }
                        )
                        if len(matches) >= max_results:
                            break
        except OSError:
            pass
        return matches

    base_depth = len(target_dir.parts)
    stack: list[str] = [str(target_dir)]
    while (
        stack
        and scanned < max_scanned
        and len(matches) < max_results
        and time.monotonic() <= deadline
    ):
        cur = stack.pop()
        depth = len(Path(cur).parts) - base_depth
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    scanned += 1
                    if scanned > max_scanned:
                        break
                    name = entry.name
                    if name.startswith((".", "~", "$")):
                        continue
                    low = name.lower()
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir and depth < max_depth and low not in _SKIP_DIRS:
                        stack.append(entry.path)
                    if ext_low and not low.endswith(ext_low):
                        continue
                    if not clean_q or clean_q in low:
                        matches.append(
                            {
                                "name": name,
                                "path": str(Path(entry.path).resolve()),
                                "type": "folder" if is_dir else "file",
                            }
                        )
                        if len(matches) >= max_results:
                            break
        except OSError:
            continue
    return matches


__all__ = [
    "PRONOUN_OR_GENERIC_QUERIES",
    "FileMatch",
    "default_user_dirs",
    "is_pronoun_or_generic",
    "normalize_tokens",
    "score_filename",
    "search_best_files",
    "search_entries_scandir",
]
