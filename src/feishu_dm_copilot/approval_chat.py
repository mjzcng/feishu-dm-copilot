from __future__ import annotations

from dataclasses import dataclass
import logging
import re
from typing import Any

from .agy_engine import AgyEngine, AgyEngineError
from .config import AppConfig
from .db import DraftRecord, StateDB
from .lark_client import LarkCLIError, LarkClient
from .sender import DraftSender

logger = logging.getLogger(__name__)

APPROVE_EMOJIS = {
    "THUMBSUP",
    "OK",
    "DONE",
    "JIAYI",
    "CHECKMARK",
    "YES",
    "APPLAUSE",
    "CLAP",
}
IGNORE_EMOJIS = {
    "NO",
    "CROSSMARK",
    "THUMBSDOWN",
    "FORBIDDEN",
    "DISLIKE",
}


@dataclass(slots=True)
class ParsedCommand:
    action: str  # "send" | "force_send" | "edit_send" | "rewrite" | "ignore"
    draft_id: int | None = None
    payload: str = ""


def parse_user_command(text: str) -> ParsedCommand | None:
    """Parse owner's reply command in the approval chat.

    Supported formats (either quote-replying a draft card, or prefixed with `#12 `):
    - `发` / `发送` / `ok` / `好` / `确认`
    - `强发` / `强制发送`
    - `改：新回复内容` / `修改: 新回复内容`
    - `重写：语气再委婉点` / `重做: 查一下昨天日志`
    - `忽略` / `跳过` / `算了` / `no`
    """
    raw = (text or "").strip()
    if not raw:
        return None

    draft_id: int | None = None
    m_id = re.match(r"^#(\d+)\s*(.*)$", raw, flags=re.DOTALL)
    if m_id:
        draft_id = int(m_id.group(1))
        raw = m_id.group(2).strip()

    low = raw.lower()
    if low in {"发", "发送", "确认", "确认发送", "ok", "yes", "send", "好", "好的", "可以"}:
        return ParsedCommand(action="send", draft_id=draft_id)
    if low in {"强发", "强制发送", "force"}:
        return ParsedCommand(action="force_send", draft_id=draft_id)
    if low in {"忽略", "跳过", "算了", "不用回", "不回", "取消", "no", "ignore", "skip"}:
        return ParsedCommand(action="ignore", draft_id=draft_id)
    if low in {"提交t3", "t3", "submit-t3", "提交任务"}:
        return ParsedCommand(action="submit_t3", draft_id=draft_id)

    m_t3 = re.match(r"^(?:提交t3|t3|提交任务)\s*[:：]\s*(.+)$", raw, flags=re.DOTALL | re.IGNORECASE)
    if m_t3:
        return ParsedCommand(action="submit_t3", draft_id=draft_id, payload=m_t3.group(1).strip())

    m_edit = re.match(r"^(?:改|修改|编辑|改成|edit)\s*[:：]?\s+(.+)$", raw, flags=re.DOTALL | re.IGNORECASE)
    if not m_edit:
        m_edit = re.match(r"^(?:改|修改|编辑|改成|edit)\s*[:：]\s*(.+)$", raw, flags=re.DOTALL | re.IGNORECASE)
    if m_edit:
        return ParsedCommand(action="edit_send", draft_id=draft_id, payload=m_edit.group(1).strip())

    m_rw = re.match(r"^(?:重写|重做|调整|改写|重查|rewrite)\s*[:：]?\s+(.+)$", raw, flags=re.DOTALL | re.IGNORECASE)
    if not m_rw:
        m_rw = re.match(r"^(?:重写|重做|调整|改写|重查|rewrite)\s*[:：]\s*(.+)$", raw, flags=re.DOTALL | re.IGNORECASE)
    if m_rw:
        return ParsedCommand(action="rewrite", draft_id=draft_id, payload=m_rw.group(1).strip())

    return None


def _extract_owner_reaction(msg: dict[str, Any], owner_open_id: str) -> str | None:
    """Return 'approve' or 'ignore' if the owner reacted on this draft card."""
    reactions = msg.get("reactions")
    if not isinstance(reactions, dict):
        return None

    details = reactions.get("details")
    if isinstance(details, list) and details:
        for item in details:
            if not isinstance(item, dict):
                continue
            op = item.get("operator") or {}
            op_id = str(
                op.get("operator_id")
                or op.get("id")
                or item.get("operator_id")
                or item.get("user_id")
                or ""
            )
            if op_id and op_id != owner_open_id:
                continue
            rt = item.get("reaction_type") or {}
            emoji = str(
                item.get("emoji_type")
                or (rt.get("emoji_type") if isinstance(rt, dict) else "")
                or ""
            ).upper()
            if emoji in APPROVE_EMOJIS:
                return "approve"
            if emoji in IGNORE_EMOJIS:
                return "ignore"
        return None

    # Fallback: if only `counts` map is present in the 1-person approval group
    counts = reactions.get("counts")
    if isinstance(counts, dict):
        for emoji_key, cnt in counts.items():
            if not cnt:
                continue
            up = str(emoji_key).upper()
            if up in APPROVE_EMOJIS:
                return "approve"
            if up in IGNORE_EMOJIS:
                return "ignore"
    return None


class ApprovalChatPoller:
    """Polls the user's dedicated approval group for emoji reactions and quote-reply commands."""

    def __init__(
        self,
        config: AppConfig,
        db: StateDB,
        lark: LarkClient,
        agy: AgyEngine,
        sender: DraftSender,
    ) -> None:
        self.config = config
        self.db = db
        self.lark = lark
        self.agy = agy
        self.sender = sender

    def _reply_feedback(self, text: str, *, reply_to: str | None = None) -> None:
        chat_id = self.config.approval.approval_chat_id
        if not chat_id:
            return
        try:
            self.lark.send_markdown(
                text,
                chat_id=None if reply_to else chat_id,
                reply_to_message_id=reply_to,
                as_bot=self.config.lark.notify_as_bot,
            )
        except LarkCLIError as exc:
            logger.warning("Failed to send feedback in approval chat: %s", exc)

    def _resolve_target_draft(self, msg: dict[str, Any], parsed: ParsedCommand) -> DraftRecord | None:
        if parsed.draft_id is not None:
            return self.db.get_draft(parsed.draft_id)
        parent_id = str(msg.get("parent_id") or msg.get("root_id") or "")
        if parent_id:
            found = self.db.get_draft_by_approval_message(parent_id)
            if found:
                return found
        # If there is exactly one pending draft, allow bare commands like `发` / `忽略`
        pending = self.db.list_drafts(status="pending", limit=2)
        if len(pending) == 1:
            return pending[0]
        return None

    def _handle_rewrite(self, draft: DraftRecord, instruction: str, *, reply_to: str | None = None) -> None:
        self._reply_feedback(
            f"正在调用 Antigravity 重写草稿 **#{draft.id}**（{draft.peer_name}）……",
            reply_to=reply_to,
        )
        try:
            new_out = self.agy.rewrite_draft(
                peer_name=draft.peer_name,
                messages=draft.source_messages,
                previous_draft=draft.draft_reply,
                user_instruction=instruction,
                conversation_id=draft.agy_conversation_id or None,
                chat_type=draft.chat_type,
                chat_name=draft.chat_name,
            )
        except AgyEngineError as exc:
            self._reply_feedback(f"重写草稿 **#{draft.id}** 失败：{exc}", reply_to=reply_to)
            return

        updated = self.db.update_draft_content(
            draft.id,
            summary=new_out.summary or draft.summary,
            draft_reply=new_out.draft_reply,
            alt_reply=new_out.alt_reply,
            confidence=new_out.confidence,
            missing_info=new_out.missing_info,
            evidence=new_out.evidence or draft.evidence,
            agy_conversation_id=new_out.conversation_id,
        )
        self.sender.refresh_pending_card(updated)
        self._reply_feedback(
            f"草稿 **#{updated.id}** 已更新为 **v{updated.version}**（卡片已同步刷新）：\n\n> {updated.draft_reply}",
            reply_to=reply_to,
        )

    def poll_once(self) -> int:
        chat_id = self.config.approval.approval_chat_id
        if not chat_id:
            return 0

        try:
            msgs_desc = self.lark.list_chat_messages(
                chat_id,
                page_size=30,
                order="desc",
                include_reactions=True,
            )
        except LarkCLIError as exc:
            logger.warning("Approval chat poll failed: %s", exc)
            return 0

        handled = 0
        # 1. Check emoji reactions on pending draft cards
        for m in msgs_desc:
            msg_id = str(m.get("message_id") or "")
            if not msg_id:
                continue
            draft = self.db.get_draft_by_approval_message(msg_id)
            if draft is None or draft.status != "pending":
                continue
            reaction = _extract_owner_reaction(m, self.config.user.open_id)
            if not reaction:
                continue
            event_key = f"reaction:{msg_id}:v{draft.version}:{reaction}"
            if not self.db.mark_event_processed(event_key):
                continue

            if reaction == "approve":
                outcome = self.sender.approve_and_send(draft.id)
                self._reply_feedback(
                    f"草稿 **#{draft.id}**（{draft.peer_name}）：{outcome.message}",
                    reply_to=msg_id,
                )
                handled += 1
            elif reaction == "ignore":
                self.sender.ignore_draft(draft.id, note="通过表情反应忽略")
                handled += 1

        # 2. Check owner's text commands (process oldest-first so order is natural)
        for m in reversed(msgs_desc):
            if m.get("deleted"):
                continue
            sender_id = str((m.get("sender") or {}).get("id") or "")
            if sender_id != self.config.user.open_id:
                continue
            msg_id = str(m.get("message_id") or "")
            if not msg_id:
                continue
            text = str(m.get("content") or "").strip()
            parsed = parse_user_command(text)
            if parsed is None:
                continue

            event_key = f"cmd:{msg_id}"
            if not self.db.mark_event_processed(event_key):
                continue

            draft = self._resolve_target_draft(m, parsed)
            if draft is None:
                self._reply_feedback(
                    "未定位到对应草稿，请**引用回复**目标草稿卡片，或在命令前加 `#草稿编号`（例如 `#3 发`）。",
                    reply_to=msg_id,
                )
                continue

            if parsed.action == "send":
                outcome = self.sender.approve_and_send(draft.id)
                self._reply_feedback(f"草稿 **#{draft.id}**：{outcome.message}", reply_to=msg_id)
                handled += 1
            elif parsed.action == "force_send":
                outcome = self.sender.approve_and_send(draft.id, force=True)
                self._reply_feedback(f"草稿 **#{draft.id}**（强制发送）：{outcome.message}", reply_to=msg_id)
                handled += 1
            elif parsed.action == "edit_send":
                outcome = self.sender.approve_and_send(draft.id, override_text=parsed.payload)
                self._reply_feedback(f"草稿 **#{draft.id}**（修改后发送）：{outcome.message}", reply_to=msg_id)
                handled += 1
            elif parsed.action == "ignore":
                self.sender.ignore_draft(draft.id, note="通过审批指令忽略")
                self._reply_feedback(f"已忽略草稿 **#{draft.id}**（{draft.peer_name}）。", reply_to=msg_id)
                handled += 1
            elif parsed.action == "rewrite":
                self._handle_rewrite(draft, parsed.payload, reply_to=msg_id)
                handled += 1
            elif parsed.action == "submit_t3":
                t3_out = self.sender.submit_t3_task(draft.id, extra_note=parsed.payload)
                link_part = f"\n{t3_out.thread_link}" if t3_out.thread_link else ""
                self._reply_feedback(f"草稿 **#{draft.id}**：{t3_out.message}{link_part}", reply_to=msg_id)
                handled += 1

        return handled
