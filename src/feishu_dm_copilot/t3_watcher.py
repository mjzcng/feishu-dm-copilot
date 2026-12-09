from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging

from .agy_engine import AgyEngine
from .config import AppConfig
from .db import DraftRecord, StateDB
from .lark_client import LarkCLIError, LarkClient
from .sender import DraftSender
from .t3_client import T3Client, T3ClientError, extract_completed_conclusion

logger = logging.getLogger(__name__)


class T3ConclusionWatcher:
    """Monitors submitted T3 Code threads and generates a conclusion-based Feishu reply card upon completion."""

    def __init__(
        self,
        config: AppConfig,
        db: StateDB,
        lark: LarkClient,
        agy: AgyEngine,
        sender: DraftSender,
        t3: T3Client | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.lark = lark
        self.agy = agy
        self.sender = sender
        self.t3 = t3 or sender.t3

    def _is_expired(self, draft: DraftRecord, now_utc: datetime) -> bool:
        raw = (draft.t3_submitted_at or draft.updated_at or "").strip()
        if not raw:
            return False
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return False
        max_hours = max(1, int(self.config.t3code.watch_max_hours or 6))
        return (now_utc - dt) > timedelta(hours=max_hours)

    def _send_notice(self, markdown_text: str) -> None:
        try:
            target_chat = self.config.approval.approval_chat_id
            if target_chat and self.config.approval.mode == "approval_chat":
                self.lark.send_markdown(
                    markdown_text,
                    chat_id=target_chat,
                    as_bot=self.config.lark.notify_as_bot,
                )
            else:
                self.lark.send_markdown(
                    markdown_text,
                    user_id=self.config.user.effective_bot_open_id,
                    as_bot=True,
                )
        except LarkCLIError as exc:
            logger.warning("Failed to send T3 watcher notice: %s", exc)

    def poll_once(self, *, now_utc: datetime | None = None) -> int:
        if not self.config.t3code.enabled:
            return 0
        if not hasattr(self.t3, "show_thread"):
            return 0

        now = now_utc or datetime.now(timezone.utc)
        watched = self.db.list_watched_t3_drafts()
        if not watched:
            return 0

        generated = 0
        for draft in watched:
            if self._is_expired(draft, now):
                logger.info(
                    "T3 watch expired for draft #%d (thread=%s)",
                    draft.id,
                    draft.t3_thread_id,
                )
                self.db.update_t3_watch_state(draft.id, "expired", detail="exceeded watch_max_hours")
                continue

            try:
                state = self.t3.show_thread(draft.t3_thread_id, messages=12)
            except T3ClientError as exc:
                logger.warning("t3.show_thread failed for draft #%d (%s): %s", draft.id, draft.t3_thread_id, exc)
                continue

            phase, conclusion = extract_completed_conclusion(
                state,
                baseline_run_count=draft.t3_baseline_run_count,
                baseline_latest_run_id=draft.t3_baseline_run_id,
                submitted_run_id=draft.t3_submitted_run_id,
                collect_from_run_id=str(draft.t3_task.get("first_submitted_run_id") or ""),
            )
            t3_link = state.link or draft.t3_thread_link
            target_label = (
                f"群「{draft.chat_name}」/{draft.peer_name}"
                if draft.chat_type == "group" and draft.chat_name
                else draft.peer_name
            )

            if phase == "running":
                continue

            if phase == "waiting":
                if draft.t3_watch_state != "waiting_notified":
                    link_md = f"[打开 T3 线程处理]({t3_link})" if t3_link else f"`{draft.t3_thread_id}`"
                    self._send_notice(
                        f"**【T3 Code 等待你确认】**（{target_label} · 草稿 #{draft.id}）\n\n"
                        f"T3 线程当前正在等待你的回复或审批：{link_md}\n"
                        "你确认完成后，我会自动总结最终结论并推送正式飞书回复卡片。"
                    )
                    self.db.update_t3_watch_state(
                        draft.id,
                        "waiting_notified",
                        detail=f"status={state.status} pending_req={state.pending_request_count}",
                    )
                continue

            if phase == "failed":
                self.db.update_t3_watch_state(
                    draft.id,
                    "failed",
                    detail=f"T3 thread ended with status={state.status}",
                )
                link_md = f"[查看 T3 线程]({t3_link})" if t3_link else f"`{draft.t3_thread_id}`"
                self._send_notice(
                    f"**【T3 Code 任务中止】**（{target_label} · 草稿 #{draft.id}）\n\n"
                    f"线程状态变为 `{state.status}`，未自动生成结论回复：{link_md}"
                )
                continue

            # phase == "completed"
            latest_parent = self.db.get_draft(draft.id) or draft
            raw_interim = (
                latest_parent.sent_reply_text
                if latest_parent.status == "sent"
                else str(latest_parent.t3_task.get("interim_reply_text") or "")
            )
            if raw_interim.startswith("[表情回复:") and raw_interim.endswith("]"):
                emoji_name = raw_interim[6:-1].strip()
                interim_reply = f"给对方消息贴了一个 {emoji_name} 表情表示收到"
            else:
                interim_reply = raw_interim
            interim_sent_msg_id = (
                latest_parent.sent_message_id
                if latest_parent.status == "sent"
                else str(latest_parent.t3_task.get("interim_sent_msg_id") or "")
            )
            t3_title = (
                state.title
                or str(latest_parent.t3_task.get("target_thread_title") or "")
                or str(latest_parent.t3_task.get("title") or "")
                or latest_parent.topic_summary
            )

            logger.info(
                "T3 thread %s completed for draft #%d (%s); summarizing conclusion into follow-up draft",
                latest_parent.t3_thread_id,
                latest_parent.id,
                target_label,
            )
            draft_out = self.agy.summarize_t3_conclusion(
                peer_name=latest_parent.peer_name,
                messages=latest_parent.source_messages,
                t3_conclusion=conclusion,
                t3_title=t3_title,
                t3_link=t3_link,
                interim_reply=interim_reply,
                chat_type=latest_parent.chat_type,
                chat_name=latest_parent.chat_name,
            )

            reusable_live = self.db.get_reusable_live_card_for_chat(
                latest_parent.chat_id,
                max_age_minutes=self.config.web.reuse_live_card_minutes,
                max_intervening_cards=self.config.web.reuse_live_card_max_intervening,
            )
            reused_msg_id = (reusable_live or {}).get("approval_message_id") or ""

            # If parent draft was still pending (user chose "submit T3 first without sending interim reply"),
            # supersede old pending drafts cleanly; skip patching the card we're about to reuse in-place.
            if latest_parent.status == "pending":
                old_ids = self.db.supersede_pending_drafts_for_chat(latest_parent.chat_id)
                for oid in old_ids:
                    old = self.db.get_draft(oid)
                    if old and old.approval_message_id != reused_msg_id:
                        self.sender.update_approval_card(
                            old,
                            status="superseded",
                            note="T3 Code 分析已完成，已自动生成最终结论回复卡片",
                        )

            base_topic = (latest_parent.topic_summary or "问题排查").strip()
            topic_summary = base_topic if base_topic.startswith("T3结论") else f"T3结论 · {base_topic}"
            followup_meta = {
                "should_submit": False,
                "source": "t3_conclusion",
                "parent_draft_id": latest_parent.id,
                "interim_sent_msg_id": interim_sent_msg_id,
                "t3_thread_id": latest_parent.t3_thread_id,
                "t3_thread_link": t3_link,
                "t3_title": t3_title,
            }
            followup = self.db.create_draft(
                chat_id=latest_parent.chat_id,
                peer_open_id=latest_parent.peer_open_id,
                peer_name=latest_parent.peer_name,
                chat_app_link=latest_parent.chat_app_link,
                source_last_msg_id=latest_parent.source_last_msg_id,
                source_last_msg_time=latest_parent.source_last_msg_time,
                source_last_msg_ts=latest_parent.source_last_msg_ts,
                source_messages=latest_parent.source_messages,
                topic_summary=topic_summary,
                urgency=latest_parent.urgency,
                confidence=draft_out.confidence,
                summary=draft_out.summary or f"T3 Code（{t3_title}）已完成分析",
                draft_reply=draft_out.draft_reply,
                alt_reply=draft_out.alt_reply,
                missing_info=draft_out.missing_info,
                evidence=draft_out.evidence,
                agy_conversation_id=draft_out.conversation_id,
                chat_type=latest_parent.chat_type,
                chat_name=latest_parent.chat_name,
                t3_task=followup_meta,
            )
            self.db.update_t3_watch_state(
                latest_parent.id,
                "completed",
                followup_draft_id=followup.id,
                detail=f"followup_draft=#{followup.id}",
            )
            # First send/patch the new conclusion card (reusing the live card if close by),
            # then archive any *other* distinct parent cards so we never clobber the reused card!
            self.sender.notify_pending_draft(
                followup,
                allow_reuse_live_card=True,
                reuse_live_card=reusable_live,
            )
            refreshed_followup = self.db.get_draft(followup.id) or followup
            final_card_msg_id = refreshed_followup.approval_message_id

            if latest_parent.status == "sent" and latest_parent.approval_message_id != final_card_msg_id:
                refreshed_parent = self.db.get_draft(latest_parent.id)
                if refreshed_parent:
                    self.sender.update_approval_card(
                        refreshed_parent,
                        status="sent",
                        note=f"T3 Code 分析已完成，已推送正式回复草稿 #{followup.id}",
                    )
            for merged_id in latest_parent.t3_task.get("merged_from_draft_ids") or []:
                try:
                    mid = int(merged_id)
                except (TypeError, ValueError):
                    continue
                self.db.update_t3_watch_state(
                    mid,
                    "completed",
                    followup_draft_id=followup.id,
                    detail=f"completed_via_merged_followup=#{followup.id}",
                )
                mp = self.db.get_draft(mid)
                if mp and mp.status == "sent" and mp.approval_message_id != final_card_msg_id:
                    self.sender.update_approval_card(
                        mp,
                        status="sent",
                        note=f"T3 Code 分析已完成（已合并后续补充），已推送正式回复草稿 #{followup.id}",
                    )
            generated += 1
            logger.info(
                "T3 conclusion follow-up draft #%d created and sent for approval (parent=#%d, %s)",
                followup.id,
                latest_parent.id,
                target_label,
            )

        return generated
