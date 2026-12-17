from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import subprocess
import threading
import time
from typing import Any

from .agy_engine import AgyEngine, AgyEngineError
from .config import AppConfig
from .db import DraftRecord, StateDB
from .lark_client import LarkClient
from .sender import DraftSender

logger = logging.getLogger(__name__)

_T3_REWRITE_KEYWORDS = ("t3", "线程", "会话", "新建", "续接", "代码", "排查", "bug", "修复", "工单")


def _extract_form_field(form_val: dict[str, Any], prefix: str) -> str:
    """Read a Card 2.0 form field supporting both unversioned (`reply_text`) and versioned (`reply_text_v2`) names."""
    if prefix in form_val and form_val[prefix] is not None:
        return str(form_val[prefix]).strip()
    versioned_prefix = f"{prefix}_v"
    for key, val in form_val.items():
        if key.startswith(versioned_prefix) and val is not None:
            return str(val).strip()
    return ""


class CardCallbackListener:
    """Listens to `lark-cli event consume card.action.trigger --as bot` for Card 2.0 actions."""

    def __init__(
        self,
        config: AppConfig,
        db: StateDB,
        lark: LarkClient,
        agy: AgyEngine,
        sender: DraftSender,
        stop_event: threading.Event,
    ) -> None:
        self.config = config
        self.db = db
        self.lark = lark
        self.agy = agy
        self.sender = sender
        self.stop_event = stop_event
        self._proc: subprocess.Popen[str] | None = None
        self._rewrite_lock = threading.Lock()
        self._active_rewrites: set[int] = set()

    def stop(self) -> None:
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                pass

    def _resolve_draft(self, event: dict[str, Any], action_val: dict[str, Any]) -> DraftRecord | None:
        draft_id = action_val.get("draft_id")
        if draft_id is not None:
            try:
                return self.db.get_draft(int(draft_id))
            except (TypeError, ValueError):
                pass
        msg_id = str(event.get("message_id") or "")
        if msg_id:
            return self.db.get_draft_by_approval_message(msg_id)
        return None

    def handle_event(self, event: dict[str, Any]) -> None:
        event_id = str(event.get("event_id") or "")
        if event_id and not self.db.mark_event_processed(f"card:{event_id}"):
            return

        operator_id = str(event.get("operator_id") or "")
        allowed_operators = {self.config.user.open_id, self.config.user.effective_bot_open_id}
        if operator_id and operator_id not in allowed_operators:
            logger.warning("Ignoring card callback from unauthorized operator %s", operator_id)
            return

        action_name = str(event.get("action_name") or "")
        token = str(event.get("token") or "") or None

        action_val: dict[str, Any] = {}
        raw_val = event.get("action_value")
        if isinstance(raw_val, dict):
            action_val = raw_val
        elif isinstance(raw_val, str) and raw_val.strip():
            try:
                parsed = json.loads(raw_val)
                if isinstance(parsed, dict):
                    action_val = parsed
            except json.JSONDecodeError:
                pass

        form_val: dict[str, Any] = {}
        raw_form = event.get("form_value")
        if isinstance(raw_form, dict):
            form_val = raw_form
        elif isinstance(raw_form, str) and raw_form.strip():
            try:
                parsed = json.loads(raw_form)
                if isinstance(parsed, dict):
                    form_val = parsed
            except json.JSONDecodeError:
                pass

        draft = self._resolve_draft(event, action_val)
        if draft is None:
            # Handle safe interactive demo test card (draft_id=999 or form draft_form_999)
            if action_val.get("draft_id") == 999 or str(event.get("action_name") or "") in {"btn_send", "btn_rewrite"}:
                if token and not self.db.get_draft_by_approval_message(str(event.get("message_id") or "")):
                    from .card_builder import build_resolved_card
                    from .db import DraftRecord
                    demo = DraftRecord(
                        id=999,
                        chat_id="oc_sample",
                        peer_open_id="ou_sample",
                        peer_name="示例同事",
                        chat_app_link="",
                        source_last_msg_id="om_sample",
                        source_last_msg_time="测试卡片",
                        source_last_msg_ts=0.0,
                        source_messages_json="[]",
                        topic_summary="测试卡片回传验证",
                        urgency="normal",
                        confidence="high",
                        summary="",
                        draft_reply="",
                        alt_reply="",
                        missing_info="",
                        evidence_json="[]",
                        agy_conversation_id="",
                        version=1,
                        status="ignored",
                        approval_chat_id="",
                        approval_message_id=str(event.get("message_id") or ""),
                        sent_message_id="",
                        sent_reply_text=_extract_form_field(form_val, "reply_text"),
                        error_message="",
                        created_at="",
                        updated_at="",
                    )
                    act = action_val.get("action") or action_name or "callback"
                    note = f"长连接回调链路验证成功（触发动作：{act}；此为演练卡，未向任何人发送真实消息）。"
                    card = build_resolved_card(demo, status="sent" if act == "btn_send" else "ignored", note=note)
                    try:
                        self.lark.update_card_by_token(token, card)
                        logger.info("Handled demo test-card callback successfully (action=%s)", act)
                    except Exception as exc:
                        logger.warning("Failed to update demo test-card: %s", exc)
                    return
            logger.warning("Card callback did not match any known draft: %s", event.get("message_id"))
            return

        reply_text_input = _extract_form_field(form_val, "reply_text")
        t3_prompt_input = _extract_form_field(form_val, "t3_prompt")
        rewrite_note_input = _extract_form_field(form_val, "rewrite_note")
        logger.info(
            "Card callback received: draft=#%d status=%s action_name=%r action=%r note_len=%d",
            draft.id,
            draft.status,
            action_name,
            action_val.get("action"),
            len(rewrite_note_input),
        )

        if action_val.get("action") == "ignore":
            self.sender.ignore_draft(draft.id, note="已通过卡片按钮忽略", update_token=token)
            return

        if action_val.get("action") == "react":
            emoji = str(action_val.get("emoji") or "OK")
            self.sender.send_reaction_as_user(draft.id, emoji, update_token=token)
            return

        if action_name == "btn_send" or action_val.get("action") == "send":
            # If draft was >1000 chars and user didn't modify the truncated default_value, keep full draft_reply
            if not reply_text_input or reply_text_input == (draft.draft_reply or "")[:1000]:
                override = None
            else:
                override = reply_text_input
            self.sender.approve_and_send(draft.id, override_text=override, update_token=token)
            return

        def _effective_t3_override_prompt() -> str:
            orig_t3 = str(draft.t3_task.get("prompt") or "")
            if not t3_prompt_input or t3_prompt_input == orig_t3[:1000]:
                return ""
            return t3_prompt_input

        if action_name == "btn_t3_only" or action_val.get("action") == "submit_t3":
            outcome = self.sender.submit_t3_task(
                draft.id,
                extra_note=rewrite_note_input,
                override_prompt=_effective_t3_override_prompt(),
                update_token=token,
                refresh_card=True,
                agy=self.agy,
            )
            if not outcome.ok:
                self.sender.update_approval_card(
                    draft,
                    status="error",
                    note=outcome.message,
                    update_token=token,
                )
            return

        if action_name == "btn_t3_and_send" or action_val.get("action") == "submit_t3_and_send":
            t3_outcome = self.sender.submit_t3_task(
                draft.id,
                extra_note=rewrite_note_input,
                override_prompt=_effective_t3_override_prompt(),
                update_token=None,
                refresh_card=False,
                agy=self.agy,
            )
            if not t3_outcome.ok:
                self.sender.update_approval_card(
                    draft,
                    status="error",
                    note=f"{t3_outcome.message}（为安全起见未自动发送飞书回复）",
                    update_token=token,
                )
                return
            override = (
                None
                if (not reply_text_input or reply_text_input == (draft.draft_reply or "")[:1000])
                else reply_text_input
            )
            self.sender.approve_and_send(draft.id, override_text=override, update_token=token)
            return

        if action_name == "btn_t3_adjust" or action_val.get("action") == "adjust_t3":
            if draft.status != "pending":
                return
            instruction = rewrite_note_input or "请按对方原问题优化 T3 Code 任务说明，使目标和排查步骤更清晰"
            self.sender.refresh_pending_card(
                draft,
                update_token=token,
                rewriting_instruction=f"调整 T3 任务：{instruction}",
            )
            try:
                recent_t3 = self.db.list_recent_t3_threads_for_chat(draft.chat_id, limit=5)
                if hasattr(self.sender.t3, "list_recent_threads_for_owned_apps"):
                    seen_ids = {str(x.get("thread_id") or "") for x in recent_t3}
                    for item in self.sender.t3.list_recent_threads_for_owned_apps(per_project_limit=4, max_total=15):
                        tid = str(item.get("thread_id") or "")
                        if tid and tid not in seen_ids:
                            seen_ids.add(tid)
                            recent_t3.append(item)
                new_t3 = self.agy.adjust_t3_task(
                    peer_name=draft.peer_name,
                    messages=draft.source_messages,
                    current_t3_task=draft.t3_task,
                    user_instruction=instruction,
                    current_prompt=t3_prompt_input,
                    chat_type=draft.chat_type,
                    chat_name=draft.chat_name,
                    recent_t3_threads=recent_t3,
                )
                updated = self.db.update_draft_content(
                    draft.id,
                    summary=draft.summary,
                    draft_reply=draft.draft_reply,
                    alt_reply=draft.alt_reply,
                    confidence=draft.confidence,
                    missing_info=draft.missing_info,
                    evidence=draft.evidence,
                    agy_conversation_id=draft.agy_conversation_id,
                    t3_task=new_t3,
                )
                self.sender.refresh_pending_card(updated, notice_banner="已按指令调整 T3 任务，确认后点击下方按钮提交")
            except Exception as exc:
                logger.exception("Card T3 adjust failed for draft #%d", draft.id)
                self.sender.refresh_pending_card(draft, notice_banner=f"调整 T3 任务失败：{exc}")
            return

        if action_name == "btn_rewrite" or action_val.get("action") == "rewrite":
            if draft.status != "pending":
                logger.info("Ignoring rewrite click on non-pending draft #%d (status=%s)", draft.id, draft.status)
                return

            with self._rewrite_lock:
                if draft.id in self._active_rewrites:
                    logger.info("Draft #%d is already rewriting; ignoring duplicate click", draft.id)
                    return
                self._active_rewrites.add(draft.id)

            started_at = time.monotonic()
            try:
                instruction = rewrite_note_input or "请重新核实信息并优化措辞，更简洁自然"
                # 1. Immediately update the card (<1s) so user sees instant feedback & cannot double-submit
                self.sender.refresh_pending_card(
                    draft,
                    update_token=token,
                    rewriting_instruction=instruction,
                )

                # 2. Only spend time listing live T3 threads if this draft/instruction actually relates to T3
                recent_t3 = self.db.list_recent_t3_threads_for_chat(draft.chat_id, limit=5)
                need_live_t3 = bool(draft.t3_task.get("should_submit")) or any(
                    kw in instruction.lower() for kw in _T3_REWRITE_KEYWORDS
                )
                if need_live_t3 and hasattr(self.sender.t3, "list_recent_threads_for_owned_apps"):
                    seen_ids = {str(x.get("thread_id") or "") for x in recent_t3}
                    for item in self.sender.t3.list_recent_threads_for_owned_apps(per_project_limit=4, max_total=15):
                        tid = str(item.get("thread_id") or "")
                        if tid and tid not in seen_ids:
                            seen_ids.add(tid)
                            recent_t3.append(item)

                try:
                    new_out = self.agy.rewrite_draft(
                        peer_name=draft.peer_name,
                        messages=draft.source_messages,
                        previous_draft=reply_text_input or draft.draft_reply,
                        user_instruction=instruction,
                        conversation_id=draft.agy_conversation_id or None,
                        chat_type=draft.chat_type,
                        chat_name=draft.chat_name,
                        recent_t3_threads=recent_t3,
                    )
                except AgyEngineError as exc:
                    logger.error("Card rewrite failed for draft #%d after %.1fs: %s", draft.id, time.monotonic() - started_at, exc)
                    # Restore interactive pending card with an inline error notice instead of locking the card dead
                    self.sender.refresh_pending_card(
                        draft,
                        update_token=token,
                        notice_banner=f"AI 重写失败：{exc}（可调整补充指令后重试，或直接编辑发送）",
                    )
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
                    t3_task=new_out.t3_task,
                )
                self.sender.refresh_pending_card(updated, update_token=token)
                logger.info(
                    "Card rewrite completed for draft #%d -> v%d in %.1fs",
                    updated.id,
                    updated.version,
                    time.monotonic() - started_at,
                )
            finally:
                with self._rewrite_lock:
                    self._active_rewrites.discard(draft.id)

    def run_forever(self) -> None:
        backoff = 5
        while not self.stop_event.is_set():
            cmd = self.lark.build_event_consume_cmd("card.action.trigger")
            logger.info("Starting card callback consumer: %s", " ".join(cmd))
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,  # Keep stdin open so unbounded consume doesn't exit on EOF
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=self.lark._base_env(),
                )
                self._proc = proc
            except Exception as exc:
                logger.error("Failed to spawn lark-cli event consume: %s", exc)
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 120)
                continue

            stderr_lines: list[str] = []

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                for line in proc.stderr:
                    clean = line.rstrip()
                    stderr_lines.append(clean)
                    if "[event] ready" in clean:
                        logger.info("Card callback consumer ready: %s", clean)
                        try:
                            from datetime import datetime
                            self.db.set_meta(
                                "last_card_ws_ready_at",
                                datetime.now(self.config.schedule.tz).isoformat(timespec="seconds"),
                            )
                        except Exception:
                            pass
                    elif clean:
                        low = clean.lower()
                        if any(k in low for k in ("error", "warn", "disconnect", "closed", "fail", "reconnect", "timeout")):
                            logger.warning("[event stderr] %s", clean)
                        else:
                            logger.debug("[event stderr] %s", clean)

            t_err = threading.Thread(target=_drain_stderr, daemon=True)
            t_err.start()

            assert proc.stdout is not None

            def _safe_handle(ev: dict[str, Any]) -> None:
                try:
                    self.handle_event(ev)
                except Exception:
                    logger.exception("Unhandled error while handling card callback event")

            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="card-action") as pool:
                for line in proc.stdout:
                    if self.stop_event.is_set():
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        logger.warning("Skipping non-JSON card event line: %s", line[:200])
                        continue
                    backoff = 5
                    pool.submit(_safe_handle, event)

            rc = proc.wait()
            t_err.join(timeout=2)
            self._proc = None

            if self.stop_event.is_set():
                break

            err_tail = " | ".join(stderr_lines[-5:])
            logger.warning("Card callback consumer exited (code=%s): %s", rc, err_tail)
            if "another event bus is already connected" in err_tail:
                logger.error(
                    "Feishu app already has another WebSocket bus connected! "
                    "Use a dedicated [lark].bot_profile or switch [approval].mode = 'approval_chat'."
                )
                self.stop_event.wait(60)
            else:
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 120)
