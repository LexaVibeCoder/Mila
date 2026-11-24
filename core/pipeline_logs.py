"""Shared retention window and chronological order of pipeline log files."""

from pathlib import Path

PIPELINE_LOG_LIMIT = 200


def pipeline_log_files(log_dir: str) -> list[tuple[int, Path]]:
    """Return (mtime_ns, path) pairs, newest first even across a clock-zone change."""
    files = []
    for path in Path(log_dir).glob("pipeline_*.json"):
        try:
            files.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            continue  # Another writer rotated this file.
    return sorted(files, reverse=True)
