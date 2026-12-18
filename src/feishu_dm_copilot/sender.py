from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import re

from .card_builder import build_markdown_fallback, build_pending_card, build_resolved_card
from .config import AppConfig
from .db import DraftRecord, StateDB
from .lark_client import LarkCLIError, LarkClient, parse_lark_time
from .t3_client import T3Client, T3ClientError

logger = logging.getLogger(__name__)

REACTION_EMOJI_MAP = {
    "ok": "OK",
    "get": "Get",
    "done": "DONE",
    "thumbsup": "THUMBSUP",
    "onit": "OnIt",
    "thanks": "THANKS",
}


def parse_reaction_directive(text: str) -> str | None:
    """Parse `[reaction:Get]`, `[reaction:OK]`, `/get`, `/ok` into Feishu emoji_type."""
    s = (text or "").strip()
    m = re.fullmatch(r"\[reaction:([A-Za-z0-9_]+)\]", s, flags=re.IGNORECASE)
    if m:
        raw = m.group(1)
        return REACTION_EMOJI_MAP.get(raw.lower(), raw)
    m2 = re.fullmatch(r"/(ok|get|done|thumbsup|onit)", s, flags=re.IGNORECASE)
    if m2:
        return REACTION_EMOJI_MAP[m2.group(1).lower()]
    return None


@dataclass(slots=True)
class SendOutcome:
    ok: bool
    status: str  # "sent" | "conflict_aborted" | "already_sent" | "error"
    message: str
    sent_message_id: str = ""


@dataclass(slots=True)
class T3SubmitOutcome:
    ok: bool
    status: str  # "submitted" | "already_submitted" | "error"
    message: str
    thread_id: str = ""
    thread_link: str = ""
    reused: bool = False


class DraftSender:
    """Deterministic sender & T3 task submitter (only invoked after explicit owner confirmation)."""

    def __init__(
        self,
        config: AppConfig,
        db: StateDB,
        lark: LarkClient,
        t3: T3Client | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.lark = lark
        self.t3 = t3 or T3Client(config)

    def _has_manual_reply_after_draft(self, draft: DraftRecord) -> bool:
        """Check whether the user already manually replied after the draft's source message."""
        try:
            recent = self.lark.list_chat_messages(
                draft.chat_id,
                page_size=12,
                order="desc",
                include_reactions=False,
            )
        except LarkCLIError as exc:
            logger.warning("Pre-send conflict check failed for chat %s: %s", draft.chat_id, exc)
            return False

        tz = self.config.schedule.tz
        interim_msg_id = str(draft.t3_task.get("interim_sent_msg_id") or "").strip()
        seen_manual_msg_id = str(draft.manual_reply_msg_id or "").strip()
        copilot_sent_ids = self.db.get_copilot_sent_message_ids(draft.chat_id)
        if interim_msg_id:
            copilot_sent_ids.add(interim_msg_id)
        if seen_manual_msg_id:
            copilot_sent_ids.add(seen_manual_msg_id)
        is_t3_conclusion = draft.t3_task.get("source") == "t3_conclusion"
        conclusion_created_ts = 0.0
        if is_t3_conclusion and draft.created_at:
            try:
                conclusion_created_ts = datetime.fromisoformat(
                    str(draft.created_at).replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                conclusion_created_ts = 0.0

        def _is_manual_after(msg_obj: dict) -> bool:
            mid = str(msg_obj.get("message_id") or "")
            if mid and mid in copilot_sent_ids:
                return False
            if str((msg_obj.get("sender") or {}).get("id") or "") != self.config.user.open_id:
                return False
            if is_t3_conclusion and conclusion_created_ts > 0:
                dt = parse_lark_time(msg_obj.get("create_time"), tz)
                if dt is not None:
                    return dt.timestamp() > conclusion_created_ts + 1.0
            return True

        # `recent` is newest-first (desc). Walk from newest down to seen_manual_msg_id / interim_msg_id / source_last_msg_id.
        found_source = False
        for msg in recent:
            msg_id = str(msg.get("message_id") or "")
            if (interim_msg_id and msg_id == interim_msg_id) or (seen_manual_msg_id and msg_id == seen_manual_msg_id):
                # Reached our own earlier interim reply or the manual reply already shown on the card;
                # no unseen manual reply arrived after it.
                return False
            if msg_id == draft.source_last_msg_id:
                found_source = True
                # Also check if user already replied inside this message's thread
                for tr in msg.get("thread_replies") or []:
                    if tr.get("deleted"):
                        continue
                    if _is_manual_after(tr):
                        return True
                break
            if msg.get("deleted"):
                continue
            if _is_manual_after(msg):
                # If source message wasn't found yet, this manual user message is newer than source
                return True

        if not found_source:
            # Fallback timestamp comparison if >12 messages arrived since draft creation
            cutoff_ts = conclusion_created_ts if (is_t3_conclusion and conclusion_created_ts > 0) else draft.source_last_msg_ts
            for msg in recent:
                if msg.get("deleted"):
                    continue
                mid = str(msg.get("message_id") or "")
                if mid and mid in copilot_sent_ids:
                    continue
                sender_id = str((msg.get("sender") or {}).get("id") or "")
                if sender_id != self.config.user.open_id:
                    continue
                dt = parse_lark_time(msg.get("create_time"), tz)
                if dt and dt.timestamp() > cutoff_ts + 1.0:
                    return True
        return False

    def approve_and_send(
        self,
        draft_id: int,
        *,
        override_text: str | None = None,
        force: bool = False,
        update_token: str | None = None,
    ) -> SendOutcome:
        draft = self.db.get_draft(draft_id)
        if draft is None:
            return SendOutcome(ok=False, status="error", message=f"未找到草稿 #{draft_id}")

        if draft.status == "sent":
            return SendOutcome(
                ok=True,
                status="already_sent",
                message=f"草稿 #{draft_id} 已经发送过（message_id={draft.sent_message_id}）",
                sent_message_id=draft.sent_message_id,
            )

        reply_text = (override_text if override_text is not None else draft.draft_reply).strip()
        if not reply_text:
            return SendOutcome(ok=False, status="error", message="回复内容为空，无法发送")

        # If reply_text is a reaction directive like `[reaction:Get]` or `/ok`, react directly as user
        reaction_emoji = parse_reaction_directive(reply_text)
        if reaction_emoji and draft.source_last_msg_id:
            return self.send_reaction_as_user(
                draft.id,
                reaction_emoji,
                force=force,
                update_token=update_token,
            )

        if not force and self._has_manual_reply_after_draft(draft):
            msg = "检测到你在草稿生成后已亲自回复过对方，为避免重复发送已中止。如确认仍需发出，请引用回复「强发」。"
            self.db.mark_draft_status(draft.id, "conflict_aborted", msg)
            updated = self.db.get_draft(draft.id) or draft
            self.update_approval_card(updated, status="conflict_aborted", note=msg, update_token=update_token)
            return SendOutcome(ok=False, status="conflict_aborted", message=msg)

        idempotency_key = f"dmcop-{draft.id}-v{draft.version}"
        try:
            res = self.lark.send_reply_as_user(
                chat_id=draft.chat_id,
                text=reply_text,
                reply_to_message_id=draft.source_last_msg_id or None,
                idempotency_key=idempotency_key,
            )
        except LarkCLIError as exc:
            err = f"发送失败：{exc}"
            self.db.mark_draft_status(draft.id, "error", err)
            updated = self.db.get_draft(draft.id) or draft
            self.update_approval_card(updated, status="error", note=err, update_token=update_token)
            return SendOutcome(ok=False, status="error", message=err)

        sent_msg_id = str(res.get("message_id") or "")
        self.db.mark_draft_sent(draft.id, sent_message_id=sent_msg_id, sent_reply_text=reply_text)
        if sent_msg_id:
            self.db.upsert_chat_state(
                draft.chat_id,
                peer_open_id=draft.peer_open_id,
                peer_name=draft.peer_name,
                last_handled_msg_id=sent_msg_id,
                last_handled_msg_ts=draft.source_last_msg_ts + 1.0,
            )

        updated = self.db.get_draft(draft.id) or draft
        self.update_approval_card(
            updated,
            status="sent",
            note=f"已以 {self.config.user.name or '你'} 的身份回复（{sent_msg_id}）",
            update_token=update_token,
        )
        target_desc = (
            f"群「{draft.chat_name}」里的 {draft.peer_name}"
            if draft.chat_type == "group" and draft.chat_name
            else draft.peer_name
        )
        return SendOutcome(
            ok=True,
            status="sent",
            message=f"已以你的身份发送给 {target_desc}",
            sent_message_id=sent_msg_id,
        )

    def send_reaction_as_user(
        self,
        draft_id: int,
        emoji_type: str,
        *,
        force: bool = False,
        update_token: str | None = None,
    ) -> SendOutcome:
        draft = self.db.get_draft(draft_id)
        if draft is None:
            return SendOutcome(ok=False, status="error", message=f"未找到草稿 #{draft_id}")
        if draft.status == "sent":
            return SendOutcome(
                ok=True,
                status="already_sent",
                message=f"草稿 #{draft_id} 已经回复过",
                sent_message_id=draft.sent_message_id,
            )
        if not draft.source_last_msg_id:
            return SendOutcome(ok=False, status="error", message="缺少原消息 ID，无法贴表情回复")

        canonical = REACTION_EMOJI_MAP.get(emoji_type.strip().lower(), emoji_type.strip())
        if not force and self._has_manual_reply_after_draft(draft):
            msg = "检测到你在草稿生成后已亲自回复过对方，为避免重复已中止贴表情。"
            self.db.mark_draft_status(draft.id, "conflict_aborted", msg)
            updated = self.db.get_draft(draft.id) or draft
            self.update_approval_card(updated, status="conflict_aborted", note=msg, update_token=update_token)
            return SendOutcome(ok=False, status="conflict_aborted", message=msg)

        try:
            res = self.lark.add_reaction_as_user(
                message_id=draft.source_last_msg_id,
                emoji_type=canonical,
            )
        except LarkCLIError as exc:
            err = f"贴表情回复失败：{exc}"
            self.db.mark_draft_status(draft.id, "error", err)
            updated = self.db.get_draft(draft.id) or draft
            self.update_approval_card(updated, status="error", note=err, update_token=update_token)
            return SendOutcome(ok=False, status="error", message=err)

        reaction_id = str(res.get("reaction_id") or f"reaction:{canonical}")
        display_reply = f"[表情回复: {canonical}]"
        self.db.mark_draft_sent(draft.id, sent_message_id=reaction_id, sent_reply_text=display_reply)
        updated = self.db.get_draft(draft.id) or draft
        self.update_approval_card(
            updated,
            status="sent",
            note=f"已以 {self.config.user.name or '你'} 的身份给对方消息贴「{canonical}」表情",
            update_token=update_token,
        )
        return SendOutcome(
            ok=True,
            status="sent",
            message=f"已给 {draft.peer_name} 的消息贴「{canonical}」表情",
            sent_message_id=reaction_id,
        )

    def ignore_draft(self, draft_id: int, *, note: str = "你选择了忽略此条", update_token: str | None = None) -> bool:
        draft = self.db.get_draft(draft_id)
        if draft is None:
            return False
        self.db.mark_draft_status(draft.id, "ignored", note)
        updated = self.db.get_draft(draft.id) or draft
        self.update_approval_card(updated, status="ignored", note=note, update_token=update_token)
        return True

    def _collect_candidate_t3_threads(self, chat_id: str) -> list[dict]:
        """Merge recent same-chat DB threads with live recent threads across owned apps."""
        merged: list[dict] = []
        seen: set[str] = set()
        for item in self.db.list_recent_t3_threads_for_chat(chat_id, limit=5):
            tid = str(item.get("thread_id") or "").strip()
            if tid and tid not in seen:
                seen.add(tid)
                merged.append(dict(item))
        if hasattr(self.t3, "list_recent_threads_for_owned_apps"):
            try:
                live_items = self.t3.list_recent_threads_for_owned_apps(
                    per_project_limit=6,
                    max_total=20,
                    max_age_days=3,
                )
            except Exception as exc:
                logger.debug("list_recent_threads_for_owned_apps failed: %s", exc)
                live_items = []
            for item in live_items:
                tid = str(item.get("thread_id") or "").strip()
                if not tid:
                    continue
                if tid in seen:
                    # Enrich DB entry with live title/link/status if missing
                    for existing in merged:
                        if str(existing.get("thread_id") or "") == tid:
                            if not existing.get("title") and item.get("title"):
                                existing["title"] = item["title"]
                            if not existing.get("link") and item.get("link"):
                                existing["link"] = item["link"]
                            if item.get("status"):
                                existing["status"] = item["status"]
                            break
                    continue
                seen.add(tid)
                merged.append(dict(item))
        return merged

    def _fetch_recent_chat_context(self, draft: DraftRecord, *, max_age_minutes: int = 30) -> list[dict]:
        """Fetch recent Feishu messages in `draft.chat_id` near `draft.source_last_msg_ts` (chronological).

        Strictly filters out older unrelated messages (> max_age_minutes before the draft) so an
        earlier conversation with the same colleague (e.g. yesterday night's bug) cannot pollute
        T3 thread routing for a brand-new topic.
        """
        tz = self.config.schedule.tz
        anchor_ts = float(draft.source_last_msg_ts or 0.0)
        cutoff_ts = anchor_ts - max_age_minutes * 60.0 if anchor_ts > 0 else 0.0
        try:
            recent_desc = self.lark.list_chat_messages(
                draft.chat_id,
                page_size=12,
                order="desc",
                include_reactions=False,
            )
            valid: list[dict] = []
            for m in recent_desc:
                if m.get("deleted"):
                    continue
                if cutoff_ts > 0:
                    mdt = parse_lark_time(m.get("create_time"), tz)
                    if mdt is not None and mdt.timestamp() < cutoff_ts:
                        continue
                valid.append(m)
            if valid:
                return list(reversed(valid))
        except Exception as exc:
            logger.debug("Failed to fetch recent chat context for %s: %s", draft.chat_id, exc)
        return list(draft.source_messages or [])

    def _infer_manual_t3_target(
        self,
        draft: DraftRecord,
        extra_note: str,
        owned_apps_list: list[Any],
        *,
        force_new: bool = False,
        recent_threads: list[dict] | None = None,
        context_messages: list[dict] | None = None,
    ) -> tuple[Any | None, str, str]:
        """Pick the best owned app (or topically matching T3 thread) when user manually hands off a draft.

        Never blindly reuses an unrelated old thread just because it belongs to the same colleague.
        """
        note_low = (extra_note or "").lower()
        tz = self.config.schedule.tz
        anchor_ts = float(draft.source_last_msg_ts or 0.0)
        near_cutoff_ts = anchor_ts - 30 * 60.0 if anchor_ts > 0 else 0.0
        raw_ctx = context_messages if context_messages is not None else (draft.source_messages or [])
        near_ctx: list[dict] = []
        for m in raw_ctx[-10:]:
            if near_cutoff_ts > 0:
                mdt = parse_lark_time(m.get("create_time"), tz)
                if mdt is not None and mdt.timestamp() < near_cutoff_ts:
                    continue
            near_ctx.append(m)
        if not near_ctx:
            near_ctx = list((draft.source_messages or [])[-4:])
        msg_text = "\n".join(str(m.get("content") or "") for m in near_ctx)
        combined_low = f"{note_low}\n{(draft.topic_summary or '').lower()}\n{msg_text.lower()}"

        generic_zh_stop = {
            "服务", "系统", "平台", "应用", "项目", "模块", "工具", "管理", "维护", "开发",
            "前端", "后端", "问题", "排查", "修复", "处理", "确认", "查询", "用户", "名单",
            "任务", "异常", "报错", "失败", "支持", "需求", "优化", "调整", "修改", "更新",
            "今天", "昨天", "前天", "一下", "看下", "麻烦", "相关", "这个", "那个", "我们",
        }
        generic_en_stop = {
            "the", "and", "for", "with", "from", "this", "that", "api", "app", "bug",
            "fix", "error", "http", "https", "com", "cn", "img", "file", "text", "image",
        }

        if not force_new:
            candidates = (
                recent_threads
                if recent_threads is not None
                else self._collect_candidate_t3_threads(draft.chat_id)
            )
            # 1. If this chat currently has an actively watched/running T3 thread, reuse it.
            for rt in candidates:
                tid = str(rt.get("thread_id") or "").strip()
                if tid and self.db.has_active_watch_for_thread(draft.chat_id, tid, exclude_draft_id=draft.id):
                    return None, tid, str(rt.get("link") or "").strip()

            # 2. Otherwise require genuine topical overlap between thread title and conversation context!
            best_thread: dict | None = None
            best_thread_score = 0.0
            for rt in candidates:
                tid = str(rt.get("thread_id") or "").strip()
                title_low = str(rt.get("title") or "").lower()
                if not tid or not title_low:
                    continue
                score = 0.0
                # Strong signal: exact technical / ASCII identifiers (e.g. MissingGreenlet, task ids, model names)
                for en_tok in set(re.findall(r"[a-z][a-z0-9_-]{3,}|[0-9a-f]{6,}", title_low)):
                    if en_tok in generic_en_stop:
                        continue
                    if en_tok in note_low:
                        score += 16.0
                    elif en_tok in combined_low:
                        score += 12.0
                # Domain Chinese terms from thread title (2-4 char substrings excluding generic words)
                for zh_tok in set(re.findall(r"[\u4e00-\u9fff]{2,4}", title_low)):
                    if zh_tok in generic_zh_stop:
                        continue
                    if zh_tok in note_low:
                        score += 6.0
                    elif zh_tok in combined_low:
                        score += 4.0
                if score > best_thread_score:
                    best_thread_score = score
                    best_thread = rt

            if best_thread is not None and best_thread_score >= 8.0:
                return (
                    None,
                    str(best_thread.get("thread_id") or "").strip(),
                    str(best_thread.get("link") or "").strip(),
                )

        def _score_app(app: Any, text: str, weight: float) -> float:
            score = 0.0
            aid = (app.id or "").lower()
            aname = (app.name or "").lower()
            adesc = (app.description or "").lower()
            if aid and aid in text:
                score += 20.0 * weight
            if aname and aname in text:
                score += 18.0 * weight
            for tok in set(re.findall(r"[a-z][a-z0-9_-]{2,}|[\u4e00-\u9fff]{2,4}", f"{aname} {adesc}")):
                if tok in generic_zh_stop or tok in generic_en_stop:
                    continue
                if tok in text:
                    score += 3.0 * weight
            return score

        best_app = None
        best_score = 0.0
        for app in owned_apps_list:
            sc = _score_app(app, note_low, 2.5) + _score_app(app, combined_low, 1.0)
            if sc > best_score:
                best_score = sc
                best_app = app

        return (best_app or (owned_apps_list[0] if owned_apps_list else None)), "", ""

    def submit_t3_task(
        self,
        draft_id: int,
        *,
        extra_note: str = "",
        override_prompt: str = "",
        override_app_id: str = "",
        override_project: str = "",
        override_thread_id: str = "",
        force_new: bool = False,
        update_token: str | None = None,
        refresh_card: bool = True,
        agy: Any = None,
    ) -> T3SubmitOutcome:
        if not self.config.t3code.enabled:
            return T3SubmitOutcome(ok=False, status="error", message="config.toml 未启用 [t3code]")

        draft = self.db.get_draft(draft_id)
        if draft is None:
            return T3SubmitOutcome(ok=False, status="error", message=f"未找到草稿 #{draft_id}")

        if draft.t3_status == "submitted" and draft.t3_thread_id:
            return T3SubmitOutcome(
                ok=True,
                status="already_submitted",
                message=f"草稿 #{draft_id} 已提交过 T3 Code（{draft.t3_thread_id}）",
                thread_id=draft.t3_thread_id,
                thread_link=draft.t3_thread_link,
                reused=(draft.t3_task.get("action") == "continue"),
            )

        # Allow user to type "新建" / "新开" in card note to force a brand-new thread instead of reusing
        cleaned_note = extra_note.strip()
        if not force_new and cleaned_note:
            low_note = cleaned_note.lower()
            for prefix in ("新建：", "新建:", "新建 ", "新建", "新开：", "新开:", "新开 ", "新开", "new:", "new "):
                if low_note == prefix.strip() or low_note.startswith(prefix):
                    force_new = True
                    cleaned_note = cleaned_note[len(prefix) :].strip()
                    break

        t3_task = draft.t3_task
        owned_apps_list = self.config.load_owned_apps()
        owned_apps = {a.id: a for a in owned_apps_list}
        app_id = override_app_id.strip() or str(t3_task.get("app_id") or "").strip()
        app_cfg = owned_apps.get(app_id)

        target_thread_id = ""
        target_thread_link = ""
        if not force_new:
            if override_thread_id.strip():
                target_thread_id = override_thread_id.strip()
                for rt in self.db.list_recent_t3_threads_for_chat(draft.chat_id, limit=10):
                    if str(rt.get("thread_id") or "").strip() == target_thread_id:
                        target_thread_link = str(rt.get("link") or "").strip()
                        break
            elif not override_app_id.strip() and t3_task.get("action") == "continue" and t3_task.get("target_thread_id"):
                target_thread_id = str(t3_task.get("target_thread_id") or "").strip()
                target_thread_link = str(t3_task.get("target_thread_link") or "").strip()

        project = (
            override_project.strip()
            or (app_cfg.t3_project if app_cfg else "")
            or str(t3_task.get("t3_project") or "").strip()
        )
        if not target_thread_id and not project and owned_apps_list:
            candidate_threads = self._collect_candidate_t3_threads(draft.chat_id)
            recent_ctx = self._fetch_recent_chat_context(draft)
            planned_task: dict | None = None
            if agy is not None and hasattr(agy, "adjust_t3_task"):
                try:
                    instruction_for_plan = (
                        f"新建独立会话。{cleaned_note}" if force_new else (cleaned_note or "请结合飞书对话上下文，选择最贴合主题的已有 T3 会话续接；若无明确同主题会话则选择对应应用新建会话，并编写清晰的排查/处理指令。")
                    )
                    planned = agy.adjust_t3_task(
                        peer_name=draft.peer_name,
                        messages=recent_ctx,
                        current_t3_task=t3_task,
                        user_instruction=instruction_for_plan,
                        current_prompt=override_prompt,
                        chat_type=draft.chat_type,
                        chat_name=draft.chat_name,
                        recent_t3_threads=candidate_threads,
                    )
                    if isinstance(planned, dict) and planned.get("should_submit"):
                        planned_task = dict(planned)
                        if force_new:
                            planned_task["action"] = "new"
                            planned_task["target_thread_id"] = ""
                            planned_task["target_thread_title"] = ""
                            planned_task["target_thread_link"] = ""
                except Exception as exc:
                    logger.warning("Fast AI routing for manual T3 handoff failed (draft #%d): %s", draft.id, exc)

            if planned_task is not None:
                t3_task = planned_task
                if planned_task.get("action") == "continue" and planned_task.get("target_thread_id"):
                    target_thread_id = str(planned_task.get("target_thread_id") or "").strip()
                    target_thread_link = str(planned_task.get("target_thread_link") or "").strip()
                app_id = str(planned_task.get("app_id") or "").strip()
                app_cfg = owned_apps.get(app_id)
                project = (app_cfg.t3_project if app_cfg else "") or str(planned_task.get("t3_project") or "").strip()
            else:
                inferred_app, inferred_tid, inferred_link = self._infer_manual_t3_target(
                    draft,
                    cleaned_note,
                    owned_apps_list,
                    force_new=force_new,
                    recent_threads=candidate_threads,
                    context_messages=recent_ctx,
                )
                if inferred_tid:
                    target_thread_id = inferred_tid
                    target_thread_link = inferred_link
                elif inferred_app is not None:
                    app_cfg = inferred_app
                    app_id = inferred_app.id
                    project = inferred_app.t3_project

        if not target_thread_id and not project:
            return T3SubmitOutcome(
                ok=False,
                status="error",
                message="该草稿未关联目标 T3 Code 项目（请先在 owned_apps.toml 配置负责应用，或指定 --project / --thread）",
            )

        scene = (
            f"飞书群聊「{draft.chat_name}」中 {draft.peer_name} @我"
            if draft.chat_type == "group" and draft.chat_name
            else f"飞书私聊（{draft.peer_name}）"
        )
        title = str(t3_task.get("title") or draft.topic_summary or f"处理 {draft.peer_name} 的需求").strip()
        base_prompt = override_prompt.strip() or str(t3_task.get("prompt") or "").strip()
        if not base_prompt:
            peer_lines = [
                f"- [{str(m.get('create_time') or '')[-5:]}] {str(m.get('content') or '').strip()}"
                for m in (draft.source_messages or [])[-6:]
                if str(m.get("content") or "").strip()
            ]
            peer_block = "\n".join(peer_lines) if peer_lines else (draft.summary or draft.topic_summary)
            base_prompt = (
                f"来自{scene}的需求/问题（草稿 #{draft.id}）：\n"
                f"主题：{draft.topic_summary or '-'}\n"
                f"对方原始消息：\n{peer_block}\n\n"
                f"请结合下方用户指令先核实相关代码/配置/日志，给出排查结论与处理方案。"
            )

        is_active_supplement = bool(
            target_thread_id
            and self.db.has_active_watch_for_thread(draft.chat_id, target_thread_id, exclude_draft_id=draft.id)
        )
        if is_active_supplement:
            header_tag = "【飞书增量补充线索（请直接合并进当前排查，无需重头重复已查部分）】"
        elif target_thread_id:
            header_tag = "【飞书后续补充要求】"
        else:
            header_tag = "【任务来源】"
        prompt_parts = [
            f"{header_tag}{scene}（消息时间：{draft.source_last_msg_time}，草稿 #{draft.id}）",
        ]
        if draft.chat_app_link:
            prompt_parts.append(f"【飞书原会话】{draft.chat_app_link}")
        prompt_parts.append("")
        prompt_parts.append(base_prompt)
        if cleaned_note:
            prompt_parts.extend(["", f"【用户确认提交时的补充要求】\n{cleaned_note}"])
        full_prompt = "\n".join(prompt_parts)

        baseline_run_count = 0
        baseline_run_id = ""
        if target_thread_id and hasattr(self.t3, "show_thread"):
            try:
                snap = self.t3.show_thread(target_thread_id, messages=1)
                baseline_run_count = snap.run_count
                baseline_run_id = snap.latest_run_id
            except Exception as exc:
                logger.debug("Snapshot before continuing T3 thread %s failed: %s", target_thread_id, exc)

        try:
            if target_thread_id:
                res = self.t3.send_to_thread(
                    thread_id=target_thread_id,
                    prompt=full_prompt,
                    link=target_thread_link,
                )
            else:
                res = self.t3.start_thread(
                    project=project,
                    title=title,
                    prompt=full_prompt,
                    provider=app_cfg.provider if app_cfg else "",
                    model=app_cfg.model if app_cfg else "",
                    worktree=app_cfg.worktree if app_cfg else "",
                )
        except T3ClientError as exc:
            err = f"提交 T3 Code 失败：{exc}"
            self.db.mark_t3_status(draft.id, "error", err)
            return T3SubmitOutcome(ok=False, status="error", message=err)

        self.db.mark_t3_submitted(
            draft.id,
            thread_id=res.thread_id,
            thread_link=res.link,
            baseline_run_count=baseline_run_count,
            baseline_run_id=baseline_run_id,
            submitted_run_id=getattr(res, "run_id", "") or "",
            watch=True,
        )
        meta_updates: dict[str, Any] = {}
        if app_cfg is not None:
            meta_updates.update(
                {
                    "should_submit": True,
                    "action": "continue" if target_thread_id else "new",
                    "app_id": app_cfg.id,
                    "app_name": app_cfg.name,
                    "t3_project": app_cfg.t3_project,
                }
            )
        if override_prompt.strip():
            meta_updates["prompt"] = override_prompt.strip()
        if meta_updates:
            self.db.merge_t3_task_meta(draft.id, meta_updates)
        # Coalesce any earlier active watch on this same (chat_id, thread_id) so only ONE unified
        # conclusion card is generated once the latest queued turn finishes.
        coalesced = self.db.coalesce_watched_t3_drafts(
            draft.chat_id,
            res.thread_id,
            keep_draft_id=draft.id,
        )
        if coalesced["merged_ids"]:
            self.db.merge_t3_task_meta(
                draft.id,
                {
                    "first_submitted_run_id": coalesced["earliest_run_id"],
                    "merged_from_draft_ids": coalesced["merged_ids"],
                    "interim_sent_msg_id": coalesced["interim_sent_msg_id"],
                    "interim_reply_text": coalesced["interim_reply_text"],
                },
            )
        updated = self.db.get_draft(draft.id) or draft
        action_label = "已续接本地 T3 Code 会话" if res.reused else "已新建本地 T3 Code 会话"
        if refresh_card:
            if updated.status == "pending":
                self.refresh_pending_card(updated, update_token=update_token)
            else:
                self.update_approval_card(
                    updated,
                    status=updated.status,
                    note=f"{action_label}（{res.thread_id}），完成后将自动总结结论并推送正式回复卡片",
                    update_token=update_token,
                )
        return T3SubmitOutcome(
            ok=True,
            status="submitted",
            message=f"{action_label}（{app_cfg.name if app_cfg else (project or res.thread_id)}）",
            thread_id=res.thread_id,
            thread_link=res.link,
            reused=res.reused,
        )

    def _console_url(self, chat_id: str) -> str:
        if not self.config.web.enabled:
            return ""
        return self.config.web.session_url(chat_id)

    def notify_pending_draft(
        self,
        draft: DraftRecord,
        *,
        allow_reuse_live_card: bool = True,
        reuse_live_card: dict[str, str] | None = None,
    ) -> bool:
        """Send (or in-place patch an active live card for the same chat) a pending approval card.

        Returns True if an existing live card for this chat was reused in-place.
        """
        mode = self.config.approval.mode
        idem = f"dmcop-card-{draft.id}-v{draft.version}"
        console_url = self._console_url(draft.chat_id)

        if allow_reuse_live_card and self.config.lark.notify_as_bot and hasattr(self.lark, "patch_card_message"):
            live = reuse_live_card or self.db.get_reusable_live_card_for_chat(
                draft.chat_id,
                exclude_draft_id=draft.id,
                max_age_minutes=self.config.web.reuse_live_card_minutes,
                max_intervening_cards=self.config.web.reuse_live_card_max_intervening,
            )
            if live and live.get("approval_message_id"):
                card = build_pending_card(
                    draft,
                    interactive_mode=mode,
                    console_url=console_url,
                    t3_enabled=self.config.t3code.enabled,
                )
                try:
                    self.lark.patch_card_message(live["approval_message_id"], card, as_bot=True)
                    self.db.set_approval_message(
                        draft.id,
                        live.get("approval_chat_id") or "",
                        live["approval_message_id"],
                    )
                    logger.info(
                        "Reused live Feishu card %s in-place for draft #%d (%s)",
                        live["approval_message_id"],
                        draft.id,
                        draft.peer_name,
                    )
                    return True
                except LarkCLIError as exc:
                    logger.warning(
                        "In-place live card patch failed for draft #%d (%s); falling back to new card: %s",
                        draft.id,
                        live["approval_message_id"],
                        exc,
                    )

        if mode == "card_callback":
            card = build_pending_card(
                draft,
                interactive_mode="card_callback",
                console_url=console_url,
                t3_enabled=self.config.t3code.enabled,
            )
            try:
                res = self.lark.send_card(
                    card,
                    user_id=self.config.user.effective_bot_open_id,
                    as_bot=True,
                    idempotency_key=idem,
                )
            except LarkCLIError as exc:
                logger.error(
                    "send_card failed for draft #%d (%s): %s; falling back to Markdown notification",
                    draft.id,
                    draft.peer_name,
                    exc,
                )
                md = build_markdown_fallback(draft)
                if console_url:
                    md += f"\n\n[打开会话控制台处理]({console_url})"
                md += "\n\n（交互卡片渲染失败，已自动降级为文本提醒；草稿可在控制台正常操作）"
                res = self.lark.send_markdown(
                    md,
                    user_id=self.config.user.effective_bot_open_id,
                    as_bot=True,
                )
                self.db.set_approval_message(
                    draft.id,
                    str(res.get("chat_id") or ""),
                    "",
                )
                return False
            self.db.set_approval_message(
                draft.id,
                str(res.get("chat_id") or ""),
                str(res.get("message_id") or ""),
            )
            return False

        approval_chat_id = self.config.approval.approval_chat_id
        if not approval_chat_id:
            logger.warning(
                "approval.approval_chat_id is empty; draft #%d saved in SQLite only.",
                draft.id,
            )
            return False

        if self.config.lark.notify_as_bot:
            card = build_pending_card(
                draft,
                interactive_mode="approval_chat",
                console_url=console_url,
                t3_enabled=self.config.t3code.enabled,
            )
            res = self.lark.send_card(
                card,
                chat_id=approval_chat_id,
                as_bot=True,
                idempotency_key=idem,
            )
        else:
            md = build_markdown_fallback(draft)
            res = self.lark.send_markdown(md, chat_id=approval_chat_id, as_bot=False)

        self.db.set_approval_message(
            draft.id,
            str(res.get("chat_id") or approval_chat_id),
            str(res.get("message_id") or ""),
        )
        return False

    def refresh_pending_card(
        self,
        draft: DraftRecord,
        *,
        update_token: str | None = None,
        rewriting_instruction: str = "",
        notice_banner: str = "",
    ) -> None:
        if not self.config.lark.notify_as_bot:
            return
        card = build_pending_card(
            draft,
            interactive_mode=self.config.approval.mode,
            rewriting_instruction=rewriting_instruction,
            notice_banner=notice_banner,
            console_url=self._console_url(draft.chat_id),
            t3_enabled=self.config.t3code.enabled,
        )
        self._apply_card_update(draft, card, update_token=update_token)

    def update_approval_card(
        self,
        draft: DraftRecord,
        *,
        status: str,
        note: str = "",
        update_token: str | None = None,
    ) -> None:
        if not self.config.lark.notify_as_bot:
            return
        card = build_resolved_card(
            draft,
            status=status,
            note=note,
            interactive_mode=self.config.approval.mode,
            console_url=self._console_url(draft.chat_id),
        )
        self._apply_card_update(draft, card, update_token=update_token)

    def _apply_card_update(
        self,
        draft: DraftRecord,
        card: dict,
        *,
        update_token: str | None = None,
    ) -> None:
        if update_token:
            try:
                self.lark.update_card_by_token(update_token, card)
                return
            except LarkCLIError as exc:
                logger.warning("update_card_by_token failed for draft #%d: %s", draft.id, exc)
        if draft.approval_message_id:
            try:
                self.lark.patch_card_message(draft.approval_message_id, card, as_bot=True)
            except LarkCLIError as exc:
                logger.warning("patch_card_message failed for draft #%d: %s", draft.id, exc)
