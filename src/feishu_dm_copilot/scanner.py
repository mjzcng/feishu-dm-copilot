from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from pathlib import Path
import re
import threading
from typing import Any

from .agy_engine import AgyEngine, AgyEngineError
from .card_builder import build_markdown_fallback, build_pending_card
from .config import AppConfig
from .db import DraftRecord, StateDB
from .kb import TeamKnowledgeBase
from .lark_client import LarkCLIError, LarkClient, parse_lark_time
from .sender import DraftSender

logger = logging.getLogger(__name__)

ATTACHMENT_MSG_TYPES = {"image", "file", "audio", "video", "media", "post"}

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NON_TEXT_PLACEHOLDER_RE = re.compile(r"^\[(?:Image|File|Audio|Video|Media|Sticker|表情)[^\]]*\]$", re.IGNORECASE)
_COMPLETED_REPLY_RE = re.compile(
    r"(已处理|已解决|已修复|已修改|已调整|已更新|已恢复|已通过|已审批|已加上|已发|"
    r"已经.{0,8}(?:好|完|改|修|批|加|发|恢复|解决|处理)了|"
    r"搞定了|修好了|改好了|调好了|配好了|批了|通过了|加上了|发你了|恢复了|完成了|弄好了)"
)
_SUGGESTION_FALLBACK_RE = re.compile(r"(试试|试一下|试下|不行.{0,4}再|如果.{0,6}再|先重启|先刷新|先清)")
_HOLDING_REPLY_RE = re.compile(
    r"(?:"
    r"(?:我|先|一会|一会儿|待会|待会儿|稍后|晚点|回头|马上|这就|正在|在|等会|等会儿|下午|明天|回去|开完会).{0,6}"
    r"(?:看下|看一下|看看|查下|查一下|查查|排查|核实|确认|问下|问一下|找下|找一下|处理|回复|回你|跟进|搞下|弄下)"
    r"|(?:稍等|等一下|等会|等会儿|稍后|晚点|回头|待会|待会儿)(?:下|一下|哈|啊|哦|呀|吧)?$"
    r"|^(?:好的|好|收到|嗯|行|ok|OK)?[，,、。\s]*(?:看下|看一下|查下|查一下|排查下|核实下|确认下|稍等|等下|等一下|稍后处理|晚点回你|回头看|一会看|马上看|正在看|在看了|在查了)"
    r"|(?:让|找|叫|安排).{0,6}(?:看下|看一下|查下|查一下|排查|处理)"
    r")"
)


def _extract_plain_text(msg: dict[str, Any]) -> str:
    raw = str(msg.get("content") or "")
    cleaned = _HTML_TAG_RE.sub(" ", raw)
    return re.sub(r"\s+", " ", cleaned).strip()


def is_holding_reply(text: str) -> bool:
    """Return True when the user's manual reply is a brief holding/deferral message
    (e.g. '我看下', '稍后处理', '晚点回你') indicating the issue is NOT resolved yet."""
    s = re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", text or "")).strip()
    if not s or len(s) > 45:
        return False
    if _NON_TEXT_PLACEHOLDER_RE.match(s):
        return False
    if _COMPLETED_REPLY_RE.search(s):
        return False
    if _SUGGESTION_FALLBACK_RE.search(s):
        return False
    return bool(_HOLDING_REPLY_RE.search(s))


class _LiveT3ThreadCache:
    """Per-scan thread-safe lazy cache for live T3 Code threads across owned apps."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded = False
        self._threads: list[dict[str, Any]] = []

    def get(self, t3_client: Any) -> list[dict[str, Any]]:
        if t3_client is None or not hasattr(t3_client, "list_recent_threads_for_owned_apps"):
            return []
        with self._lock:
            if not self._loaded:
                try:
                    self._threads = list(
                        t3_client.list_recent_threads_for_owned_apps(
                            per_project_limit=4,
                            max_total=18,
                            max_age_days=7,
                        )
                    )
                except Exception as exc:
                    logger.warning("Failed to list recent T3 threads: %s", exc)
                    self._threads = []
                self._loaded = True
            return [dict(item) for item in self._threads]


def message_mentions_user(
    msg: dict[str, Any],
    my_open_id: str,
    *,
    include_at_all: bool = False,
) -> bool:
    """Return True if a group message explicitly @mentions the user (or @all if enabled)."""
    mentions = msg.get("mentions") or []
    for item in mentions:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "")
        if mid == my_open_id:
            return True
        if include_at_all and mid == "all":
            return True

    # Fallback for post messages where mentions array may be omitted
    content = str(msg.get("content") or "")
    if my_open_id and (f'user_id="{my_open_id}"' in content or f"id={my_open_id}" in content):
        return True
    if include_at_all and ('user_id="all"' in content or "@所有人" in content):
        return True
    return False


def user_replied_in_thread(msg: dict[str, Any], my_open_id: str) -> bool:
    for tr in msg.get("thread_replies") or []:
        if tr.get("deleted"):
            continue
        if str((tr.get("sender") or {}).get("id") or "") == my_open_id:
            return True
    return False


@dataclass(slots=True)
class ScanStats:
    candidate_chats: int = 0
    candidate_group_chats: int = 0
    skipped_replied: int = 0
    skipped_debounced: int = 0
    skipped_already_handled: int = 0
    skipped_filtered: int = 0
    skipped_no_reply_needed: int = 0
    drafts_created: int = 0
    errors: list[str] = field(default_factory=list)
    created_draft_ids: list[int] = field(default_factory=list)


class DMScanner:
    def __init__(
        self,
        config: AppConfig,
        db: StateDB,
        lark: LarkClient,
        agy: AgyEngine,
        sender: DraftSender,
        kb: TeamKnowledgeBase | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.lark = lark
        self.agy = agy
        self.sender = sender
        self.kb = kb if kb is not None else (TeamKnowledgeBase(config, db, lark) if config.knowledge_base.enabled else None)

    def _is_user_allowed(self, peer_open_id: str, peer_name: str) -> bool:
        keys = {k for k in (peer_open_id, peer_name) if k}
        deny = set(self.config.filter.deny_users)
        if keys & deny:
            return False
        allow = set(self.config.filter.allow_users)
        if allow and not (keys & allow):
            return False
        return True

    def _is_group_allowed(self, chat_id: str, chat_name: str) -> bool:
        keys = {k for k in (chat_id, chat_name) if k}
        deny = set(self.config.filter.deny_groups)
        if keys & deny:
            return False
        allow = set(self.config.filter.allow_groups)
        if allow and not (keys & allow):
            return False
        return True

    def _is_remind_only(self, peer_open_id: str, peer_name: str) -> bool:
        keys = {k for k in (peer_open_id, peer_name) if k}
        return bool(keys & set(self.config.filter.remind_only_users))

    def _has_attachment_content(self, messages: list[dict[str, Any]]) -> bool:
        for m in messages:
            if m.get("msg_type") in ATTACHMENT_MSG_TYPES:
                content = str(m.get("content") or "")
                if any(tok in content for tok in ("![Image](", "<file ", "<audio ", "<video ", "img_", "file_")):
                    return True
                if m.get("msg_type") in {"image", "file", "audio", "video", "media"}:
                    return True
        return False

    def _extract_attachment_paths(self, messages: list[dict[str, Any]], base_dir: Path) -> list[str]:
        paths: list[str] = []
        for m in messages:
            for res in m.get("resources") or []:
                local_path = res.get("local_path")
                if not local_path:
                    continue
                p = Path(local_path)
                if not p.is_absolute():
                    p = (base_dir / p).resolve()
                if p.exists():
                    paths.append(str(p))
        return paths

    def _compute_scan_start(self, now: datetime) -> datetime:
        tz = self.config.schedule.tz
        last_scan_raw = self.db.get_meta("last_scan_at")
        if last_scan_raw:
            last_dt = parse_lark_time(last_scan_raw, tz)
            if last_dt:
                return last_dt - timedelta(minutes=15)
        return now - timedelta(hours=self.config.schedule.initial_lookback_hours)

    def _discover_candidate_chats(self, now: datetime) -> dict[str, dict[str, Any]]:
        """Combine recent non-muted P2P chats and recent P2P search hits."""
        start_dt = self._compute_scan_start(now)

        chat_meta: dict[str, dict[str, Any]] = {}
        non_muted_ids: set[str] | None = None
        top_active_human_chats: list[dict[str, Any]] = []
        try:
            p2p_chats = self.lark.list_p2p_chats(
                exclude_muted=self.config.filter.exclude_muted,
                page_size=50,
            )
            non_muted_ids = set()
            for c in p2p_chats:
                cid = str(c.get("chat_id") or "")
                if not cid:
                    continue
                non_muted_ids.add(cid)
                target_id = str(c.get("p2p_target_id") or "")
                target_type = str(c.get("p2p_target_type") or "")
                meta_row = {
                    "chat_id": cid,
                    "peer_open_id": target_id,
                    "peer_name": str(c.get("name") or ""),
                    "chat_app_link": str(c.get("chat_app_link") or ""),
                }
                chat_meta[cid] = meta_row
                # Keep top 15 recently active human P2P chats to guard against Feishu search index lag / post msgs
                if (
                    len(top_active_human_chats) < 15
                    and cid != self.config.approval.approval_chat_id
                    and target_type in ("", "user")
                    and not target_id.startswith("cli_")
                ):
                    top_active_human_chats.append(meta_row)
        except LarkCLIError as exc:
            logger.warning("list_p2p_chats failed (continuing with messages-search): %s", exc)

        candidates: dict[str, dict[str, Any]] = {}
        search_msgs = self.lark.search_p2p_messages(
            start_iso=start_dt.isoformat(timespec="seconds"),
            page_limit=5,
        )
        for m in search_msgs:
            if m.get("deleted"):
                continue
            cid = str(m.get("chat_id") or "")
            if not cid or cid == self.config.approval.approval_chat_id:
                continue
            if self.config.filter.exclude_muted and non_muted_ids is not None and len(non_muted_ids) < 50:
                if cid not in non_muted_ids:
                    continue

            sender = m.get("sender") or {}
            sender_id = str(sender.get("id") or "")
            partner = m.get("chat_partner") or {}
            meta = chat_meta.get(cid, {})
            peer_open_id = str(
                meta.get("peer_open_id")
                or partner.get("open_id")
                or (sender_id if sender_id != self.config.user.open_id else "")
            )
            peer_name = str(
                meta.get("peer_name")
                or partner.get("name")
                or (sender.get("name") if sender_id != self.config.user.open_id else "")
                or peer_open_id
            )
            if cid not in candidates:
                candidates[cid] = {
                    "chat_id": cid,
                    "chat_type": "p2p",
                    "chat_name": "",
                    "peer_open_id": peer_open_id,
                    "peer_name": peer_name,
                    "chat_app_link": str(meta.get("chat_app_link") or m.get("message_app_link") or ""),
                    "from_active_fallback": False,
                }
            elif not candidates[cid]["peer_name"] and peer_name:
                candidates[cid]["peer_name"] = peer_name

        # Merge top active human P2P chats not yet returned by messages-search (e.g. post/image msgs or index lag)
        for meta_row in top_active_human_chats:
            cid = meta_row["chat_id"]
            if cid not in candidates:
                candidates[cid] = {
                    "chat_id": cid,
                    "chat_type": "p2p",
                    "chat_name": "",
                    "peer_open_id": meta_row["peer_open_id"],
                    "peer_name": meta_row["peer_name"] or meta_row["peer_open_id"],
                    "chat_app_link": meta_row["chat_app_link"],
                    "from_active_fallback": True,
                }

        return candidates

    def _discover_group_at_me_chats(self, now: datetime) -> dict[str, dict[str, Any]]:
        """Discover group chats where someone recently @mentioned the user."""
        if not self.config.filter.enable_group_at_me:
            return {}

        start_dt = self._compute_scan_start(now)
        my_open_id = self.config.user.open_id

        # Load recent groups (respecting exclude_muted_groups, default False so @me in muted groups still works)
        group_meta: dict[str, dict[str, Any]] = {}
        non_muted_ids: set[str] | None = None
        top_active_groups: list[dict[str, Any]] = []
        if hasattr(self.lark, "list_group_chats"):
            try:
                groups = self.lark.list_group_chats(
                    exclude_muted=self.config.filter.exclude_muted_groups,
                    page_size=100,
                )
                non_muted_ids = set()
                for g in groups:
                    cid = str(g.get("chat_id") or "")
                    if not cid:
                        continue
                    non_muted_ids.add(cid)
                    g_name = str(g.get("name") or "")
                    g_link = str(g.get("chat_app_link") or "")
                    group_meta[cid] = {
                        "chat_name": g_name,
                        "chat_app_link": g_link,
                    }
                    if (
                        len(top_active_groups) < 10
                        and cid != self.config.approval.approval_chat_id
                        and self._is_group_allowed(cid, g_name)
                    ):
                        top_active_groups.append({"chat_id": cid, "chat_name": g_name, "chat_app_link": g_link})
            except LarkCLIError as exc:
                logger.warning("list_group_chats failed (continuing with group search): %s", exc)

        if not hasattr(self.lark, "search_group_at_me_messages"):
            return {}

        search_msgs = self.lark.search_group_at_me_messages(
            start_iso=start_dt.isoformat(timespec="seconds"),
            page_limit=5,
        )

        candidates: dict[str, dict[str, Any]] = {}
        for m in search_msgs:
            if m.get("deleted"):
                continue
            cid = str(m.get("chat_id") or "")
            if not cid or cid == self.config.approval.approval_chat_id:
                continue

            sender = m.get("sender") or {}
            sender_id = str(sender.get("id") or "")
            if sender_id == my_open_id or sender.get("sender_type") == "app":
                continue

            if not message_mentions_user(
                m,
                my_open_id,
                include_at_all=self.config.filter.include_at_all,
            ):
                continue

            if self.config.filter.exclude_muted_groups and non_muted_ids is not None and cid not in non_muted_ids:
                continue

            meta = group_meta.get(cid, {})
            chat_name = str(m.get("chat_name") or meta.get("chat_name") or cid)
            if not self._is_group_allowed(cid, chat_name):
                continue

            msg_id = str(m.get("message_id") or "")
            entry = candidates.setdefault(
                cid,
                {
                    "chat_id": cid,
                    "chat_type": "group",
                    "chat_name": chat_name,
                    "chat_app_link": str(m.get("message_app_link") or meta.get("chat_app_link") or ""),
                    "trigger_msg_ids": set(),
                    "from_active_fallback": False,
                },
            )
            if msg_id:
                entry["trigger_msg_ids"].add(msg_id)
            if not entry["chat_app_link"] and m.get("message_app_link"):
                entry["chat_app_link"] = str(m["message_app_link"])

        # Also inspect top recently active groups directly in case search lags on post/rich @me msgs
        for g in top_active_groups:
            cid = g["chat_id"]
            if cid not in candidates:
                candidates[cid] = {
                    "chat_id": cid,
                    "chat_type": "group",
                    "chat_name": g["chat_name"] or cid,
                    "chat_app_link": g["chat_app_link"],
                    "trigger_msg_ids": set(),
                    "from_active_fallback": True,
                }

        return candidates

    def _notify_user(self, draft: DraftRecord, *, reuse_live_card: dict[str, Any] | None = None) -> None:
        self.sender.notify_pending_draft(
            draft,
            allow_reuse_live_card=True,
            reuse_live_card=reuse_live_card,
        )

    def scan_once(
        self,
        *,
        now: datetime | None = None,
        dry_run: bool = False,
        respect_debounce: bool = True,
    ) -> ScanStats:
        tz = self.config.schedule.tz
        current = (now or datetime.now(tz)).astimezone(tz)
        stats = ScanStats()
        stats_lock = threading.Lock()
        live_t3_cache = _LiveT3ThreadCache()

        candidates = self._discover_candidate_chats(current)
        group_candidates = self._discover_group_at_me_chats(current)
        stats.candidate_chats = len(candidates)
        stats.candidate_group_chats = len(group_candidates)

        work_items: list[tuple[str, str, dict[str, Any]]] = [
            ("p2p", cid, info) for cid, info in candidates.items()
        ] + [
            ("group", cid, info) for cid, info in group_candidates.items()
        ]
        max_workers = max(1, int(getattr(self.config.antigravity, "max_concurrency", 3) or 1))
        logger.info(
            "Scan started: %d active P2P candidate chat(s), %d group @me candidate chat(s) (max_concurrency=%d)",
            len(candidates),
            len(group_candidates),
            max_workers,
        )

        def _run_item(kind: str, cid: str, info: dict[str, Any]) -> None:
            try:
                if kind == "p2p":
                    self._process_p2p_chat(
                        cid,
                        info,
                        now=current,
                        dry_run=dry_run,
                        respect_debounce=respect_debounce,
                        stats=stats,
                        stats_lock=stats_lock,
                        live_t3_cache=live_t3_cache,
                    )
                else:
                    self._process_group_chat(
                        cid,
                        info,
                        now=current,
                        dry_run=dry_run,
                        respect_debounce=respect_debounce,
                        stats=stats,
                        stats_lock=stats_lock,
                        live_t3_cache=live_t3_cache,
                    )
            except Exception as exc:
                if kind == "p2p":
                    logger.exception("Error processing P2P chat %s (%s)", cid, info.get("peer_name"))
                    err_label = f"{info.get('peer_name') or cid}: {exc}"
                else:
                    logger.exception("Error processing group chat %s (%s)", cid, info.get("chat_name"))
                    err_label = f"群[{info.get('chat_name') or cid}]: {exc}"
                with stats_lock:
                    stats.errors.append(err_label)

        if len(work_items) <= 1 or max_workers == 1:
            for kind, cid, info in work_items:
                _run_item(kind, cid, info)
        else:
            pool_size = min(max_workers, len(work_items))
            with ThreadPoolExecutor(max_workers=pool_size, thread_name_prefix="dm-worker") as executor:
                futures = [
                    executor.submit(_run_item, kind, cid, info)
                    for kind, cid, info in work_items
                ]
                for fut in as_completed(futures):
                    fut.result()

        if not dry_run:
            self.db.set_meta("last_scan_at", current.isoformat(timespec="seconds"))
        return stats

    def _collect_recent_t3_threads(
        self,
        chat_id: str,
        *,
        live_cache: _LiveT3ThreadCache | None = None,
    ) -> list[dict[str, Any]]:
        if not self.config.t3code.enabled:
            return []
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()

        # 1. Prioritize threads already submitted from this same Feishu chat
        for item in self.db.list_recent_t3_threads_for_chat(chat_id, limit=5):
            tid = str(item.get("thread_id") or "")
            if tid and tid not in seen:
                seen.add(tid)
                merged.append(dict(item))

        # 2. Add recent live T3 threads across all owned apps (cached once per scan)
        t3_client = getattr(self.sender, "t3", None)
        if live_cache is not None:
            live_threads = live_cache.get(t3_client)
        elif t3_client is not None and hasattr(t3_client, "list_recent_threads_for_owned_apps"):
            try:
                live_threads = list(
                    t3_client.list_recent_threads_for_owned_apps(
                        per_project_limit=4,
                        max_total=18,
                        max_age_days=7,
                    )
                )
            except Exception as exc:
                logger.warning("Failed to list recent T3 threads: %s", exc)
                live_threads = []
        else:
            live_threads = []

        for item in live_threads:
            tid = str(item.get("thread_id") or "")
            if not tid:
                continue
            if tid in seen:
                # Enrich same-chat entry with fresh live status/title/link
                for existing in merged:
                    if existing.get("thread_id") == tid:
                        if item.get("title"):
                            existing["title"] = item["title"]
                        if item.get("link"):
                            existing["link"] = item["link"]
                        existing["status"] = item.get("status") or existing.get("status")
                        existing["settled"] = bool(item.get("settled"))
                        break
                continue
            seen.add(tid)
            merged.append(dict(item))
        return merged

    @staticmethod
    def _parse_draft_created_ts(draft: DraftRecord) -> float:
        raw = str(draft.created_at or "").strip()
        if not raw:
            return 0.0
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0

    def _annotate_pending_with_manual_reply(
        self,
        chat_id: str,
        *,
        msg_id: str,
        text: str,
        reply_time: str,
        reply_ts: float,
        is_holding: bool,
    ) -> list[int]:
        """Keep pending drafts interactive after a manual reply; annotate them with a notice banner."""
        annotated_ids: list[int] = []
        for d in self.db.list_drafts_for_chat(chat_id, limit=10):
            if d.status != "pending":
                continue
            if d.t3_task.get("source") == "t3_conclusion":
                created_ts = self._parse_draft_created_ts(d)
                if reply_ts <= 0 or (created_ts > 0 and reply_ts <= created_ts + 1.0):
                    continue
            else:
                if reply_ts > 0 and d.source_last_msg_ts > reply_ts + 1.0:
                    continue
            if d.manual_reply_msg_id == msg_id:
                annotated_ids.append(d.id)
                continue
            updated = self.db.set_manual_reply_info(
                d.id,
                msg_id=msg_id,
                text=text or "（非文本消息）",
                reply_time=reply_time,
                is_holding=is_holding,
            )
            if updated is not None:
                self.sender.refresh_pending_card(updated)
                annotated_ids.append(updated.id)
        return annotated_ids

    def _supersede_pending_after_manual_reply(
        self,
        chat_id: str,
        *,
        manual_msg_ts: float,
        note: str,
    ) -> list[int]:
        """Supersede pending drafts in `chat_id` only when a genuine manual reply came after them."""
        superseded_ids: list[int] = []
        for d in self.db.list_drafts_for_chat(chat_id, limit=10):
            if d.status != "pending":
                continue
            if d.t3_task.get("source") == "t3_conclusion":
                created_ts = self._parse_draft_created_ts(d)
                # Only supersede a T3 conclusion draft if the user manually replied AFTER the conclusion was created
                if manual_msg_ts <= 0 or (created_ts > 0 and manual_msg_ts <= created_ts + 1.0):
                    continue
            else:
                if manual_msg_ts > 0 and d.source_last_msg_ts > manual_msg_ts + 1.0:
                    continue
            self.db.mark_draft_status(d.id, "superseded", error_message=note)
            refreshed = self.db.get_draft(d.id) or d
            self.sender.update_approval_card(refreshed, status="superseded", note=note)
            superseded_ids.append(d.id)
        return superseded_ids

    def _reconcile_stale_pending_drafts(
        self,
        chat_id: str,
        *,
        latest_ts: float,
        latest_msg_id: str,
        note: str,
    ) -> int:
        """Archive stale non-T3-conclusion pending drafts once newer messages/replies moved the chat forward."""
        reconciled = 0
        for d in self.db.list_drafts_for_chat(chat_id, limit=10):
            if d.status != "pending":
                continue
            if d.t3_task.get("source") == "t3_conclusion":
                continue
            if d.source_last_msg_id == latest_msg_id:
                continue
            if latest_ts > 0 and d.source_last_msg_ts > latest_ts:
                continue
            self.db.mark_draft_status(d.id, "superseded", error_message=note)
            refreshed = self.db.get_draft(d.id) or d
            self.sender.update_approval_card(refreshed, status="superseded", note=note)
            reconciled += 1
        return reconciled

    def _run_triage_and_create_draft(
        self,
        *,
        chat_id: str,
        chat_type: str,
        chat_name: str,
        peer_open_id: str,
        peer_name: str,
        chat_app_link: str,
        target_msg: dict[str, Any],
        target_msg_ts: float,
        source_bundle: list[dict[str, Any]],
        context_asc: list[dict[str, Any]],
        dry_run: bool,
        stats: ScanStats,
        stats_lock: threading.Lock | None = None,
        live_t3_cache: _LiveT3ThreadCache | None = None,
        manual_holding_reply: dict[str, Any] | None = None,
    ) -> None:
        lock_ctx = stats_lock if stats_lock is not None else nullcontext()
        target_msg_id = str(target_msg.get("message_id") or "")
        holding_msg_id = str((manual_holding_reply or {}).get("msg_id") or "")
        holding_text = str((manual_holding_reply or {}).get("text") or "")
        holding_time = str((manual_holding_reply or {}).get("time") or "")
        holding_ts = float((manual_holding_reply or {}).get("ts") or 0.0)
        handled_msg_id = holding_msg_id or target_msg_id
        handled_msg_ts = holding_ts or target_msg_ts

        attachment_paths: list[str] = []
        if self.config.filter.download_attachments and self._has_attachment_content(source_bundle):
            dl_dir = self.config.attachments_path / chat_id
            try:
                dl_msgs = self.lark.list_chat_messages(
                    chat_id,
                    page_size=min(max(len(source_bundle) + 3, 8), 15),
                    order="desc",
                    include_reactions=False,
                    download_resources=True,
                    cwd=dl_dir,
                )
                attachment_paths = self._extract_attachment_paths(dl_msgs, dl_dir)
            except LarkCLIError as exc:
                logger.warning("Attachment download failed for %s: %s", chat_id, exc)

        remind_only = self._is_remind_only(peer_open_id, peer_name)
        recent_t3_threads = (
            self._collect_recent_t3_threads(chat_id, live_cache=live_t3_cache)
            if (not remind_only and self.config.t3code.enabled)
            else []
        )
        kb_docs: list[dict[str, Any]] = []
        if not remind_only and self.kb is not None and self.config.knowledge_base.enabled:
            try:
                kb_docs = self.kb.search_for_messages(source_bundle)
            except Exception as exc:
                logger.warning("KB search failed for %s: %s", chat_id, exc)
        label = f"群「{chat_name}」/{peer_name}" if chat_type == "group" else peer_name
        logger.info("Triaging %s (%s), %d msg(s), %d kb hit(s)", label, chat_id, len(source_bundle), len(kb_docs))
        triage_kwargs: dict[str, Any] = {
            "peer_name": peer_name,
            "messages": context_asc,
            "remind_only": remind_only,
            "attachment_paths": attachment_paths,
            "chat_type": chat_type,
            "chat_name": chat_name,
            "highlight_msg_id": target_msg_id if chat_type == "group" else "",
            "recent_t3_threads": recent_t3_threads,
            "kb_docs": kb_docs,
        }
        if holding_text:
            triage_kwargs["manual_holding_reply"] = holding_text
        triage = self.agy.triage(**triage_kwargs)

        if not triage.needs_reply:
            logger.info("No reply needed for %s (%s): %s", label, chat_id, triage.reason)
            with lock_ctx:
                stats.skipped_no_reply_needed += 1
            if not dry_run:
                self._reconcile_stale_pending_drafts(
                    chat_id,
                    latest_ts=target_msg_ts,
                    latest_msg_id=target_msg_id,
                    note="会话已有更新消息且无需继续回复，旧草稿自动归档",
                )
                self.db.upsert_chat_state(
                    chat_id,
                    peer_open_id=peer_open_id,
                    peer_name=peer_name,
                    last_handled_msg_id=handled_msg_id,
                    last_handled_msg_ts=handled_msg_ts,
                )
                self.db.log_audit(None, "triage_no_reply", f"chat={chat_id} type={chat_type} peer={peer_name} reason={triage.reason}")
            return

        if triage.direct_t3_handoff and triage.t3_task.get("should_submit"):
            logger.info(
                "Direct T3 Code handoff from Stage 1 for %s: %s (app=%s, action=%s)",
                label,
                triage.topic_summary,
                triage.t3_task.get("app_id"),
                triage.t3_task.get("action"),
            )
            summary = triage.reason or triage.topic_summary
            draft_reply = triage.quick_draft or "我看下"
            alt_reply = ""
            confidence = "high"
            missing_info = ""
            evidence = []
            conv_id = triage.conversation_id
            t3_task = triage.t3_task
        elif triage.needs_investigation or not triage.quick_draft:
            logger.info("Running deep Antigravity investigation for %s: %s", label, triage.topic_summary)
            try:
                inv_kwargs: dict[str, Any] = {
                    "peer_name": peer_name,
                    "messages": context_asc,
                    "triage": triage,
                    "attachment_paths": attachment_paths,
                    "chat_type": chat_type,
                    "chat_name": chat_name,
                    "highlight_msg_id": target_msg_id if chat_type == "group" else "",
                    "recent_t3_threads": recent_t3_threads,
                    "kb_docs": kb_docs,
                }
                if holding_text:
                    inv_kwargs["manual_holding_reply"] = holding_text
                draft_out = self.agy.investigate_and_draft(**inv_kwargs)
            except AgyEngineError as exc:
                logger.warning(
                    "Deep investigation failed/timed out for %s (%s); falling back to fast draft",
                    label,
                    exc,
                )
                draft_out = self.agy.fallback_draft_no_tools(
                    peer_name=peer_name,
                    messages=context_asc,
                    triage=triage,
                    error_reason=str(exc)[:180],
                    chat_type=chat_type,
                    chat_name=chat_name,
                    highlight_msg_id=target_msg_id if chat_type == "group" else "",
                    recent_t3_threads=recent_t3_threads,
                )
            summary = draft_out.summary or triage.topic_summary
            draft_reply = draft_out.draft_reply
            alt_reply = draft_out.alt_reply
            confidence = draft_out.confidence
            missing_info = draft_out.missing_info
            evidence = draft_out.evidence
            conv_id = draft_out.conversation_id
            t3_task = draft_out.t3_task
        else:
            summary = triage.reason or triage.topic_summary
            draft_reply = triage.quick_draft
            alt_reply = ""
            confidence = "high"
            missing_info = ""
            evidence = [
                {
                    "source": f"团队知识库《{d['title']}》" + (f"（{d['owner_name']}）" if d.get("owner_name") else ""),
                    "detail": (d.get("summary") or d.get("content_excerpt") or "")[:160],
                    "url": d.get("url") or "",
                }
                for d in kb_docs
                if d.get("url") and d["url"] in draft_reply
            ]
            conv_id = triage.conversation_id
            t3_task = {}

        if dry_run:
            logger.info(
                "[DRY-RUN] Would create %s draft for %s (%s): topic=%s | draft=%s",
                chat_type,
                label,
                chat_id,
                triage.topic_summary,
                draft_reply[:120],
            )
            with lock_ctx:
                stats.drafts_created += 1
            return

        reusable_live = self.db.get_reusable_live_card_for_chat(
            chat_id,
            max_age_minutes=self.config.web.reuse_live_card_minutes,
            max_intervening_cards=self.config.web.reuse_live_card_max_intervening,
        )
        reused_msg_id = (reusable_live or {}).get("approval_message_id") or ""

        old_ids = self.db.supersede_pending_drafts_for_chat(chat_id)
        for oid in old_ids:
            old = self.db.get_draft(oid)
            if old and old.approval_message_id != reused_msg_id:
                self.sender.update_approval_card(
                    old,
                    status="superseded",
                    note="收到更新消息，已合并生成更新版草稿",
                )

        draft = self.db.create_draft(
            chat_id=chat_id,
            peer_open_id=peer_open_id,
            peer_name=peer_name,
            chat_app_link=chat_app_link,
            source_last_msg_id=target_msg_id,
            source_last_msg_time=str(target_msg.get("create_time") or ""),
            source_last_msg_ts=target_msg_ts,
            source_messages=source_bundle,
            topic_summary=triage.topic_summary,
            urgency=triage.urgency,
            confidence=confidence,
            summary=summary,
            draft_reply=draft_reply,
            alt_reply=alt_reply,
            missing_info=missing_info,
            evidence=evidence,
            agy_conversation_id=conv_id,
            chat_type=chat_type,
            chat_name=chat_name,
            t3_task=t3_task,
            manual_reply_msg_id=holding_msg_id,
            manual_reply_text=holding_text,
            manual_reply_time=holding_time,
            manual_reply_is_holding=bool(holding_msg_id),
        )
        self.db.upsert_chat_state(
            chat_id,
            peer_open_id=peer_open_id,
            peer_name=peer_name,
            last_handled_msg_id=handled_msg_id,
            last_handled_msg_ts=handled_msg_ts,
        )
        self._notify_user(draft, reuse_live_card=reusable_live)
        with lock_ctx:
            stats.drafts_created += 1
            stats.created_draft_ids.append(draft.id)
        logger.info("Draft #%d created and sent for approval (%s)", draft.id, label)

    def _process_p2p_chat(
        self,
        chat_id: str,
        info: dict[str, Any],
        *,
        now: datetime,
        dry_run: bool,
        respect_debounce: bool,
        stats: ScanStats,
        stats_lock: threading.Lock | None = None,
        live_t3_cache: _LiveT3ThreadCache | None = None,
    ) -> None:
        lock_ctx = stats_lock if stats_lock is not None else nullcontext()
        tz = self.config.schedule.tz
        peer_open_id = info.get("peer_open_id") or ""
        peer_name = info.get("peer_name") or peer_open_id
        chat_app_link = info.get("chat_app_link") or ""

        if peer_open_id == self.config.user.open_id:
            with lock_ctx:
                stats.skipped_filtered += 1
            return

        if not self._is_user_allowed(peer_open_id, peer_name):
            with lock_ctx:
                stats.skipped_filtered += 1
            return

        raw_desc = self.lark.list_chat_messages(
            chat_id,
            page_size=self.config.filter.context_message_limit,
            order="desc",
            include_reactions=False,
        )
        valid_desc = [
            m for m in raw_desc
            if not m.get("deleted") and m.get("msg_type") != "system"
        ]
        if not valid_desc:
            return

        newest = valid_desc[0]
        newest_id = str(newest.get("message_id") or "")
        newest_sender = newest.get("sender") or {}
        newest_sender_id = str(newest_sender.get("id") or "")
        newest_dt = parse_lark_time(newest.get("create_time"), tz) or now
        newest_ts = newest_dt.timestamp()

        for m in valid_desc:
            s = m.get("sender") or {}
            sid = str(s.get("id") or "")
            if sid and sid != self.config.user.open_id:
                peer_open_id = sid
                if s.get("name"):
                    peer_name = str(s["name"])
                break

        if not self._is_user_allowed(peer_open_id, peer_name):
            with lock_ctx:
                stats.skipped_filtered += 1
            return

        if newest_sender_id == self.config.user.open_id:
            copilot_sent_ids = self.db.get_copilot_sent_message_ids(chat_id)
            if newest_id in copilot_sent_ids:
                with lock_ctx:
                    stats.skipped_replied += 1
                if not dry_run:
                    logger.debug(
                        "Latest message %s in %s (%s) was sent by copilot itself; keeping any pending follow-up/T3 drafts",
                        newest_id,
                        chat_id,
                        peer_name,
                    )
                    self.db.upsert_chat_state(
                        chat_id,
                        peer_open_id=peer_open_id,
                        peer_name=peer_name,
                        last_handled_msg_id=newest_id,
                        last_handled_msg_ts=newest_ts,
                    )
                return

            newest_text = _extract_plain_text(newest)
            holding = is_holding_reply(newest_text)
            newest_time_str = newest_dt.strftime("%H:%M")
            annotated_ids: list[int] = []
            if not dry_run:
                annotated_ids = self._annotate_pending_with_manual_reply(
                    chat_id,
                    msg_id=newest_id,
                    text=newest_text,
                    reply_time=newest_time_str,
                    reply_ts=newest_ts,
                    is_holding=holding,
                )

            # Part 2: If the user sent a brief holding reply (e.g. "我看下", "稍后处理")
            # before any draft existed, still trigger AI research / T3 proposal on the peer's question.
            state = self.db.get_chat_state(chat_id)
            already_handled_holding = bool(
                (state and state.get("last_handled_msg_id") == newest_id)
                or self.db.has_draft_for_message(chat_id, newest_id)
            )
            has_existing_pending = bool(annotated_ids) or any(
                d.status == "pending" for d in self.db.list_drafts_for_chat(chat_id, limit=5)
            )
            within_lookback = (
                not info.get("from_active_fallback")
                or newest_dt >= (now - timedelta(hours=self.config.schedule.initial_lookback_hours))
            )
            if holding and within_lookback and not has_existing_pending and not already_handled_holding:
                if respect_debounce:
                    age_seconds = (now - newest_dt).total_seconds()
                    if 0 <= age_seconds < self.config.schedule.debounce_seconds:
                        logger.info(
                            "Debouncing holding reply in P2P chat %s (%s): %ds old (< %ds)",
                            chat_id,
                            peer_name,
                            int(age_seconds),
                            self.config.schedule.debounce_seconds,
                        )
                        with lock_ctx:
                            stats.skipped_debounced += 1
                        return

                # Locate the contiguous peer message(s) immediately before this holding reply
                preceding_peer_msgs: list[dict[str, Any]] = []
                aborted = False
                for m in valid_desc[1:]:
                    msender = m.get("sender") or {}
                    sid = str(msender.get("id") or "")
                    if sid == self.config.user.open_id:
                        if preceding_peer_msgs:
                            break
                        mdt = parse_lark_time(m.get("create_time"), tz)
                        mtext = _extract_plain_text(m)
                        if mdt and (newest_ts - mdt.timestamp()) <= 120 and (
                            is_holding_reply(mtext) or len(mtext) <= 12
                        ):
                            continue
                        aborted = True
                        break
                    if msender.get("sender_type") == "app":
                        break
                    preceding_peer_msgs.append(m)

                if not aborted and preceding_peer_msgs:
                    preceding_peer_msgs.reverse()
                    peer_target = preceding_peer_msgs[-1]
                    peer_target_id = str(peer_target.get("message_id") or "")
                    peer_target_dt = parse_lark_time(peer_target.get("create_time"), tz) or newest_dt
                    max_gap = timedelta(hours=max(self.config.schedule.initial_lookback_hours, 4))
                    if (
                        peer_target_id
                        and (newest_dt - peer_target_dt) <= max_gap
                        and not self.db.has_draft_for_message(chat_id, peer_target_id)
                    ):
                        logger.info(
                            "Manual holding reply %r in P2P chat %s (%s); triggering follow-up triage/T3",
                            newest_text[:40],
                            chat_id,
                            peer_name,
                        )
                        self._run_triage_and_create_draft(
                            chat_id=chat_id,
                            chat_type="p2p",
                            chat_name="",
                            peer_open_id=peer_open_id,
                            peer_name=peer_name,
                            chat_app_link=chat_app_link,
                            target_msg=peer_target,
                            target_msg_ts=peer_target_dt.timestamp(),
                            source_bundle=preceding_peer_msgs,
                            context_asc=list(reversed(valid_desc)),
                            dry_run=dry_run,
                            stats=stats,
                            stats_lock=stats_lock,
                            live_t3_cache=live_t3_cache,
                            manual_holding_reply={
                                "msg_id": newest_id,
                                "text": newest_text,
                                "time": newest_time_str,
                                "ts": newest_ts,
                            },
                        )
                        return

            with lock_ctx:
                stats.skipped_replied += 1
            if not dry_run:
                self.db.upsert_chat_state(
                    chat_id,
                    peer_open_id=peer_open_id,
                    peer_name=peer_name,
                    last_handled_msg_id=newest_id,
                    last_handled_msg_ts=newest_ts,
                )
            return

        if newest_sender.get("sender_type") == "app":
            with lock_ctx:
                stats.skipped_filtered += 1
            return

        # For fallback chats added from active chat-list, ignore stale messages older than lookback window
        if info.get("from_active_fallback"):
            cutoff = now - timedelta(hours=self.config.schedule.initial_lookback_hours)
            if newest_dt < cutoff:
                return

        state = self.db.get_chat_state(chat_id)
        if not dry_run:
            # If the newest peer message was already handled (e.g. a closing "谢谢/成功啦" with needs_reply=False),
            # archive any older stale pending draft. Otherwise do NOT supersede prematurely on intermediate
            # manual replies — let triage decide if the conversation actually closed.
            if state and state.get("last_handled_msg_id") == newest_id:
                self._reconcile_stale_pending_drafts(
                    chat_id,
                    latest_ts=newest_ts,
                    latest_msg_id=newest_id,
                    note="该私聊已有后续已处理消息，旧草稿自动归档",
                )

        if state and state.get("last_handled_msg_id") == newest_id:
            with lock_ctx:
                stats.skipped_already_handled += 1
            return
        if self.db.has_draft_for_message(chat_id, newest_id):
            with lock_ctx:
                stats.skipped_already_handled += 1
            return

        if respect_debounce:
            age_seconds = (now - newest_dt).total_seconds()
            if 0 <= age_seconds < self.config.schedule.debounce_seconds:
                logger.info(
                    "Debouncing P2P chat %s (%s): last message %ds old (< %ds)",
                    chat_id,
                    peer_name,
                    int(age_seconds),
                    self.config.schedule.debounce_seconds,
                )
                with lock_ctx:
                    stats.skipped_debounced += 1
                return

        context_asc = list(reversed(valid_desc))
        trailing_peer_msgs: list[dict[str, Any]] = []
        for m in valid_desc:
            sid = str((m.get("sender") or {}).get("id") or "")
            if sid == self.config.user.open_id:
                break
            trailing_peer_msgs.append(m)
        trailing_peer_msgs.reverse()

        self._run_triage_and_create_draft(
            chat_id=chat_id,
            chat_type="p2p",
            chat_name="",
            peer_open_id=peer_open_id,
            peer_name=peer_name,
            chat_app_link=chat_app_link,
            target_msg=newest,
            target_msg_ts=newest_ts,
            source_bundle=trailing_peer_msgs,
            context_asc=context_asc,
            dry_run=dry_run,
            stats=stats,
            stats_lock=stats_lock,
            live_t3_cache=live_t3_cache,
        )

    def _process_group_chat(
        self,
        chat_id: str,
        info: dict[str, Any],
        *,
        now: datetime,
        dry_run: bool,
        respect_debounce: bool,
        stats: ScanStats,
        stats_lock: threading.Lock | None = None,
        live_t3_cache: _LiveT3ThreadCache | None = None,
    ) -> None:
        lock_ctx = stats_lock if stats_lock is not None else nullcontext()
        tz = self.config.schedule.tz
        my_open_id = self.config.user.open_id
        chat_name = str(info.get("chat_name") or chat_id)
        chat_app_link = str(info.get("chat_app_link") or "")
        trigger_ids: set[str] = set(info.get("trigger_msg_ids") or set())

        raw_desc = self.lark.list_chat_messages(
            chat_id,
            page_size=max(self.config.filter.context_message_limit, 20),
            order="desc",
            include_reactions=False,
        )
        valid_desc = [
            m for m in raw_desc
            if not m.get("deleted") and m.get("msg_type") != "system"
        ]
        if not valid_desc:
            return

        # Find the newest @me message sent by someone else
        target_idx: int | None = None
        for idx, m in enumerate(valid_desc):
            sender = m.get("sender") or {}
            sid = str(sender.get("id") or "")
            if sid == my_open_id or sender.get("sender_type") == "app":
                continue
            mid = str(m.get("message_id") or "")
            if (mid and mid in trigger_ids) or message_mentions_user(
                m,
                my_open_id,
                include_at_all=self.config.filter.include_at_all,
            ):
                target_idx = idx
                break

        if target_idx is None:
            return

        target_msg = valid_desc[target_idx]
        target_msg_id = str(target_msg.get("message_id") or "")
        target_sender = target_msg.get("sender") or {}
        peer_open_id = str(target_sender.get("id") or "")
        peer_name = str(target_sender.get("name") or peer_open_id)
        target_dt = parse_lark_time(target_msg.get("create_time"), tz) or now
        target_ts = target_dt.timestamp()

        if info.get("from_active_fallback"):
            cutoff = now - timedelta(hours=self.config.schedule.initial_lookback_hours)
            if target_dt < cutoff:
                return

        if not self._is_user_allowed(peer_open_id, peer_name):
            with lock_ctx:
                stats.skipped_filtered += 1
            return

        # Check if user already replied in the main group stream AFTER target_msg, or inside target_msg's thread
        my_main_replies = [
            m for m in valid_desc[:target_idx]
            if str((m.get("sender") or {}).get("id") or "") == my_open_id
        ]
        my_thread_replies = [
            tr for tr in (target_msg.get("thread_replies") or [])
            if not tr.get("deleted") and str((tr.get("sender") or {}).get("id") or "") == my_open_id
        ]
        replied_in_main = bool(my_main_replies)
        replied_in_thread = bool(my_thread_replies)
        if replied_in_main or replied_in_thread:
            copilot_sent_ids = self.db.get_copilot_sent_message_ids(chat_id)
            latest_manual_msg: dict[str, Any] | None = None
            latest_manual_dt: datetime | None = None
            latest_manual_ts = 0.0
            for m in my_main_replies + my_thread_replies:
                mid = str(m.get("message_id") or "")
                if mid in copilot_sent_ids:
                    continue
                mdt = parse_lark_time(m.get("create_time"), tz) or target_dt
                ts = mdt.timestamp()
                if ts >= latest_manual_ts:
                    latest_manual_ts = ts
                    latest_manual_dt = mdt
                    latest_manual_msg = m

            if latest_manual_msg is not None and latest_manual_dt is not None:
                manual_id = str(latest_manual_msg.get("message_id") or "")
                manual_text = _extract_plain_text(latest_manual_msg)
                manual_time_str = latest_manual_dt.strftime("%H:%M")
                holding = is_holding_reply(manual_text)
                annotated_ids: list[int] = []
                if not dry_run:
                    annotated_ids = self._annotate_pending_with_manual_reply(
                        chat_id,
                        msg_id=manual_id,
                        text=manual_text,
                        reply_time=manual_time_str,
                        reply_ts=latest_manual_ts,
                        is_holding=holding,
                    )

                state = self.db.get_chat_state(chat_id)
                has_existing_pending = bool(annotated_ids) or any(
                    d.status == "pending" for d in self.db.list_drafts_for_chat(chat_id, limit=5)
                )
                already_handled = bool(
                    (state and state.get("last_handled_msg_id") in (manual_id, target_msg_id))
                    or self.db.has_draft_for_message(chat_id, target_msg_id)
                )
                if holding and not has_existing_pending and not already_handled:
                    if respect_debounce:
                        age_seconds = (now - latest_manual_dt).total_seconds()
                        if 0 <= age_seconds < self.config.schedule.debounce_seconds:
                            with lock_ctx:
                                stats.skipped_debounced += 1
                            return
                    logger.info(
                        "Manual holding reply %r in group「%s」; triggering follow-up triage/T3",
                        manual_text[:40],
                        chat_name,
                    )
                    self._run_triage_and_create_draft(
                        chat_id=chat_id,
                        chat_type="group",
                        chat_name=chat_name,
                        peer_open_id=peer_open_id,
                        peer_name=peer_name,
                        chat_app_link=chat_app_link,
                        target_msg=target_msg,
                        target_msg_ts=target_ts,
                        source_bundle=[target_msg],
                        context_asc=list(reversed(valid_desc)),
                        dry_run=dry_run,
                        stats=stats,
                        stats_lock=stats_lock,
                        live_t3_cache=live_t3_cache,
                        manual_holding_reply={
                            "msg_id": manual_id,
                            "text": manual_text,
                            "time": manual_time_str,
                            "ts": latest_manual_ts,
                        },
                    )
                    return

            with lock_ctx:
                stats.skipped_replied += 1
            if not dry_run:
                self.db.upsert_chat_state(
                    chat_id,
                    peer_open_id=peer_open_id,
                    peer_name=peer_name,
                    last_handled_msg_id=target_msg_id,
                    last_handled_msg_ts=target_ts,
                )
            return

        # Already handled or drafted this @me message?
        state = self.db.get_chat_state(chat_id)
        if state and state.get("last_handled_msg_id") == target_msg_id:
            with lock_ctx:
                stats.skipped_already_handled += 1
            return
        if self.db.has_draft_for_message(chat_id, target_msg_id):
            with lock_ctx:
                stats.skipped_already_handled += 1
            return

        # Include any immediate follow-up messages from the same sender right after @me
        source_bundle: list[dict[str, Any]] = [target_msg]
        latest_sender_dt = target_dt
        for m in reversed(valid_desc[:target_idx]):
            sid = str((m.get("sender") or {}).get("id") or "")
            if sid == peer_open_id:
                source_bundle.append(m)
                mdt = parse_lark_time(m.get("create_time"), tz)
                if mdt and mdt > latest_sender_dt:
                    latest_sender_dt = mdt
            else:
                break

        if respect_debounce:
            age_seconds = (now - latest_sender_dt).total_seconds()
            if 0 <= age_seconds < self.config.schedule.debounce_seconds:
                logger.info(
                    "Debouncing group %s (%s): @me msg %ds old (< %ds)",
                    chat_id,
                    chat_name,
                    int(age_seconds),
                    self.config.schedule.debounce_seconds,
                )
                with lock_ctx:
                    stats.skipped_debounced += 1
                return

        context_asc = list(reversed(valid_desc))
        self._run_triage_and_create_draft(
            chat_id=chat_id,
            chat_type="group",
            chat_name=chat_name,
            peer_open_id=peer_open_id,
            peer_name=peer_name,
            chat_app_link=chat_app_link,
            target_msg=target_msg,
            target_msg_ts=target_ts,
            source_bundle=source_bundle,
            context_asc=context_asc,
            dry_run=dry_run,
            stats=stats,
            stats_lock=stats_lock,
            live_t3_cache=live_t3_cache,
        )
