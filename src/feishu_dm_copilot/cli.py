from __future__ import annotations

import argparse
from datetime import datetime
import json
import logging
from pathlib import Path
import re
import sys

from .agy_engine import AgyEngine
from .card_builder import build_pending_card
from .config import AppConfig, load_config
from .daemon import CopilotDaemon
from .db import DraftRecord, StateDB
from .kb import TeamKnowledgeBase
from .lark_client import LarkClient
from .scanner import DMScanner
from .sender import DraftSender


def _default_config_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config.toml"


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _persist_approval_chat_id(config_path: Path, chat_id: str) -> None:
    content = config_path.read_text(encoding="utf-8")
    updated, count = re.subn(
        r'(?m)^approval_chat_id\s*=\s*".*"$',
        f'approval_chat_id = "{chat_id}"',
        content,
        count=1,
    )
    if count == 0:
        updated = content + f'\napproval_chat_id = "{chat_id}"\n'
    config_path.write_text(updated, encoding="utf-8")


def cmd_scan_once(cfg: AppConfig, args: argparse.Namespace) -> int:
    db = StateDB(cfg.db_file)
    lark = LarkClient(cfg)
    agy = AgyEngine(cfg)
    sender = DraftSender(cfg, db, lark)
    scanner = DMScanner(cfg, db, lark, agy, sender)
    stats = scanner.scan_once(dry_run=args.dry_run, respect_debounce=not args.no_debounce)
    print(
        json.dumps(
            {
                "dry_run": args.dry_run,
                "candidate_chats": stats.candidate_chats,
                "candidate_group_chats": stats.candidate_group_chats,
                "drafts_created": stats.drafts_created,
                "created_draft_ids": stats.created_draft_ids,
                "skipped_replied": stats.skipped_replied,
                "skipped_debounced": stats.skipped_debounced,
                "skipped_already_handled": stats.skipped_already_handled,
                "skipped_filtered": stats.skipped_filtered,
                "skipped_no_reply_needed": stats.skipped_no_reply_needed,
                "errors": stats.errors,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if not stats.errors else 1


def cmd_run(cfg: AppConfig, _args: argparse.Namespace) -> int:
    daemon = CopilotDaemon(cfg)
    daemon.run()
    return 0


def cmd_status(cfg: AppConfig, args: argparse.Namespace) -> int:
    db = StateDB(cfg.db_file)
    now = datetime.now(cfg.schedule.tz)
    is_work = cfg.schedule.is_work_time(now)
    next_sec = cfg.schedule.next_scan_interval(now)
    drafts = db.list_drafts(status=args.status, limit=args.limit)
    out = {
        "now": now.isoformat(timespec="seconds"),
        "schedule_window": "work" if is_work else "off_work",
        "next_scan_interval_seconds": next_sec,
        "approval_mode": cfg.approval.mode,
        "approval_chat_id": cfg.approval.approval_chat_id,
        "last_scan_at": db.get_meta("last_scan_at"),
        "last_heartbeat_at": db.get_meta("last_heartbeat_at"),
        "last_card_ws_ready_at": db.get_meta("last_card_ws_ready_at"),
        "watched_t3_count": len(db.list_watched_t3_drafts()),
        "kb_docs_count": db.count_kb_docs(),
        "kb_last_sync_at": db.get_meta("kb_last_sync_at"),
        "web_console_url": cfg.web.session_url() if cfg.web.enabled else "",
        "recent_audit_logs": db.list_recent_audit_logs(limit=6),
        "drafts": [
            {
                "id": d.id,
                "chat_type": d.chat_type,
                "chat_name": d.chat_name,
                "peer_name": d.peer_name,
                "status": d.status,
                "urgency": d.urgency,
                "confidence": d.confidence,
                "topic_summary": d.topic_summary,
                "draft_reply": d.draft_reply,
                "t3_status": d.t3_status,
                "t3_app": d.t3_task.get("app_id", ""),
                "t3_thread_link": d.t3_thread_link,
                "version": d.version,
                "source_last_msg_time": d.source_last_msg_time,
                "updated_at": d.updated_at,
            }
            for d in drafts
        ],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_approve(cfg: AppConfig, args: argparse.Namespace) -> int:
    db = StateDB(cfg.db_file)
    lark = LarkClient(cfg)
    sender = DraftSender(cfg, db, lark)
    outcome = sender.approve_and_send(args.draft_id, override_text=args.text, force=args.force)
    print(json.dumps({"ok": outcome.ok, "status": outcome.status, "message": outcome.message, "sent_message_id": outcome.sent_message_id}, ensure_ascii=False, indent=2))
    return 0 if outcome.ok else 1


def cmd_ignore(cfg: AppConfig, args: argparse.Namespace) -> int:
    db = StateDB(cfg.db_file)
    lark = LarkClient(cfg)
    sender = DraftSender(cfg, db, lark)
    ok = sender.ignore_draft(args.draft_id, note="通过 CLI 忽略")
    print(json.dumps({"ok": ok, "draft_id": args.draft_id}, ensure_ascii=False))
    return 0 if ok else 1


def cmd_rewrite(cfg: AppConfig, args: argparse.Namespace) -> int:
    db = StateDB(cfg.db_file)
    lark = LarkClient(cfg)
    agy = AgyEngine(cfg)
    sender = DraftSender(cfg, db, lark)
    draft = db.get_draft(args.draft_id)
    if draft is None:
        print(f"Draft #{args.draft_id} not found", file=sys.stderr)
        return 1
    new_out = agy.rewrite_draft(
        peer_name=draft.peer_name,
        messages=draft.source_messages,
        previous_draft=draft.draft_reply,
        user_instruction=args.instruction,
        conversation_id=draft.agy_conversation_id or None,
        chat_type=draft.chat_type,
        chat_name=draft.chat_name,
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
    )
    sender.refresh_pending_card(updated)
    print(json.dumps({"id": updated.id, "version": updated.version, "draft_reply": updated.draft_reply}, ensure_ascii=False, indent=2))
    return 0


def cmd_submit_t3(cfg: AppConfig, args: argparse.Namespace) -> int:
    db = StateDB(cfg.db_file)
    lark = LarkClient(cfg)
    sender = DraftSender(cfg, db, lark)
    outcome = sender.submit_t3_task(
        args.draft_id,
        extra_note=args.note or "",
        override_project=args.project or "",
        override_thread_id=args.thread or "",
        force_new=args.new,
    )
    print(
        json.dumps(
            {
                "ok": outcome.ok,
                "status": outcome.status,
                "reused": outcome.reused,
                "message": outcome.message,
                "thread_id": outcome.thread_id,
                "thread_link": outcome.thread_link,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if outcome.ok else 1


def cmd_kb_sync(cfg: AppConfig, args: argparse.Namespace) -> int:
    db = StateDB(cfg.db_file)
    lark = LarkClient(cfg)
    kb = TeamKnowledgeBase(cfg, db, lark)
    stats = kb.sync(fetch_bodies=not args.no_bodies, max_body_fetches=args.max_bodies)
    print(
        json.dumps(
            {
                "scanned_candidates": stats.scanned_candidates,
                "kept_docs": stats.kept_docs,
                "bodies_fetched": stats.bodies_fetched,
                "wiki_nodes_indexed": stats.wiki_nodes_indexed,
                "total_kb_docs": stats.total_kb_docs,
                "errors": stats.errors,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_kb_search(cfg: AppConfig, args: argparse.Namespace) -> int:
    db = StateDB(cfg.db_file)
    lark = LarkClient(cfg)
    kb = TeamKnowledgeBase(cfg, db, lark)
    hits = kb.search(args.query, top_k=args.limit, allow_live_fallback=not args.local_only)
    print(
        json.dumps(
            [
                {
                    "title": h["title"],
                    "owner_name": h["owner_name"],
                    "updated_iso": h["updated_iso"],
                    "url": h["url"],
                    "score": h["score"],
                    "matched_terms": h["matched_terms"],
                    "snippet": (h["summary"] or h["content_excerpt"])[:180],
                }
                for h in hits
            ],
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_setup_chat(cfg: AppConfig, args: argparse.Namespace, config_path: Path) -> int:
    lark = LarkClient(cfg)
    res = lark.create_approval_group(args.name, cfg.user.effective_bot_open_id)
    chat_id = str(res.get("chat_id") or "")
    if not chat_id:
        print(f"Failed to create approval group: {res}", file=sys.stderr)
        return 1
    _persist_approval_chat_id(config_path, chat_id)
    welcome = (
        "**私聊回复审批台已就绪**\n\n"
        "后续每当检测到未回复的飞书私聊，Antigravity 会先自动分诊/调研（查文档、数据、日志），再把建议回复卡片发到这里：\n"
        "- 点 **👍 / ✅** 表情：直接以你的身份发送草稿\n"
        "- 点 **❌** 表情：忽略该条\n"
        "- **引用回复**卡片：`发` / `改：新文案` / `重写：补充要求` / `忽略`"
    )
    lark.send_markdown(welcome, chat_id=chat_id, as_bot=True)
    print(json.dumps({"ok": True, "approval_chat_id": chat_id, "config_updated": str(config_path)}, ensure_ascii=False, indent=2))
    return 0


def cmd_test_card(cfg: AppConfig, args: argparse.Namespace) -> int:
    lark = LarkClient(cfg)
    now_str = datetime.now(cfg.schedule.tz).strftime("%Y-%m-%d %H:%M")
    sample = DraftRecord(
        id=999,
        chat_id="oc_sample",
        peer_open_id="ou_sample",
        peer_name="示例同事",
        chat_app_link="https://applink.feishu.cn/client/chat/open",
        source_last_msg_id="om_sample",
        source_last_msg_time=now_str,
        source_last_msg_ts=datetime.now(cfg.schedule.tz).timestamp(),
        source_messages_json=json.dumps(
            [{"create_time": now_str, "content": "昨天部署的网关服务今天报错 502，方便帮看下原因吗？", "msg_type": "text"}],
            ensure_ascii=False,
        ),
        topic_summary="网关 502 报错排查",
        urgency="high",
        confidence="high",
        summary="查看了 nginx 与网关容器日志，定位为上游超时阈值偏低。",
        draft_reply="刚看了一下日志，502 是上游推理接口响应超过 60s 触发了 nginx 超时。我先把代理超时调宽到 180s，大约 10 分钟内验证完同步你。",
        alt_reply="刚查了日志是上游超时导致的 502，我马上调大超时参数，处理完告诉你。",
        missing_info="",
        evidence_json=json.dumps(
            [{"source": "nginx error.log", "detail": "14:21 连续出现 upstream timed out (110: Connection timed out)", "url": ""}],
            ensure_ascii=False,
        ),
        agy_conversation_id="",
        version=1,
        status="pending",
        approval_chat_id="",
        approval_message_id="",
        sent_message_id="",
        sent_reply_text="",
        error_message="",
        created_at=now_str,
        updated_at=now_str,
    )
    card = build_pending_card(sample, interactive_mode=cfg.approval.mode)
    if args.dry_run:
        print(json.dumps(card, ensure_ascii=False, indent=2))
        return 0
    if cfg.approval.mode == "card_callback":
        res = lark.send_card(card, user_id=cfg.user.effective_bot_open_id, as_bot=True)
    else:
        if not cfg.approval.approval_chat_id:
            print("approval.approval_chat_id is empty; run `setup-chat` first or use --dry-run", file=sys.stderr)
            return 1
        res = lark.send_card(card, chat_id=cfg.approval.approval_chat_id, as_bot=True)
    print(json.dumps({"ok": True, "result": res}, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="feishu-dm-copilot", description="Feishu P2P DM Antigravity Copilot")
    parser.add_argument("-c", "--config", type=Path, default=_default_config_path(), help="Path to config.toml")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan-once", help="Run a single DM scan cycle")
    p_scan.add_argument("--dry-run", action="store_true", help="Inspect & draft without saving or sending cards")
    p_scan.add_argument("--no-debounce", action="store_true", help="Do not wait for debounce window")

    sub.add_parser("run", help="Run the continuous scheduler + approval listener daemon")

    p_status = sub.add_parser("status", help="Show schedule state and recent drafts")
    p_status.add_argument("--status", choices=["pending", "sent", "ignored", "superseded", "conflict_aborted", "error"])
    p_status.add_argument("--limit", type=int, default=20)

    p_app = sub.add_parser("approve", help="Approve and send a draft as your Feishu user identity")
    p_app.add_argument("draft_id", type=int)
    p_app.add_argument("--text", help="Override reply text before sending")
    p_app.add_argument("--force", action="store_true", help="Bypass manual-reply conflict check")

    p_ign = sub.add_parser("ignore", help="Mark a pending draft as ignored")
    p_ign.add_argument("draft_id", type=int)

    p_rw = sub.add_parser("rewrite", help="Ask Antigravity to rewrite an existing draft")
    p_rw.add_argument("draft_id", type=int)
    p_rw.add_argument("instruction", help="Rewrite or extra investigation instruction")

    p_t3 = sub.add_parser("submit-t3", help="Submit a draft's proposed complex task to local WSL T3 Code")
    p_t3.add_argument("draft_id", type=int)
    p_t3.add_argument("--project", help="Override target T3 project path or id (for new thread)")
    p_t3.add_argument("--thread", help="Continue an explicit existing T3 thread id")
    p_t3.add_argument("--new", action="store_true", help="Force creating a new T3 thread instead of reusing")
    p_t3.add_argument("--note", help="Additional instruction appended to the T3 task prompt")

    p_setup = sub.add_parser("setup-chat", help="Create a private 1-person approval group and save chat_id")
    p_setup.add_argument("--name", default="私聊回复审批台", help="Group name")

    p_test = sub.add_parser("test-card", help="Render (or send) a sample Card 2.0 approval card")
    p_test.add_argument("--dry-run", action="store_true", help="Print card JSON without sending")

    p_kbsync = sub.add_parser("kb-sync", help="Sync team Feishu docs & wiki into local lightweight KB")
    p_kbsync.add_argument("--no-bodies", action="store_true", help="Only index metadata without fetching doc bodies")
    p_kbsync.add_argument("--max-bodies", type=int, default=80, help="Max new/updated doc bodies to fetch")

    p_kbsearch = sub.add_parser("kb-search", help="Search the local team KB (+ live author fallback)")
    p_kbsearch.add_argument("query", help="Question or keywords to search")
    p_kbsearch.add_argument("--limit", type=int, default=5)
    p_kbsearch.add_argument("--local-only", action="store_true", help="Do not call live Feishu fallback")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    cfg = load_config(args.config)

    if args.command == "scan-once":
        return cmd_scan_once(cfg, args)
    if args.command == "run":
        return cmd_run(cfg, args)
    if args.command == "status":
        return cmd_status(cfg, args)
    if args.command == "approve":
        return cmd_approve(cfg, args)
    if args.command == "ignore":
        return cmd_ignore(cfg, args)
    if args.command == "rewrite":
        return cmd_rewrite(cfg, args)
    if args.command == "submit-t3":
        return cmd_submit_t3(cfg, args)
    if args.command == "setup-chat":
        return cmd_setup_chat(cfg, args, args.config)
    if args.command == "test-card":
        return cmd_test_card(cfg, args)
    if args.command == "kb-sync":
        return cmd_kb_sync(cfg, args)
    if args.command == "kb-search":
        return cmd_kb_search(cfg, args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
