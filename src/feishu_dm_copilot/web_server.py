from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import logging
from pathlib import Path
import threading
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from .agy_engine import AgyEngine, AgyEngineError
from .config import AppConfig
from .db import DraftRecord, StateDB
from .kb import TeamKnowledgeBase
from .scanner import DMScanner
from .sender import DraftSender

logger = logging.getLogger(__name__)

_UI_HTML_PATH = Path(__file__).resolve().parent / "web_ui.html"
_T3_REWRITE_KEYWORDS = ("t3", "线程", "会话", "新建", "续接", "代码", "排查", "bug", "修复", "工单")


class SendPayload(BaseModel):
    text: str | None = None
    force: bool = False


class ReactPayload(BaseModel):
    emoji: str = "Get"
    force: bool = False


class IgnorePayload(BaseModel):
    note: str = "已在会话控制台忽略"


class T3Payload(BaseModel):
    extra_note: str = ""
    prompt: str = ""
    app_id: str = ""
    thread_id: str = ""
    force_new: bool = False
    also_send: bool = False
    reply_text: str | None = None


class T3AdjustPayload(BaseModel):
    instruction: str = ""
    current_prompt: str = ""


class RewritePayload(BaseModel):
    instruction: str = ""
    previous_draft: str | None = None


def _serialize_draft(draft: DraftRecord, *, is_rewriting: bool = False) -> dict[str, Any]:
    return {
        "id": draft.id,
        "chat_id": draft.chat_id,
        "chat_type": draft.chat_type,
        "chat_name": draft.chat_name,
        "peer_open_id": draft.peer_open_id,
        "peer_name": draft.peer_name,
        "chat_app_link": draft.chat_app_link,
        "source_last_msg_id": draft.source_last_msg_id,
        "source_last_msg_time": draft.source_last_msg_time,
        "source_messages": draft.source_messages,
        "topic_summary": draft.topic_summary,
        "urgency": draft.urgency,
        "confidence": draft.confidence,
        "summary": draft.summary,
        "draft_reply": draft.draft_reply,
        "alt_reply": draft.alt_reply,
        "missing_info": draft.missing_info,
        "evidence": draft.evidence,
        "version": draft.version,
        "status": draft.status,
        "sent_message_id": draft.sent_message_id,
        "sent_reply_text": draft.sent_reply_text,
        "error_message": draft.error_message,
        "t3_task": draft.t3_task,
        "t3_status": draft.t3_status,
        "t3_thread_id": draft.t3_thread_id,
        "t3_thread_link": draft.t3_thread_link,
        "t3_watch_state": draft.t3_watch_state,
        "t3_followup_draft_id": draft.t3_followup_draft_id,
        "manual_reply_msg_id": draft.manual_reply_msg_id,
        "manual_reply_text": draft.manual_reply_text,
        "manual_reply_time": draft.manual_reply_time,
        "manual_reply_is_holding": bool(draft.manual_reply_is_holding),
        "created_at": draft.created_at,
        "updated_at": draft.updated_at,
        "is_rewriting": is_rewriting,
    }


def create_web_app(
    config: AppConfig,
    db: StateDB,
    sender: DraftSender,
    agy: AgyEngine,
    *,
    scanner: DMScanner | None = None,
    kb: TeamKnowledgeBase | None = None,
) -> FastAPI:
    app = FastAPI(title="Feishu DM Copilot Console", docs_url=None, redoc_url=None)
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="web-worker")
    state_lock = threading.Lock()
    rewriting_ids: set[int] = set()
    rewrite_errors: dict[int, str] = {}
    scan_running = {"active": False}

    def _check_auth(request: Request) -> bool:
        expected = (config.web.access_token or "").strip()
        if not expected:
            return True
        client_host = request.client.host if request.client else ""
        if client_host in {"127.0.0.1", "::1"}:
            return True
        supplied = (
            request.query_params.get("token")
            or request.headers.get("X-Copilot-Token")
            or request.cookies.get("dmcop_token")
            or ""
        )
        return supplied == expected

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        if request.url.path == "/healthz":
            return await call_next(request)
        if not _check_auth(request):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        response = await call_next(request)
        token_q = request.query_params.get("token")
        if token_q and config.web.access_token and token_q == config.web.access_token:
            response.set_cookie("dmcop_token", token_q, httponly=True, samesite="lax", max_age=86400 * 30)
        return response

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        if not _UI_HTML_PATH.exists():
            return HTMLResponse("<h1>web_ui.html not found</h1>", status_code=500)
        return HTMLResponse(
            _UI_HTML_PATH.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.get("/api/overview")
    def api_overview() -> dict[str, Any]:
        now = datetime.now(config.schedule.tz)
        sessions = db.list_sessions_summary(limit=80)
        counts = {
            "all": len(sessions),
            "actionable": sum(1 for s in sessions if s["badge"] in {"t3_ready", "pending", "pending_followup", "t3_pending"}),
            "t3_active": sum(1 for s in sessions if s["badge"] in {"t3_watching", "t3_ready", "t3_pending"}),
            "done": sum(1 for s in sessions if s["badge"] not in {"t3_ready", "pending", "pending_followup", "t3_watching", "t3_pending"}),
        }
        with state_lock:
            rw_list = sorted(rewriting_ids)
            is_scanning = scan_running["active"]
        return {
            "user_name": config.user.name or "我",
            "now": now.isoformat(timespec="seconds"),
            "schedule_window": "work" if config.schedule.is_work_time(now) else "off_work",
            "last_scan_at": db.get_meta("last_scan_at") or "",
            "last_heartbeat_at": db.get_meta("last_heartbeat_at") or "",
            "last_card_ws_ready_at": db.get_meta("last_card_ws_ready_at") or "",
            "kb_docs_count": db.count_kb_docs(),
            "kb_last_sync_at": db.get_meta("kb_last_sync_at") or "",
            "watched_t3_count": len(db.list_watched_t3_drafts()),
            "counts": counts,
            "rewriting_draft_ids": rw_list,
            "scan_running": is_scanning,
        }

    @app.get("/api/sessions")
    def api_sessions(
        filter: str = Query(default="all"),
        q: str = Query(default=""),
    ) -> dict[str, Any]:
        sessions = db.list_sessions_summary(limit=80)
        if filter == "actionable":
            sessions = [s for s in sessions if s["badge"] in {"t3_ready", "pending", "pending_followup", "t3_pending"}]
        elif filter == "t3_active":
            sessions = [s for s in sessions if s["badge"] in {"t3_watching", "t3_ready", "t3_pending"}]
        elif filter == "done":
            sessions = [s for s in sessions if s["badge"] not in {"t3_ready", "pending", "pending_followup", "t3_watching", "t3_pending"}]

        q_clean = q.strip().lower()
        if q_clean:
            sessions = [
                s
                for s in sessions
                if q_clean in (s["peer_name"] or "").lower()
                or q_clean in (s["chat_name"] or "").lower()
                or q_clean in (s["topic_summary"] or "").lower()
                or q_clean in (s["draft_reply_preview"] or "").lower()
            ]
        return {"sessions": sessions}

    @app.get("/api/sessions/{chat_id}")
    def api_session_detail(chat_id: str, live_t3: bool = False) -> dict[str, Any]:
        drafts = db.list_drafts_for_chat(chat_id, limit=20)
        if not drafts:
            raise HTTPException(status_code=404, detail="Session not found")

        with state_lock:
            rw_set = set(rewriting_ids)
            rw_errs = dict(rewrite_errors)

        serialized = []
        for d in drafts:
            item = _serialize_draft(d, is_rewriting=(d.id in rw_set))
            if d.id in rw_errs:
                item["rewrite_error"] = rw_errs[d.id]
            serialized.append(item)

        latest = drafts[0]
        pending_d = next((d for d in drafts if d.status == "pending"), None)
        watching_d = next((d for d in drafts if d.t3_watch_state in ("watching", "waiting_notified")), None)
        unsub_t3 = (
            latest
            if latest.status in ("pending", "sent", "conflict_aborted")
            and latest.t3_task.get("should_submit")
            and latest.t3_status != "submitted"
            else None
        )
        focus = pending_d or watching_d or unsub_t3 or latest

        live_t3_info: dict[str, Any] | None = None
        active_tid = (
            (watching_d.t3_thread_id if watching_d else "")
            or focus.t3_thread_id
            or str(focus.t3_task.get("t3_thread_id") or "")
        )
        if live_t3 and active_tid and hasattr(sender.t3, "show_thread"):
            try:
                st = sender.t3.show_thread(active_tid, messages=4)
                last_asst = next(
                    (str(m.get("text") or "") for m in reversed(st.messages) if m.get("role") == "assistant"),
                    "",
                )
                live_t3_info = {
                    "thread_id": st.thread_id,
                    "title": st.title,
                    "link": st.link,
                    "status": st.status,
                    "run_count": st.run_count,
                    "pending_request_count": st.pending_request_count,
                    "latest_assistant_excerpt": last_asst[:1200],
                }
            except Exception as exc:
                live_t3_info = {"thread_id": active_tid, "error": str(exc)[:200]}

        audits = db.list_audit_logs_for_drafts([d.id for d in drafts], limit=15)
        owned_apps = [
            {"id": a.id, "name": a.name, "t3_project": a.t3_project}
            for a in config.load_owned_apps()
        ] if config.t3code.enabled else []
        recent_t3 = db.list_recent_t3_threads_for_chat(chat_id, limit=5) if config.t3code.enabled else []
        return {
            "chat_id": chat_id,
            "chat_type": latest.chat_type,
            "chat_name": latest.chat_name,
            "peer_name": latest.peer_name,
            "chat_app_link": latest.chat_app_link,
            "focus_draft_id": focus.id,
            "drafts": serialized,
            "live_t3": live_t3_info,
            "audit_logs": audits,
            "t3_enabled": bool(config.t3code.enabled),
            "owned_apps": owned_apps,
            "recent_t3_threads": recent_t3,
        }

    @app.post("/api/drafts/{draft_id}/send")
    def api_send_draft(draft_id: int, payload: SendPayload) -> dict[str, Any]:
        override = payload.text.strip() if payload.text is not None and payload.text.strip() else None
        out = sender.approve_and_send(draft_id, override_text=override, force=payload.force)
        return {
            "ok": out.ok,
            "status": out.status,
            "message": out.message,
            "sent_message_id": out.sent_message_id,
        }

    @app.post("/api/drafts/{draft_id}/react")
    def api_react_draft(draft_id: int, payload: ReactPayload) -> dict[str, Any]:
        out = sender.send_reaction_as_user(draft_id, payload.emoji, force=payload.force)
        return {
            "ok": out.ok,
            "status": out.status,
            "message": out.message,
            "sent_message_id": out.sent_message_id,
        }

    @app.post("/api/drafts/{draft_id}/ignore")
    def api_ignore_draft(draft_id: int, payload: IgnorePayload) -> dict[str, Any]:
        ok = sender.ignore_draft(draft_id, note=payload.note or "已在会话控制台忽略")
        if not ok:
            raise HTTPException(status_code=404, detail="Draft not found")
        return {"ok": True, "draft_id": draft_id}

    @app.post("/api/drafts/{draft_id}/t3")
    def api_submit_t3(draft_id: int, payload: T3Payload) -> dict[str, Any]:
        t3_out = sender.submit_t3_task(
            draft_id,
            extra_note=payload.extra_note,
            override_prompt=payload.prompt,
            override_app_id=payload.app_id,
            override_thread_id=payload.thread_id,
            force_new=payload.force_new,
            refresh_card=not payload.also_send,
            agy=agy,
        )
        if not t3_out.ok:
            return {
                "ok": False,
                "status": t3_out.status,
                "message": t3_out.message,
            }
        send_result = None
        if payload.also_send:
            override = payload.reply_text.strip() if payload.reply_text and payload.reply_text.strip() else None
            s_out = sender.approve_and_send(draft_id, override_text=override)
            send_result = {"ok": s_out.ok, "status": s_out.status, "message": s_out.message}
        return {
            "ok": True,
            "status": t3_out.status,
            "reused": t3_out.reused,
            "message": t3_out.message,
            "thread_id": t3_out.thread_id,
            "thread_link": t3_out.thread_link,
            "send_result": send_result,
        }

    @app.post("/api/drafts/{draft_id}/rewrite")
    def api_rewrite_draft(draft_id: int, payload: RewritePayload) -> dict[str, Any]:
        draft = db.get_draft(draft_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        if draft.status != "pending":
            return {"ok": False, "message": f"草稿当前状态为 {draft.status}，无法重写"}

        with state_lock:
            if draft_id in rewriting_ids:
                return {"ok": True, "status": "already_rewriting", "message": "该草稿正在 AI 重写中，请稍候"}
            rewriting_ids.add(draft_id)
            rewrite_errors.pop(draft_id, None)

        instruction = (payload.instruction or "").strip() or "请按我的日常口语风格重写，更自然简洁"
        prev_text = (payload.previous_draft or "").strip() or draft.draft_reply

        def _do_rewrite() -> None:
            try:
                sender.refresh_pending_card(draft, rewriting_instruction=instruction)
                recent_t3 = db.list_recent_t3_threads_for_chat(draft.chat_id, limit=5)
                need_live_t3 = bool(draft.t3_task.get("should_submit")) or any(
                    kw in instruction.lower() for kw in _T3_REWRITE_KEYWORDS
                )
                if need_live_t3 and hasattr(sender.t3, "list_recent_threads_for_owned_apps"):
                    seen_ids = {str(x.get("thread_id") or "") for x in recent_t3}
                    for item in sender.t3.list_recent_threads_for_owned_apps(per_project_limit=4, max_total=15):
                        tid = str(item.get("thread_id") or "")
                        if tid and tid not in seen_ids:
                            seen_ids.add(tid)
                            recent_t3.append(item)

                new_out = agy.rewrite_draft(
                    peer_name=draft.peer_name,
                    messages=draft.source_messages,
                    previous_draft=prev_text,
                    user_instruction=instruction,
                    conversation_id=draft.agy_conversation_id or None,
                    chat_type=draft.chat_type,
                    chat_name=draft.chat_name,
                    recent_t3_threads=recent_t3,
                )
                updated = db.update_draft_content(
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
                sender.refresh_pending_card(updated)
            except AgyEngineError as exc:
                logger.error("Web rewrite failed for draft #%d: %s", draft_id, exc)
                with state_lock:
                    rewrite_errors[draft_id] = str(exc)[:220]
                sender.refresh_pending_card(draft, notice_banner=f"AI 重写失败：{exc}")
            except Exception as exc:
                logger.exception("Unexpected error during web rewrite for draft #%d", draft_id)
                with state_lock:
                    rewrite_errors[draft_id] = str(exc)[:220]
                sender.refresh_pending_card(draft, notice_banner=f"AI 重写异常：{exc}")
            finally:
                with state_lock:
                    rewriting_ids.discard(draft_id)

        pool.submit(_do_rewrite)
        return {"ok": True, "status": "rewriting", "message": "已开始 AI 重写，稍后自动刷新"}

    @app.post("/api/drafts/{draft_id}/t3-adjust")
    def api_adjust_t3(draft_id: int, payload: T3AdjustPayload) -> dict[str, Any]:
        draft = db.get_draft(draft_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        if draft.t3_status == "submitted" and draft.t3_thread_id:
            return {"ok": False, "message": "该草稿已提交过 T3 Code，无法再调整"}
        instruction = (payload.instruction or "").strip()
        if not instruction:
            return {"ok": False, "message": "请先输入对 T3 任务的调整要求"}

        recent_t3 = db.list_recent_t3_threads_for_chat(draft.chat_id, limit=5)
        if hasattr(sender.t3, "list_recent_threads_for_owned_apps"):
            seen_ids = {str(x.get("thread_id") or "") for x in recent_t3}
            for item in sender.t3.list_recent_threads_for_owned_apps(per_project_limit=4, max_total=15):
                tid = str(item.get("thread_id") or "")
                if tid and tid not in seen_ids:
                    seen_ids.add(tid)
                    recent_t3.append(item)

        try:
            new_t3 = agy.adjust_t3_task(
                peer_name=draft.peer_name,
                messages=draft.source_messages,
                current_t3_task=draft.t3_task,
                user_instruction=instruction,
                current_prompt=payload.current_prompt,
                chat_type=draft.chat_type,
                chat_name=draft.chat_name,
                recent_t3_threads=recent_t3,
            )
            updated = db.update_draft_content(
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
            if updated.status == "pending":
                sender.refresh_pending_card(updated)
            return {"ok": True, "t3_task": updated.t3_task, "message": "已按你的要求调整 T3 任务，确认后可提交"}
        except AgyEngineError as exc:
            logger.error("Web t3-adjust failed for draft #%d: %s", draft_id, exc)
            return {"ok": False, "message": f"调整 T3 任务失败：{exc}"}

    @app.post("/api/scan-now")
    def api_scan_now() -> dict[str, Any]:
        if scanner is None:
            return {"ok": False, "message": "Scanner not attached"}
        with state_lock:
            if scan_running["active"]:
                return {"ok": True, "status": "already_running", "message": "正在扫描中"}
            scan_running["active"] = True

        def _do_scan() -> None:
            try:
                scanner.scan_once(respect_debounce=False)
            except Exception:
                logger.exception("Manual scan-now from web console failed")
            finally:
                with state_lock:
                    scan_running["active"] = False

        pool.submit(_do_scan)
        return {"ok": True, "status": "started", "message": "已触发立即扫描"}

    @app.get("/api/kb/search")
    def api_kb_search(q: str = Query(default=""), limit: int = Query(default=6, ge=1, le=20)) -> dict[str, Any]:
        if kb is None or not q.strip():
            return {"results": []}
        hits = kb.search(q.strip(), top_k=limit, allow_live_fallback=True)
        return {"results": hits}

    return app


def run_web_server(
    app: FastAPI,
    *,
    host: str,
    port: int,
    stop_event: threading.Event,
) -> None:
    import uvicorn

    uvi_cfg = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uvi_cfg)
    # Disable uvicorn's own signal handlers since CopilotDaemon manages SIGINT/SIGTERM
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    def _watch_stop() -> None:
        stop_event.wait()
        server.should_exit = True

    threading.Thread(target=_watch_stop, name="web-stop-watcher", daemon=True).start()
    logger.info("Web session console listening on http://%s:%d", host, port)
    server.run()
