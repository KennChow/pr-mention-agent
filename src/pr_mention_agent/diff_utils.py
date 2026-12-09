"""Unified diff hunk parsing and GitHub inline review comment anchoring."""

from __future__ import annotations

import re
from typing import Any

from .models import InlineFinding, PRFilePatch

HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
EMPTY_BLOB_SHA = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
LOW_VALUE_SUFFIXES = (".lock", ".svg", ".min.js", ".min.css", ".map")


def build_diff_line_map(files: list[PRFilePatch]) -> dict[str, dict[str, list[set[int]]]]:
    """Map filename -> {'RIGHT': [hunk_lines, ...], 'LEFT': [hunk_lines, ...]}."""
    mapping: dict[str, dict[str, list[set[int]]]] = {}
    for item in files:
        if not item.filename or not item.patch:
            continue
        right_hunks: list[set[int]] = []
        left_hunks: list[set[int]] = []
        old_line: int | None = None
        new_line: int | None = None
        cur_right: set[int] | None = None
        cur_left: set[int] | None = None

        for raw_line in item.patch.splitlines():
            match = HUNK_HEADER_RE.match(raw_line)
            if match:
                old_line = int(match.group(1))
                new_line = int(match.group(2))
                cur_right = set()
                cur_left = set()
                right_hunks.append(cur_right)
                left_hunks.append(cur_left)
                continue
            if old_line is None or new_line is None or cur_right is None or cur_left is None:
                continue
            if raw_line.startswith("\\"):
                continue
            if raw_line.startswith("+"):
                if new_line >= 1:
                    cur_right.add(new_line)
                new_line += 1
            elif raw_line.startswith("-"):
                if old_line >= 1:
                    cur_left.add(old_line)
                old_line += 1
            else:
                if new_line >= 1:
                    cur_right.add(new_line)
                if old_line >= 1:
                    cur_left.add(old_line)
                old_line += 1
                new_line += 1

        if right_hunks or left_hunks:
            mapping[item.filename] = {"RIGHT": right_hunks, "LEFT": left_hunks}
    return mapping


def normalize_repo_path(path: str) -> str:
    cleaned = path.strip().strip("`")
    for prefix in ("./", "a/", "b/"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
    return cleaned


def anchor_inline_finding(
    finding: InlineFinding,
    line_map: dict[str, dict[str, list[set[int]]]],
) -> dict[str, Any] | None:
    """Validate and convert an InlineFinding into a GitHub PR review comment target dict."""
    raw = finding.path.strip()
    norm = normalize_repo_path(raw)
    target_path = norm if norm in line_map else raw if raw in line_map else None
    if target_path is None:
        return None

    entry = line_map[target_path]
    end = int(finding.line)
    start = int(finding.start_line) if finding.start_line is not None else end
    if end < 1:
        return None
    if start < 1:
        start = end
    if end < start:
        start, end = end, start

    preferred_sides = ("RIGHT", "LEFT") if finding.side != "LEFT" else ("LEFT", "RIGHT")
    for side in preferred_sides:
        hunks = entry[side]
        if start < end and any(start in h and end in h for h in hunks):
            return {
                "path": target_path,
                "start_line": start,
                "start_side": side,
                "line": end,
                "side": side,
            }
        if any(end in h for h in hunks):
            return {"path": target_path, "line": end, "side": side}
        if start != end and any(start in h for h in hunks):
            return {"path": target_path, "line": start, "side": side}
    return None


def bound_file_patches(
    files: list[PRFilePatch],
    max_diff_bytes: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return bounded serializable patches and list of uncovered filenames."""
    patches: list[dict[str, Any]] = []
    uncovered: list[str] = []

    for f in files:
        patch = f.patch or ""
        added = sum(1 for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        deleted = sum(1 for ln in patch.splitlines() if ln.startswith("-") and not ln.startswith("---"))
        empty = (f.sha == EMPTY_BLOB_SHA) and (f.additions + f.deletions == 0)
        complete = bool(patch) and (added == f.additions and deleted == f.deletions)
        if not complete and not empty:
            uncovered.append(f.filename)
        item: dict[str, Any] = {
            "filename": f.filename,
            "status": f.status,
            "additions": f.additions,
            "deletions": f.deletions,
        }
        if f.previous_filename:
            item["previous_filename"] = f.previous_filename
        if patch:
            item["patch"] = patch
        patches.append(item)

    def total_bytes() -> int:
        return sum(len(item.get("patch", "").encode("utf-8")) for item in patches)

    # First drop low-value patches, then truncate largest patches if over budget.
    if total_bytes() > max_diff_bytes:
        candidates = sorted(
            [item for item in patches if item.get("patch")],
            key=lambda it: (
                not it["filename"].endswith(LOW_VALUE_SUFFIXES),
                -len(it["patch"].encode("utf-8")),
            ),
        )
        for item in candidates:
            if total_bytes() <= max_diff_bytes:
                break
            fname = item["filename"]
            if fname.endswith(LOW_VALUE_SUFFIXES):
                item.pop("patch", None)
                if fname not in uncovered:
                    uncovered.append(fname)
                continue
            excess = total_bytes() - max_diff_bytes
            raw_patch = item["patch"]
            encoded = raw_patch.encode("utf-8")
            keep_bytes = max(0, len(encoded) - excess - 64)
            if keep_bytes < 1500:
                item.pop("patch", None)
            else:
                kept = encoded[:keep_bytes].decode("utf-8", errors="ignore")
                kept = kept.rsplit("\n", 1)[0] + "\n... (truncated)"
                item["patch"] = kept
            if fname not in uncovered:
                uncovered.append(fname)

    return patches, uncovered
