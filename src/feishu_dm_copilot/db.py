from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(slots=True)
class DraftRecord:
    id: int
    chat_id: str
    peer_open_id: str
    peer_name: str
    chat_app_link: str
    source_last_msg_id: str
    source_last_msg_time: str
    source_last_msg_ts: float
    source_messages_json: str
    topic_summary: str
    urgency: str
    confidence: str
    summary: str
    draft_reply: str
    alt_reply: str
    missing_info: str
    evidence_json: str
    agy_conversation_id: str
    version: int
    status: str
    approval_chat_id: str
    approval_message_id: str
    sent_message_id: str
    sent_reply_text: str
    error_message: str
    created_at: str
    updated_at: str
    chat_type: str = "p2p"
    chat_name: str = ""
    t3_task_json: str = "{}"
    t3_status: str = ""
    t3_thread_id: str = ""
    t3_thread_link: str = ""
    t3_watch_state: str = ""
    t3_baseline_run_count: int = 0
    t3_baseline_run_id: str = ""
    t3_submitted_run_id: str = ""
    t3_submitted_at: str = ""
    t3_followup_draft_id: int = 0
    manual_reply_msg_id: str = ""
    manual_reply_text: str = ""
    manual_reply_time: str = ""
    manual_reply_is_holding: int = 0

    @property
    def source_messages(self) -> list[dict[str, Any]]:
        return json.loads(self.source_messages_json or "[]")

    @property
    def evidence(self) -> list[dict[str, Any]]:
        return json.loads(self.evidence_json or "[]")

    @property
    def t3_task(self) -> dict[str, Any]:
        try:
            obj = json.loads(self.t3_task_json or "{}")
            return obj if isinstance(obj, dict) else {}
        except json.JSONDecodeError:
            return {}


class StateDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_state (
                    chat_id TEXT PRIMARY KEY,
                    peer_open_id TEXT NOT NULL DEFAULT '',
                    peer_name TEXT NOT NULL DEFAULT '',
                    last_handled_msg_id TEXT NOT NULL DEFAULT '',
                    last_handled_msg_ts REAL NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS drafts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    peer_open_id TEXT NOT NULL,
                    peer_name TEXT NOT NULL,
                    chat_app_link TEXT NOT NULL DEFAULT '',
                    source_last_msg_id TEXT NOT NULL,
                    source_last_msg_time TEXT NOT NULL,
                    source_last_msg_ts REAL NOT NULL,
                    source_messages_json TEXT NOT NULL,
                    topic_summary TEXT NOT NULL DEFAULT '',
                    urgency TEXT NOT NULL DEFAULT 'normal',
                    confidence TEXT NOT NULL DEFAULT 'medium',
                    summary TEXT NOT NULL DEFAULT '',
                    draft_reply TEXT NOT NULL,
                    alt_reply TEXT NOT NULL DEFAULT '',
                    missing_info TEXT NOT NULL DEFAULT '',
                    evidence_json TEXT NOT NULL DEFAULT '[]',
                    agy_conversation_id TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'pending',
                    approval_chat_id TEXT NOT NULL DEFAULT '',
                    approval_message_id TEXT NOT NULL DEFAULT '',
                    sent_message_id TEXT NOT NULL DEFAULT '',
                    sent_reply_text TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    chat_type TEXT NOT NULL DEFAULT 'p2p',
                    chat_name TEXT NOT NULL DEFAULT '',
                    t3_task_json TEXT NOT NULL DEFAULT '{}',
                    t3_status TEXT NOT NULL DEFAULT '',
                    t3_thread_id TEXT NOT NULL DEFAULT '',
                    t3_thread_link TEXT NOT NULL DEFAULT '',
                    t3_watch_state TEXT NOT NULL DEFAULT '',
                    t3_baseline_run_count INTEGER NOT NULL DEFAULT 0,
                    t3_baseline_run_id TEXT NOT NULL DEFAULT '',
                    t3_submitted_run_id TEXT NOT NULL DEFAULT '',
                    t3_submitted_at TEXT NOT NULL DEFAULT '',
                    t3_followup_draft_id INTEGER NOT NULL DEFAULT 0,
                    manual_reply_msg_id TEXT NOT NULL DEFAULT '',
                    manual_reply_text TEXT NOT NULL DEFAULT '',
                    manual_reply_time TEXT NOT NULL DEFAULT '',
                    manual_reply_is_holding INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_drafts_status ON drafts(status);
                CREATE INDEX IF NOT EXISTS idx_drafts_chat_msg ON drafts(chat_id, source_last_msg_id);
                CREATE INDEX IF NOT EXISTS idx_drafts_approval_msg ON drafts(approval_message_id);

                CREATE TABLE IF NOT EXISTS processed_events (
                    event_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    draft_id INTEGER,
                    event_type TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kb_docs (
                    doc_token TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    owner_id TEXT NOT NULL DEFAULT '',
                    owner_name TEXT NOT NULL DEFAULT '',
                    entity_type TEXT NOT NULL DEFAULT 'DOC',
                    source_tag TEXT NOT NULL DEFAULT 'author',
                    updated_ts INTEGER NOT NULL DEFAULT 0,
                    updated_iso TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    content_excerpt TEXT NOT NULL DEFAULT '',
                    synced_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_kb_docs_updated ON kb_docs(updated_ts DESC);
                """
            )
            # Idempotent schema migration for existing state.db files
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(drafts)").fetchall()}
            if "chat_type" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN chat_type TEXT NOT NULL DEFAULT 'p2p'")
            if "chat_name" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN chat_name TEXT NOT NULL DEFAULT ''")
            if "t3_task_json" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_task_json TEXT NOT NULL DEFAULT '{}'")
            if "t3_status" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_status TEXT NOT NULL DEFAULT ''")
            if "t3_thread_id" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_thread_id TEXT NOT NULL DEFAULT ''")
            if "t3_thread_link" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_thread_link TEXT NOT NULL DEFAULT ''")
            if "t3_watch_state" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_watch_state TEXT NOT NULL DEFAULT ''")
            if "t3_baseline_run_count" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_baseline_run_count INTEGER NOT NULL DEFAULT 0")
            if "t3_baseline_run_id" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_baseline_run_id TEXT NOT NULL DEFAULT ''")
            if "t3_submitted_run_id" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_submitted_run_id TEXT NOT NULL DEFAULT ''")
            if "t3_submitted_at" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_submitted_at TEXT NOT NULL DEFAULT ''")
            if "t3_followup_draft_id" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN t3_followup_draft_id INTEGER NOT NULL DEFAULT 0")
            if "manual_reply_msg_id" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN manual_reply_msg_id TEXT NOT NULL DEFAULT ''")
            if "manual_reply_text" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN manual_reply_text TEXT NOT NULL DEFAULT ''")
            if "manual_reply_time" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN manual_reply_time TEXT NOT NULL DEFAULT ''")
            if "manual_reply_is_holding" not in cols:
                conn.execute("ALTER TABLE drafts ADD COLUMN manual_reply_is_holding INTEGER NOT NULL DEFAULT 0")

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def mark_event_processed(self, event_id: str) -> bool:
        """Return True if newly recorded, False if already seen."""
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO processed_events(event_id, created_at) VALUES (?, ?)",
                (event_id, _utc_now_iso()),
            )
            return cur.rowcount > 0

    def get_chat_state(self, chat_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_state WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_chat_state(
        self,
        chat_id: str,
        *,
        peer_open_id: str = "",
        peer_name: str = "",
        last_handled_msg_id: str,
        last_handled_msg_ts: float,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_state(
                    chat_id, peer_open_id, peer_name, last_handled_msg_id, last_handled_msg_ts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    peer_open_id = COALESCE(NULLIF(excluded.peer_open_id, ''), chat_state.peer_open_id),
                    peer_name = COALESCE(NULLIF(excluded.peer_name, ''), chat_state.peer_name),
                    last_handled_msg_id = excluded.last_handled_msg_id,
                    last_handled_msg_ts = excluded.last_handled_msg_ts,
                    updated_at = excluded.updated_at
                """,
                (
                    chat_id,
                    peer_open_id,
                    peer_name,
                    last_handled_msg_id,
                    last_handled_msg_ts,
                    _utc_now_iso(),
                ),
            )

    def has_draft_for_message(self, chat_id: str, source_last_msg_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM drafts WHERE chat_id = ? AND source_last_msg_id = ? LIMIT 1",
                (chat_id, source_last_msg_id),
            ).fetchone()
            return row is not None

    def get_copilot_sent_message_ids(self, chat_id: str, limit: int = 50) -> set[str]:
        """Return Feishu message_ids sent by copilot itself in this chat."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT sent_message_id FROM drafts "
                "WHERE chat_id = ? AND sent_message_id != '' AND sent_message_id NOT LIKE 'reaction:%' "
                "ORDER BY id DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        return {str(r["sent_message_id"]).strip() for r in rows if str(r["sent_message_id"] or "").strip()}

    def supersede_pending_drafts_for_chat(self, chat_id: str) -> list[int]:
        now = _utc_now_iso()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM drafts WHERE chat_id = ? AND status = 'pending'",
                (chat_id,),
            ).fetchall()
            ids = [int(r["id"]) for r in rows]
            if ids:
                conn.execute(
                    "UPDATE drafts SET status = 'superseded', updated_at = ? "
                    "WHERE chat_id = ? AND status = 'pending'",
                    (now, chat_id),
                )
            return ids

    def create_draft(
        self,
        *,
        chat_id: str,
        peer_open_id: str,
        peer_name: str,
        chat_app_link: str,
        source_last_msg_id: str,
        source_last_msg_time: str,
        source_last_msg_ts: float,
        source_messages: list[dict[str, Any]],
        topic_summary: str,
        urgency: str,
        confidence: str,
        summary: str,
        draft_reply: str,
        alt_reply: str = "",
        missing_info: str = "",
        evidence: list[dict[str, Any]] | None = None,
        agy_conversation_id: str = "",
        chat_type: str = "p2p",
        chat_name: str = "",
        t3_task: dict[str, Any] | None = None,
        manual_reply_msg_id: str = "",
        manual_reply_text: str = "",
        manual_reply_time: str = "",
        manual_reply_is_holding: bool = False,
    ) -> DraftRecord:
        now = _utc_now_iso()
        t3_dict = t3_task if isinstance(t3_task, dict) else {}
        t3_status = "proposed" if t3_dict.get("should_submit") else ""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO drafts(
                    chat_id, peer_open_id, peer_name, chat_app_link,
                    source_last_msg_id, source_last_msg_time, source_last_msg_ts,
                    source_messages_json, topic_summary, urgency, confidence,
                    summary, draft_reply, alt_reply, missing_info, evidence_json,
                    agy_conversation_id, version, status, created_at, updated_at,
                    chat_type, chat_name, t3_task_json, t3_status,
                    manual_reply_msg_id, manual_reply_text, manual_reply_time, manual_reply_is_holding
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    peer_open_id,
                    peer_name,
                    chat_app_link,
                    source_last_msg_id,
                    source_last_msg_time,
                    source_last_msg_ts,
                    json.dumps(source_messages, ensure_ascii=False),
                    topic_summary,
                    urgency,
                    confidence,
                    summary,
                    draft_reply,
                    alt_reply,
                    missing_info,
                    json.dumps(evidence or [], ensure_ascii=False),
                    agy_conversation_id,
                    now,
                    now,
                    chat_type,
                    chat_name,
                    json.dumps(t3_dict, ensure_ascii=False),
                    t3_status,
                    manual_reply_msg_id,
                    manual_reply_text,
                    manual_reply_time,
                    1 if manual_reply_is_holding else 0,
                ),
            )
            draft_id = int(cur.lastrowid)
        self.log_audit(
            draft_id,
            "draft_created",
            f"chat_type={chat_type} chat_name={chat_name} peer={peer_name} urgency={urgency} t3={t3_status}",
        )
        draft = self.get_draft(draft_id)
        assert draft is not None
        return draft

    def set_manual_reply_info(
        self,
        draft_id: int,
        *,
        msg_id: str,
        text: str,
        reply_time: str,
        is_holding: bool,
    ) -> DraftRecord | None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE drafts SET
                    manual_reply_msg_id = ?,
                    manual_reply_text = ?,
                    manual_reply_time = ?,
                    manual_reply_is_holding = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (msg_id, text[:400], reply_time, 1 if is_holding else 0, now, draft_id),
            )
        self.log_audit(
            draft_id,
            "manual_reply_annotated",
            f"msg_id={msg_id} holding={is_holding} text={text[:80]}",
        )
        return self.get_draft(draft_id)

    def _row_to_draft(self, row: sqlite3.Row | None) -> DraftRecord | None:
        if row is None:
            return None
        return DraftRecord(**dict(row))

    def get_draft(self, draft_id: int) -> DraftRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
            return self._row_to_draft(row)

    def get_draft_by_approval_message(self, approval_message_id: str) -> DraftRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM drafts WHERE approval_message_id = ? ORDER BY id DESC LIMIT 1",
                (approval_message_id,),
            ).fetchone()
            return self._row_to_draft(row)

    def list_drafts_for_chat(self, chat_id: str, limit: int = 20) -> list[DraftRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM drafts WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        return [DraftRecord(**dict(r)) for r in rows]

    def get_reusable_live_card_for_chat(
        self,
        chat_id: str,
        *,
        exclude_draft_id: int = 0,
        max_age_minutes: int = 30,
        max_intervening_cards: int = 0,
    ) -> dict[str, Any] | None:
        """Return an active Feishu card for `chat_id` suitable for in-place reuse instead of sending a new card.

        Age and intervening-card distance are measured from the card's *original* creation row
        (MIN(id) / MIN(created_at) for that `approval_message_id`) so repeated in-place reuses
        cannot stretch an old buried card forever without triggering a new Feishu notification.
        """
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, approval_chat_id, approval_message_id, status, t3_watch_state, updated_at
                FROM drafts
                WHERE chat_id = ?
                  AND id != ?
                  AND approval_message_id != ''
                  AND (
                    status = 'pending'
                    OR (status = 'sent' AND t3_watch_state IN ('watching', 'waiting_notified'))
                  )
                ORDER BY id DESC
                LIMIT 1
                """,
                (chat_id, exclude_draft_id),
            ).fetchone()
            if not row:
                return None

            msg_id = str(row["approval_message_id"] or "").strip()
            ref_id = int(row["id"])
            origin_row = conn.execute(
                """
                SELECT MIN(id) AS first_id, MIN(created_at) AS first_created_at
                FROM drafts
                WHERE approval_message_id = ?
                """,
                (msg_id,),
            ).fetchone()
            first_id = int(origin_row["first_id"]) if (origin_row and origin_row["first_id"] is not None) else ref_id
            origin_time_raw = (
                str(origin_row["first_created_at"] or "")
                if origin_row
                else str(row["updated_at"] or "")
            )
            if origin_time_raw and max_age_minutes > 0:
                try:
                    dt = datetime.fromisoformat(origin_time_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    age_min = (datetime.now(timezone.utc) - dt).total_seconds() / 60.0
                    if age_min > max_age_minutes:
                        return None
                except ValueError:
                    pass

            # Count distinct other card messages pushed AFTER this card was originally created
            other_row = conn.execute(
                """
                SELECT COUNT(DISTINCT approval_message_id) AS cnt
                FROM drafts
                WHERE id > ?
                  AND id != ?
                  AND approval_message_id != ''
                  AND approval_message_id != ?
                """,
                (first_id, exclude_draft_id, msg_id),
            ).fetchone()
            intervening = int(other_row["cnt"]) if other_row else 0
            if intervening > max_intervening_cards:
                return None

            return {
                "draft_id": ref_id,
                "approval_chat_id": str(row["approval_chat_id"] or ""),
                "approval_message_id": msg_id,
                "intervening": intervening,
            }

    def list_sessions_summary(self, limit: int = 60) -> list[dict[str, Any]]:
        """Group drafts by chat_id into a session-centric inbox summary."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM drafts ORDER BY id DESC LIMIT 400"
            ).fetchall()
        by_chat: dict[str, list[DraftRecord]] = {}
        for r in rows:
            d = DraftRecord(**dict(r))
            by_chat.setdefault(d.chat_id, []).append(d)

        sessions: list[dict[str, Any]] = []
        for chat_id, drafts in by_chat.items():
            latest = drafts[0]
            pending_draft = next((d for d in drafts if d.status == "pending"), None)
            watching_draft = next(
                (d for d in drafts if d.t3_watch_state in ("watching", "waiting_notified")),
                None,
            )
            unsubmitted_t3_draft = (
                latest
                if latest.status in ("pending", "sent", "conflict_aborted")
                and latest.t3_task.get("should_submit")
                and latest.t3_status != "submitted"
                else None
            )
            focus = pending_draft or watching_draft or unsubmitted_t3_draft or latest

            is_t3_conclusion = bool(pending_draft and pending_draft.t3_task.get("source") == "t3_conclusion")
            if is_t3_conclusion:
                badge = "t3_ready"
                priority = 0
            elif pending_draft is not None and pending_draft.manual_reply_msg_id:
                if pending_draft.manual_reply_is_holding:
                    badge = "pending_followup"
                    priority = 1
                elif watching_draft is not None:
                    badge = "t3_watching"
                    priority = 2
                elif unsubmitted_t3_draft is not None:
                    badge = "t3_pending"
                    priority = 2
                else:
                    badge = "manual_replied"
                    priority = 3
            elif pending_draft is not None:
                badge = "pending"
                priority = 1
            elif watching_draft is not None:
                badge = "t3_watching"
                priority = 2
            elif unsubmitted_t3_draft is not None:
                badge = "t3_pending"
                priority = 2
            elif latest.status == "sent" or (
                latest.status == "superseded" and "亲自回复" in (latest.error_message or "")
            ):
                badge = "sent"
                priority = 4
            else:
                badge = latest.status or "done"
                priority = 5

            t3_link = (
                (watching_draft.t3_thread_link if watching_draft else "")
                or (focus.t3_thread_link or str(focus.t3_task.get("t3_thread_link") or ""))
                or next((d.t3_thread_link for d in drafts if d.t3_thread_link), "")
            )
            sessions.append(
                {
                    "chat_id": chat_id,
                    "chat_type": latest.chat_type,
                    "chat_name": latest.chat_name,
                    "peer_name": latest.peer_name,
                    "chat_app_link": latest.chat_app_link,
                    "badge": badge,
                    "priority": priority,
                    "focus_draft_id": focus.id,
                    "latest_draft_id": latest.id,
                    "topic_summary": focus.topic_summary or latest.topic_summary,
                    "draft_reply_preview": (focus.draft_reply or "")[:120],
                    "urgency": focus.urgency,
                    "t3_watch_state": watching_draft.t3_watch_state if watching_draft else focus.t3_watch_state,
                    "t3_thread_link": t3_link,
                    "has_unsubmitted_t3": unsubmitted_t3_draft is not None,
                    "draft_count": len(drafts),
                    "source_last_msg_time": latest.source_last_msg_time,
                    "updated_at": latest.updated_at,
                }
            )

        sessions.sort(key=lambda s: (s["priority"], -(s["latest_draft_id"])))
        return sessions[:limit]

    def list_audit_logs_for_drafts(self, draft_ids: list[int], limit: int = 20) -> list[dict[str, Any]]:
        if not draft_ids:
            return []
        placeholders = ",".join("?" for _ in draft_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, draft_id, event_type, detail, created_at FROM audit_log "
                f"WHERE draft_id IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                (*draft_ids, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_drafts(self, status: str | None = None, limit: int = 50) -> list[DraftRecord]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM drafts WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM drafts ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [DraftRecord(**dict(r)) for r in rows]

    def set_approval_message(self, draft_id: int, approval_chat_id: str, approval_message_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE drafts SET approval_chat_id = ?, approval_message_id = ?, updated_at = ? WHERE id = ?",
                (approval_chat_id, approval_message_id, _utc_now_iso(), draft_id),
            )

    def update_draft_content(
        self,
        draft_id: int,
        *,
        summary: str,
        draft_reply: str,
        alt_reply: str,
        confidence: str,
        missing_info: str,
        evidence: list[dict[str, Any]],
        agy_conversation_id: str,
        t3_task: dict[str, Any] | None = None,
    ) -> DraftRecord:
        with self._connect() as conn:
            if t3_task is not None:
                t3_status = "proposed" if t3_task.get("should_submit") else ""
                conn.execute(
                    """
                    UPDATE drafts SET
                        summary = ?,
                        draft_reply = ?,
                        alt_reply = ?,
                        confidence = ?,
                        missing_info = ?,
                        evidence_json = ?,
                        agy_conversation_id = COALESCE(NULLIF(?, ''), agy_conversation_id),
                        t3_task_json = ?,
                        t3_status = CASE WHEN t3_status = 'submitted' THEN 'submitted' ELSE ? END,
                        version = version + 1,
                        status = 'pending',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        summary,
                        draft_reply,
                        alt_reply,
                        confidence,
                        missing_info,
                        json.dumps(evidence, ensure_ascii=False),
                        agy_conversation_id,
                        json.dumps(t3_task, ensure_ascii=False),
                        t3_status,
                        _utc_now_iso(),
                        draft_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE drafts SET
                        summary = ?,
                        draft_reply = ?,
                        alt_reply = ?,
                        confidence = ?,
                        missing_info = ?,
                        evidence_json = ?,
                        agy_conversation_id = COALESCE(NULLIF(?, ''), agy_conversation_id),
                        version = version + 1,
                        status = 'pending',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        summary,
                        draft_reply,
                        alt_reply,
                        confidence,
                        missing_info,
                        json.dumps(evidence, ensure_ascii=False),
                        agy_conversation_id,
                        _utc_now_iso(),
                        draft_id,
                    ),
                )
        self.log_audit(draft_id, "draft_rewritten", f"confidence={confidence}")
        draft = self.get_draft(draft_id)
        assert draft is not None
        return draft

    def mark_t3_submitted(
        self,
        draft_id: int,
        *,
        thread_id: str,
        thread_link: str,
        baseline_run_count: int = 0,
        baseline_run_id: str = "",
        submitted_run_id: str = "",
        watch: bool = True,
    ) -> None:
        now = _utc_now_iso()
        watch_state = "watching" if watch else ""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE drafts SET
                    t3_status = 'submitted',
                    t3_thread_id = ?,
                    t3_thread_link = ?,
                    t3_watch_state = ?,
                    t3_baseline_run_count = ?,
                    t3_baseline_run_id = ?,
                    t3_submitted_run_id = ?,
                    t3_submitted_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    thread_id,
                    thread_link,
                    watch_state,
                    int(baseline_run_count),
                    baseline_run_id,
                    submitted_run_id,
                    now,
                    now,
                    draft_id,
                ),
            )
        self.log_audit(
            draft_id,
            "t3_submitted",
            f"thread_id={thread_id} link={thread_link} run_id={submitted_run_id} watch={watch_state}",
        )

    def list_watched_t3_drafts(self, limit: int = 30) -> list[DraftRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM drafts
                WHERE t3_watch_state IN ('watching', 'waiting_notified')
                  AND t3_thread_id != ''
                ORDER BY id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [DraftRecord(**dict(r)) for r in rows]

    def update_t3_watch_state(
        self,
        draft_id: int,
        watch_state: str,
        *,
        followup_draft_id: int | None = None,
        detail: str = "",
    ) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            if followup_draft_id is not None:
                conn.execute(
                    """
                    UPDATE drafts SET
                        t3_watch_state = ?,
                        t3_followup_draft_id = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (watch_state, int(followup_draft_id), now, draft_id),
                )
            else:
                conn.execute(
                    "UPDATE drafts SET t3_watch_state = ?, updated_at = ? WHERE id = ?",
                    (watch_state, now, draft_id),
                )
        self.log_audit(draft_id, f"t3_watch_{watch_state}", detail)

    def mark_t3_status(self, draft_id: int, t3_status: str, detail: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE drafts SET t3_status = ?, updated_at = ? WHERE id = ?",
                (t3_status, _utc_now_iso(), draft_id),
            )
        self.log_audit(draft_id, f"t3_{t3_status}", detail)

    def coalesce_watched_t3_drafts(
        self,
        chat_id: str,
        thread_id: str,
        *,
        keep_draft_id: int,
    ) -> dict[str, Any]:
        """Merge any earlier active watches on the same (chat_id, thread_id) into `keep_draft_id`."""
        now = _utc_now_iso()
        merged_ids: list[int] = []
        earliest_run_id = ""
        interim_sent_msg_id = ""
        interim_reply_text = ""

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, status, sent_message_id, sent_reply_text, t3_submitted_run_id, t3_task_json
                FROM drafts
                WHERE chat_id = ?
                  AND t3_thread_id = ?
                  AND id != ?
                  AND t3_watch_state IN ('watching', 'waiting_notified')
                ORDER BY id ASC
                """,
                (chat_id, thread_id, keep_draft_id),
            ).fetchall()

            for r in rows:
                did = int(r["id"])
                merged_ids.append(did)
                try:
                    task = json.loads(r["t3_task_json"] or "{}")
                except json.JSONDecodeError:
                    task = {}
                if not earliest_run_id:
                    earliest_run_id = str(task.get("first_submitted_run_id") or r["t3_submitted_run_id"] or "").strip()
                if r["status"] == "sent":
                    if r["sent_message_id"]:
                        interim_sent_msg_id = str(r["sent_message_id"])
                    if r["sent_reply_text"]:
                        interim_reply_text = str(r["sent_reply_text"])
                elif not interim_reply_text and task.get("interim_reply_text"):
                    interim_reply_text = str(task.get("interim_reply_text") or "")
                    interim_sent_msg_id = str(task.get("interim_sent_msg_id") or interim_sent_msg_id)

            if merged_ids:
                placeholders = ",".join("?" for _ in merged_ids)
                conn.execute(
                    f"""
                    UPDATE drafts SET
                        t3_watch_state = 'merged',
                        t3_followup_draft_id = ?,
                        updated_at = ?
                    WHERE id IN ({placeholders})
                    """,
                    (keep_draft_id, now, *merged_ids),
                )

        for did in merged_ids:
            self.log_audit(did, "t3_watch_merged", f"merged_into_draft=#{keep_draft_id} thread={thread_id}")

        return {
            "merged_ids": merged_ids,
            "earliest_run_id": earliest_run_id,
            "interim_sent_msg_id": interim_sent_msg_id,
            "interim_reply_text": interim_reply_text,
        }

    def merge_t3_task_meta(self, draft_id: int, extra_meta: dict[str, Any]) -> None:
        with self._connect() as conn:
            row = conn.execute("SELECT t3_task_json FROM drafts WHERE id = ?", (draft_id,)).fetchone()
            if not row:
                return
            try:
                data = json.loads(row["t3_task_json"] or "{}")
                if not isinstance(data, dict):
                    data = {}
            except json.JSONDecodeError:
                data = {}
            data.update({k: v for k, v in extra_meta.items() if v is not None and v != ""})
            conn.execute(
                "UPDATE drafts SET t3_task_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(data, ensure_ascii=False), _utc_now_iso(), draft_id),
            )

    def has_active_watch_for_thread(self, chat_id: str, thread_id: str, *, exclude_draft_id: int = 0) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM drafts
                WHERE chat_id = ?
                  AND t3_thread_id = ?
                  AND id != ?
                  AND t3_watch_state IN ('watching', 'waiting_notified')
                LIMIT 1
                """,
                (chat_id, thread_id, exclude_draft_id),
            ).fetchone()
            return row is not None

    def list_recent_t3_threads_for_chat(self, chat_id: str, limit: int = 5) -> list[dict[str, Any]]:
        """Return T3 threads previously submitted from this same Feishu chat (newest first)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, t3_thread_id, t3_thread_link, t3_task_json, topic_summary,
                       source_last_msg_time, t3_watch_state, updated_at
                FROM drafts
                WHERE chat_id = ? AND t3_status = 'submitted' AND t3_thread_id != ''
                ORDER BY id DESC
                LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        for r in rows:
            tid = str(r["t3_thread_id"])
            if tid in seen:
                continue
            seen.add(tid)
            try:
                task = json.loads(r["t3_task_json"] or "{}")
            except json.JSONDecodeError:
                task = {}
            watch_state = str(r["t3_watch_state"] or "")
            is_watching = watch_state in {"watching", "waiting_notified"}
            results.append(
                {
                    "thread_id": tid,
                    "title": str(task.get("target_thread_title") or task.get("title") or r["topic_summary"] or ""),
                    "link": str(r["t3_thread_link"] or ""),
                    "status": "running" if is_watching else "submitted_from_same_chat",
                    "settled": False,
                    "updated_at": str(r["updated_at"] or ""),
                    "app_id": str(task.get("app_id") or ""),
                    "app_name": str(task.get("app_name") or ""),
                    "t3_project": str(task.get("t3_project") or ""),
                    "same_chat": True,
                    "is_watching": is_watching,
                    "last_draft_id": int(r["id"]),
                    "last_source_msg_time": str(r["source_last_msg_time"] or ""),
                    "last_submitted_prompt": str(task.get("prompt") or "").strip()[:260],
                }
            )
        return results

    def mark_draft_sent(self, draft_id: int, *, sent_message_id: str, sent_reply_text: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE drafts SET
                    status = 'sent',
                    sent_message_id = ?,
                    sent_reply_text = ?,
                    error_message = '',
                    updated_at = ?
                WHERE id = ?
                """,
                (sent_message_id, sent_reply_text, _utc_now_iso(), draft_id),
            )
        self.log_audit(draft_id, "draft_sent", f"sent_message_id={sent_message_id}")

    def mark_draft_status(self, draft_id: int, status: str, error_message: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE drafts SET status = ?, error_message = ?, updated_at = ? WHERE id = ?",
                (status, error_message, _utc_now_iso(), draft_id),
            )
        self.log_audit(draft_id, f"status_{status}", error_message)

    def log_audit(self, draft_id: int | None, event_type: str, detail: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_log(draft_id, event_type, detail, created_at) VALUES (?, ?, ?, ?)",
                (draft_id, event_type, detail, _utc_now_iso()),
            )

    def list_recent_audit_logs(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, draft_id, event_type, detail, created_at FROM audit_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_kb_doc(self, doc_token: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM kb_docs WHERE doc_token = ?", (doc_token,)).fetchone()
            return dict(row) if row else None

    def upsert_kb_doc(
        self,
        *,
        doc_token: str,
        url: str,
        title: str,
        owner_id: str = "",
        owner_name: str = "",
        entity_type: str = "DOC",
        source_tag: str = "author",
        updated_ts: int = 0,
        updated_iso: str = "",
        summary: str = "",
        content_excerpt: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kb_docs(
                    doc_token, url, title, owner_id, owner_name, entity_type,
                    source_tag, updated_ts, updated_iso, summary, content_excerpt, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_token) DO UPDATE SET
                    url = excluded.url,
                    title = excluded.title,
                    owner_id = COALESCE(NULLIF(excluded.owner_id, ''), kb_docs.owner_id),
                    owner_name = COALESCE(NULLIF(excluded.owner_name, ''), kb_docs.owner_name),
                    entity_type = excluded.entity_type,
                    source_tag = excluded.source_tag,
                    updated_ts = CASE WHEN excluded.updated_ts > 0 THEN excluded.updated_ts ELSE kb_docs.updated_ts END,
                    updated_iso = COALESCE(NULLIF(excluded.updated_iso, ''), kb_docs.updated_iso),
                    summary = COALESCE(NULLIF(excluded.summary, ''), kb_docs.summary),
                    content_excerpt = COALESCE(NULLIF(excluded.content_excerpt, ''), kb_docs.content_excerpt),
                    synced_at = excluded.synced_at
                """,
                (
                    doc_token,
                    url,
                    title,
                    owner_id,
                    owner_name,
                    entity_type,
                    source_tag,
                    int(updated_ts),
                    updated_iso,
                    summary,
                    content_excerpt,
                    _utc_now_iso(),
                ),
            )

    def list_kb_docs(self, limit: int = 1000) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM kb_docs ORDER BY updated_ts DESC, doc_token ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_kb_docs(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM kb_docs").fetchone()
            return int(row["cnt"]) if row else 0
