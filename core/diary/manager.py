"""SQLite diary, local-day reports and sleep backups."""

import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from tempfile import NamedTemporaryFile
from threading import Lock
from uuid import uuid4

from config import project_path, settings
from core.context import buffer
from core.local_time import local_zone

DIARY_TABLE = "diary_entries"
DIARY_CATEGORY_LABELS = {
    "day_entries": "Day Events",
    "reflection_entries": "Thoughts and Feelings",
}
DIARY_CATEGORIES = tuple(DIARY_CATEGORY_LABELS)
MAX_ENTRY_LENGTH = 1200
DAILY_REPORTS_DIR = project_path(settings.DAILY_REPORTS)
REPORT_DATE_FORMAT = "%d.%m.%Y"
_ENTRY_HEADING = re.compile(r"^## (?:Entry|Запись) #\d+\b", re.MULTILINE)
_INIT_LOCK = Lock()


def normalize_category(category) -> str:
    """Use the day category for unrecognized tool input."""
    return category if category in DIARY_CATEGORIES else "day_entries"


def today_report_date() -> str:
    """Return today's local date in the report filename format."""
    return buffer.now_local().strftime(REPORT_DATE_FORMAT)


def parse_report_date(value: str) -> date:
    """Parse a canonical report date."""
    day = datetime.strptime(value, REPORT_DATE_FORMAT).date()
    if day.strftime(REPORT_DATE_FORMAT) != value:
        raise ValueError("Invalid daily report date")
    return day


def daily_report_path(date_str: str) -> str:
    """Resolve the file for a validated local date."""
    parse_report_date(date_str)
    return os.path.join(DAILY_REPORTS_DIR, f"{date_str}.md")


def count_report_entries(markdown: str) -> int:
    """Count entry headings in current and legacy daily reports."""
    return len(_ENTRY_HEADING.findall(markdown))


def _utc_day_bounds(day: date) -> tuple[str, str]:
    zone = local_zone()
    return tuple(
        datetime.combine(boundary, time.min, tzinfo=zone)
        .astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        for boundary in (day, day + timedelta(days=1))
    )


def _entry_day(entry: dict) -> date:
    local = buffer.format_created_at_local(entry["created_at"])
    return date.fromisoformat(local[:10])


def init_diary() -> None:
    """Initialize the diary at startup, once per context database in this process."""
    with _INIT_LOCK:
        _init_diary(os.path.abspath(buffer.CONTEXT_DB_PATH))


@lru_cache(maxsize=1)
def _init_diary(db_path: str) -> None:
    with closing(buffer._get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {DIARY_TABLE} (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_number INTEGER NOT NULL,
                content_md TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'day_entries',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                archived INTEGER NOT NULL DEFAULT 0,
                review_pending INTEGER NOT NULL DEFAULT 1,
                merged_into INTEGER
            )
        """)
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({DIARY_TABLE})")}
        if "category" not in columns:
            conn.execute(f"ALTER TABLE {DIARY_TABLE} ADD COLUMN category TEXT NOT NULL DEFAULT 'day_entries'")
        if "updated_at" not in columns:
            conn.execute(f"ALTER TABLE {DIARY_TABLE} ADD COLUMN updated_at TEXT")
            conn.execute(f"UPDATE {DIARY_TABLE} SET updated_at=created_at")
        if "archived" not in columns:
            conn.execute(f"ALTER TABLE {DIARY_TABLE} ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        if "review_pending" not in columns:
            conn.execute(f"ALTER TABLE {DIARY_TABLE} ADD COLUMN review_pending INTEGER NOT NULL DEFAULT 1")
        if "recorded_local_at" not in columns:
            conn.execute(f"ALTER TABLE {DIARY_TABLE} ADD COLUMN recorded_local_at TEXT")
        if "original_sources" not in columns:
            # NULL means a legacy note with unknown Telegram provenance.
            conn.execute(f"ALTER TABLE {DIARY_TABLE} ADD COLUMN original_sources TEXT")
        if "merged_into" not in columns:
            conn.execute(f"ALTER TABLE {DIARY_TABLE} ADD COLUMN merged_into INTEGER")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS diary_reorganization_history (
                id INTEGER PRIMARY KEY,
                entry_id INTEGER NOT NULL,
                source_ids TEXT NOT NULL,
                category TEXT NOT NULL,
                content_md TEXT NOT NULL,
                updated_at TEXT,
                saved_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS diary_reorganization_exports (local_day TEXT PRIMARY KEY)
        """)
        conn.execute(f"CREATE INDEX IF NOT EXISTS diary_by_date ON {DIARY_TABLE} (created_at)")
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS diary_pending_by_date ON {DIARY_TABLE} (created_at, id) "
            "WHERE archived=0 AND merged_into IS NULL AND review_pending=1"
        )


def _connect():
    init_diary()
    return buffer._get_conn()


def _entries(conn, category=None, local_day=None, include_archived=False) -> list[dict]:
    conditions = ["merged_into IS NULL"]
    if not include_archived:
        conditions.append("archived=0")
    args = []
    if category is not None:
        conditions.append("category=?")
        args.append(normalize_category(category))
    if local_day is not None:
        conditions.append("created_at >= ? AND created_at < ?")
        args.extend(_utc_day_bounds(local_day))
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    rows = conn.execute(
        f"SELECT id, entry_number, content_md, category, created_at, updated_at, original_sources, recorded_local_at "
        f"FROM {DIARY_TABLE}{where} ORDER BY created_at, id", args
    )
    return [dict(row) for row in rows]


def get_all_diary_entries(category: str = None, local_day: date = None) -> list[dict]:
    """Read active entries oldest first, optionally filtered by local day."""
    with closing(_connect()) as conn:
        return _entries(conn, category, local_day)


def _current_original_sources(*, require_trace=False) -> str | None:
    """Trusted trace of private originals actually included in this turn.

    A tool without an installed trace is ungrounded. Standalone trusted diary
    writers can record their own note without a Telegram origin.
    """
    from core.memory import source_trace
    trace = source_trace.active.get()
    if trace is None and require_trace:
        return None
    return json.dumps(dict(trace or {}), ensure_ascii=False, sort_keys=True)

def _merged_original_sources(*sources) -> str | None:
    if any(value is None for value in sources):
        # Do not silently promote a legacy/untraceable note after merging or editing.
        return None
    traces = {}
    for value in sources:
        decoded = json.loads(value)
        for cid, source in decoded.items():
            previous = traces.get(cid)
            if previous is not None and previous != source:
                # The text may depend on two different revisions of an original.
                return None
            traces[cid] = source
    return json.dumps(traces, ensure_ascii=False, sort_keys=True)


def valid_original_sources(row, conn=None, *, include_legacy=False, remember=False):
    """Check inherited original revisions; never expose stale derived notes to a model."""
    raw = row.get("original_sources")
    if raw is None:
        return include_legacy
    try:
        sources = json.loads(raw)
        if not isinstance(sources, dict):
            return False
        if not sources:
            return True
        from core import db
        from core.memory.originals import source_revision
        from core.memory import source_trace
        def validate(c):
            return all(source_revision(c, chat, cid) == revision
                       for cid, (chat, revision) in sources.items())
        if conn is None:
            with closing(db.get_conn()) as c:
                valid = validate(c)
        else:
            valid = validate(conn)
        if valid and remember:
            source_trace.remember((cid, chat, revision) for cid, (chat, revision) in sources.items())
        return valid
    except (ValueError, TypeError, sqlite3.Error):
        return False


def iter_memory_diary_sources(*, conn=None, remember=False, query=None, ids=None, accept=None):
    """Stream eligible originals from SQLite; only score/filter locally.

    The caller can stop at its bounded batch. Exact ID reads are used for
    second checks so an edited diary row cannot be returned via a stale card.
    """
    with closing(_connect()) as context:
        select = (f"SELECT id,entry_number,content_md,category,created_at,updated_at,"
                  f"original_sources,recorded_local_at FROM {DIARY_TABLE}")
        conditions = ["merged_into IS NULL", "original_sources IS NOT NULL"]
        args = []
        order = "created_at,id"
        if ids is not None:
            conditions.append("id IN (SELECT value FROM json_each(?))")
            args.append(json.dumps([int(i) for i in ids]))
        if query is not None:
            from core.memory.eternal import relevance
            context.create_function("diary_relevance", 2, relevance, deterministic=True)
            score = "diary_relevance(?,content_md||' '||coalesce(recorded_local_at,created_at))"
            conditions.append(score+">0")
            args.append(query)
            order = score+" DESC,created_at DESC,id DESC"
            args.append(query)
        cursor = context.execute(select+" WHERE "+" AND ".join(conditions)+" ORDER BY "+order,args)
        for raw in cursor:
            row = dict(raw)
            if ((accept is None or accept(row)) and
                    valid_original_sources(row, conn, remember=remember)):
                yield row


def get_memory_diary_sources(*, conn=None, remember=False, ids=None) -> list[dict]:
    return list(iter_memory_diary_sources(conn=conn, remember=remember, ids=ids))


def _atomic_write(filepath: str, markdown: str) -> None:
    directory = os.path.dirname(filepath)
    os.makedirs(directory, exist_ok=True)
    file = NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False)
    try:
        with file:
            file.write(markdown)
            file.flush()
            os.fsync(file.fileno())
        os.replace(file.name, filepath)
    finally:
        if os.path.exists(file.name):
            os.unlink(file.name)


def _sync_to_daily_file(day: date) -> bool:
    date_str = day.strftime(REPORT_DATE_FORMAT)
    try:
        # Serialize the snapshot and atomic replacement with other diary writes.
        with closing(_connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            entries = _entries(conn, local_day=day, include_archived=True)
            lines = [f"# Personal Diary — {date_str}", ""]
            for entry in entries:
                created = buffer.format_created_at_local(entry["created_at"])[:16]
                lines.extend([
                    f"## Entry #{entry['entry_number']} — {entry['category']} — {created} (ID: {entry['id']})",
                    "", entry["content_md"], "", "---", "",
                ])
            _atomic_write(daily_report_path(date_str), "\n".join(lines))
            conn.execute("DELETE FROM diary_reorganization_exports WHERE local_day=?", (day.isoformat(),))
        return True
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"[Diary] Failed to sync daily file: {type(exc).__name__}")
        return False


def validate_entry_text(text: str) -> str | None:
    """Return a tool-friendly validation error for an invalid entry."""
    if not text.strip():
        return "Missing diary entry text (param 'entry')."
    if len(text) > MAX_ENTRY_LENGTH:
        return f"Diary entries may contain up to {MAX_ENTRY_LENGTH} characters."
    return None


def _result(entry, status: str, **details) -> dict:
    return {"status": status, "entry_id": entry["id"], "entry_number": entry["entry_number"],
            "category": entry["category"], **details}


def _duplicate(conn, text: str, day: date, exclude_id: int | None = None):
    bounds = _utc_day_bounds(day)
    duplicate = conn.execute(
        f"SELECT id, entry_number, category, created_at FROM {DIARY_TABLE} "
        "WHERE TRIM(content_md, ' ' || CHAR(9, 10, 13)) = ? AND id IS NOT ? "
        "AND (? IS NULL OR merged_into IS NULL) "
        "AND ((archived=0 AND merged_into IS NULL) OR (created_at >= ? AND created_at < ?)) "
        "ORDER BY merged_into IS NOT NULL, archived, id LIMIT 1",
        (text, exclude_id, exclude_id, *bounds),
    ).fetchone()
    if duplicate is not None or exclude_id is not None:
        return duplicate
    return conn.execute(
        f"SELECT e.id, e.entry_number, h.category, e.created_at FROM diary_reorganization_history h "
        f"JOIN {DIARY_TABLE} e ON e.id=h.entry_id "
        "WHERE TRIM(h.content_md, ' ' || CHAR(9, 10, 13)) = ? "
        "AND ((e.archived=0 AND e.merged_into IS NULL) OR (e.created_at >= ? AND e.created_at < ?)) "
        "ORDER BY e.archived, e.id LIMIT 1",
        (text, *bounds),
    ).fetchone()


def _duplicate_result(entry) -> dict:
    return _result(entry, "duplicate", message=f"Текст уже сохранён в дневнике (ID {entry['id']}).")


def add_diary_entry(content_md: str, category: str = "day_entries", *, require_trace=False) -> dict:
    """Save a new diary entry after local validation and exact deduplication."""
    category = normalize_category(category)
    text = content_md.strip()
    if error := validate_entry_text(text):
        return {"status": "error", "error": error}

    with closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        now = buffer.now_local()
        day = now.date()
        duplicate = _duplicate(conn, text, day)
        if duplicate is not None:
            result = _duplicate_result(duplicate)
            day = _entry_day(duplicate)
        else:
            number = conn.execute(
                f"SELECT COALESCE(MAX(entry_number), 0) + 1 FROM {DIARY_TABLE}"
            ).fetchone()[0]
            utc = now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            cur = conn.execute(
                f"INSERT INTO {DIARY_TABLE} (entry_number, content_md, category, created_at, updated_at, original_sources, recorded_local_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", (number, text, category, utc, utc,
                _current_original_sources(require_trace=require_trace),now.isoformat())
            )
            result = _result({"id": cur.lastrowid, "entry_number": number, "category": category}, "written")

    return {**result, "daily_file_synced": _sync_to_daily_file(day)}


def update_diary_entry(entry_id: int, content_md: str, category: str | None = None, *, require_trace=False) -> dict:
    """Replace an active entry and regenerate the report for its original day."""
    text = content_md.strip()
    if error := validate_entry_text(text):
        return {"status": "error", "error": error}

    with closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        entry = conn.execute(
            f"SELECT * FROM {DIARY_TABLE} WHERE id=? AND archived=0 AND merged_into IS NULL", (entry_id,)
        ).fetchone()
        if entry is None:
            return {"status": "not_found", "entry_id": entry_id, "error": f"Diary entry ID {entry_id} not found."}
        day = _entry_day(entry)
        target_category = entry["category"] if category is None else normalize_category(category)
        if text == entry["content_md"] and target_category == entry["category"]:
            result = _result(entry, "unchanged", message="Текст записи уже сохранён.")
        else:
            # Reusing an older version of this entry is a valid explicit edit.
            duplicate = _duplicate(conn, text, day, exclude_id=entry_id)
            if duplicate is not None:
                return _duplicate_result(duplicate)
            conn.execute(
                f"UPDATE {DIARY_TABLE} SET content_md=?, category=?, updated_at=datetime('now'), review_pending=1, original_sources=? "
                "WHERE id=?", (text, target_category, _merged_original_sources(entry["original_sources"],
                _current_original_sources(require_trace=require_trace)), entry_id),
            )
            result = _result(entry, "updated", category=target_category)

    return {**result, "daily_file_synced": _sync_to_daily_file(day)}


def get_diary_reorganization_batch() -> list[dict]:
    """Take pending entries and recent reviewed context from one day and category."""
    with closing(_connect()) as conn:
        conn.execute("BEGIN")
        rows = [dict(row) for row in conn.execute(
            f"SELECT id, category, content_md, created_at, updated_at, review_pending, original_sources, recorded_local_at "
            f"FROM {DIARY_TABLE} WHERE archived=0 AND merged_into IS NULL ORDER BY created_at,id")]
        valid = [row for row in rows if valid_original_sources(row)]
        first = next((row for row in valid if row["review_pending"]), None)
        if first is None:
            return []
        day = _entry_day(first)
        eligible = [row for row in valid if row["category"] == first["category"] and _entry_day(row) == day]
        pending = [row for row in eligible if row["review_pending"]][:16]
        reviewed = [row for row in reversed(eligible) if not row["review_pending"]][:8]
        return pending + reviewed


def apply_diary_reorganization(batch: list[dict], merges: list[tuple[list[int], str]]) -> bool:
    """Apply a validated merge plan only if the supplied active rows still match."""
    entries = {row["id"]: row for row in batch}
    with closing(_connect()) as conn, conn:
        # The caller holds the sleep-state write lock during this commit.
        conn.execute("PRAGMA busy_timeout=250")
        conn.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in entries)
        rows = conn.execute(
            f"SELECT id, category, content_md, created_at, updated_at, review_pending, original_sources, recorded_local_at FROM {DIARY_TABLE} "
            f"WHERE archived=0 AND merged_into IS NULL AND id IN ({placeholders})",
            tuple(entries),
        )
        if ({row["id"]: dict(row) for row in rows} != entries or
                not all(valid_original_sources(row) for row in entries.values())):
            return False

        for ids, text in merges:
            target_id = min(ids)
            target = entries[target_id]
            sources = sorted(source_id for source_id in ids if source_id != target_id)
            conn.execute(
                "INSERT INTO diary_reorganization_history (entry_id, source_ids, category, content_md, updated_at) "
                "VALUES (:id, :source_ids, :category, :content_md, :updated_at)",
                {**target, "source_ids": json.dumps(sources)},
            )
            merged_sources = _merged_original_sources(*(entries[i]["original_sources"] for i in ids))
            conn.execute(
                f"UPDATE {DIARY_TABLE} SET content_md=?, updated_at=datetime('now'), original_sources=? WHERE id=?",
                (text, merged_sources, target_id),
            )
            conn.executemany(
                f"UPDATE {DIARY_TABLE} SET merged_into=?, review_pending=0 WHERE id=?",
                ((target_id, source_id) for source_id in sources),
            )

        conn.execute(
            f"UPDATE {DIARY_TABLE} SET review_pending=0 WHERE id IN ({placeholders})", tuple(entries),
        )
        if merges:
            conn.execute(
                "INSERT OR IGNORE INTO diary_reorganization_exports (local_day) VALUES (?)",
                (_entry_day(batch[0]).isoformat(),),
            )
    return True


def sync_reorganized_diary_reports() -> None:
    """Retry reports queued transactionally by diary merges."""
    with closing(_connect()) as conn:
        days = conn.execute("SELECT local_day FROM diary_reorganization_exports ORDER BY local_day").fetchall()
    for row in days:
        _sync_to_daily_file(date.fromisoformat(row["local_day"]))


def _diary_markdown(entries: list[dict]) -> str:
    if not entries:
        return ""
    lines = ["# Diary", ""]
    for entry in entries:
        lines.extend([
            f"[{entry['entry_number']:03d}] ({entry['category']}, ID: {entry['id']})",
            entry["content_md"], "",
        ])
    return "\n".join(lines)


def get_diary_markdown() -> str:
    """Render all active entries for sleep analysis."""
    return get_diary_entries_markdown()


def get_diary_entries_markdown(category: str = None) -> str:
    """Render active entries with IDs, optionally filtered by category."""
    return _diary_markdown(get_all_diary_entries(category))


def get_diary_entry_count() -> int:
    """Count active entries awaiting sleep analysis."""
    with closing(_connect()) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {DIARY_TABLE} WHERE archived=0 AND merged_into IS NULL").fetchone()[0]


def snapshot_diary_entries() -> list[dict]:
    """Capture active rows for the sleep transaction's undo record."""
    return get_all_diary_entries()


def restore_diary_entries(rows: list[dict]) -> int:
    """Restore archived or legacy deleted rows without overwriting active rows."""
    if not rows:
        return 0
    with closing(_connect()) as conn, conn:
        cur = conn.executemany(
            f"INSERT INTO {DIARY_TABLE} (id, entry_number, content_md, category, created_at, updated_at, original_sources, recorded_local_at) "
            "VALUES (:id, :entry_number, :content_md, :category, :created_at, :updated_at, :original_sources, :recorded_local_at) "
            "ON CONFLICT(id) DO UPDATE SET archived=0 WHERE archived=1",
            (
                {
                    **row,
                    "content_md": row.get("content_md") or "",
                    "category": row.get("category") or "day_entries",
                    "created_at": row.get("created_at"),
                    "updated_at": row.get("updated_at"),
                    "original_sources": row.get("original_sources"),
                    "recorded_local_at": row.get("recorded_local_at"),
                }
                for row in rows
            ),
        )
        return cur.rowcount


def save_diary_to_logs(entries: list[dict] | None = None) -> bool:
    """Write a separate backup of the supplied or current active entries."""
    if entries is None:
        entries = get_all_diary_entries()
    markdown = _diary_markdown(entries)
    if not markdown:
        return True

    filename = f"diary_{buffer.now_local():%Y%m%d}_{uuid4().hex}.md"
    filepath = os.path.join(project_path(settings.LOG_DIR), "diary_logs", filename)
    try:
        _atomic_write(filepath, markdown)
        return True
    except OSError as exc:
        print(f"[Diary] Failed to save log: {type(exc).__name__}")
        return False


def clear_diary(expected_entries: list[dict] | None = None) -> None:
    """Back up and archive the active diary, optionally guarding a staged snapshot."""
    entries = snapshot_diary_entries() if expected_entries is None else expected_entries
    if not save_diary_to_logs(entries):
        raise OSError("Diary backup failed")

    with closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if _entries(conn) != entries:
            raise RuntimeError("Diary changed while preparing the backup")
        conn.execute(f"UPDATE {DIARY_TABLE} SET archived=1 WHERE archived=0 AND merged_into IS NULL")


def load_daily_report(date_str: str = None) -> str:
    """Read a daily report by local date."""
    try:
        with open(daily_report_path(date_str or today_report_date()), encoding="utf-8") as file:
            return file.read()
    except FileNotFoundError:
        return ""


def list_daily_reports() -> list[str]:
    """List reports by calendar date, newest first."""
    try:
        filenames = os.listdir(DAILY_REPORTS_DIR)
    except FileNotFoundError:
        return []
    dates = []
    for filename in filenames:
        if filename.endswith(".md"):
            try:
                dates.append(parse_report_date(filename[:-3]))
            except ValueError:
                continue
    return [day.strftime(REPORT_DATE_FORMAT) for day in sorted(dates, reverse=True)]


def get_today_diary_context(max_entries: int = 30) -> str:
    """Format today's active entries for the system prompt, with IDs for updates."""
    if max_entries <= 0:
        return ""
    entries = [row for row in get_all_diary_entries(local_day=buffer.now_local().date())
               if valid_original_sources(row, remember=True)][-max_entries:]
    # Chronological rows keep the latest events and reflections together under pressure.
    return "\n".join(
        f"[ID: {entry['id']}] {entry['category']} {' '.join(entry['content_md'].splitlines())}"
        for entry in entries
    )
