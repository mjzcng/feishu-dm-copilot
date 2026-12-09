from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import os
import signal
import threading
import time

from .agy_engine import AgyEngine
from .approval_chat import ApprovalChatPoller
from .card_listener import CardCallbackListener
from .config import AppConfig
from .db import StateDB
from .kb import TeamKnowledgeBase
from .lark_client import LarkCLIError, LarkClient, parse_lark_time
from .scanner import DMScanner
from .sender import DraftSender
from .t3_watcher import T3ConclusionWatcher
from .web_server import create_web_app, run_web_server

logger = logging.getLogger(__name__)


def compute_next_sleep_seconds(
    target_interval: float,
    elapsed_seconds: float,
    *,
    min_sleep: float = 5.0,
    has_debounced: bool = False,
    debounce_seconds: int = 30,
) -> float:
    """Fixed-cadence sleep with quick wake-up when fresh messages were debounced."""
    base = max(min_sleep, float(target_interval) - max(0.0, float(elapsed_seconds)))
    if has_debounced:
        quick_rescan = max(10.0, float(debounce_seconds) + 5.0)
        return min(base, quick_rescan)
    return base


class CopilotDaemon:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.db = StateDB(config.db_file)
        self.lark = LarkClient(config)
        self.agy = AgyEngine(config)
        self.sender = DraftSender(config, self.db, self.lark)
        self.kb = TeamKnowledgeBase(config, self.db, self.lark)
        self.scanner = DMScanner(config, self.db, self.lark, self.agy, self.sender, kb=self.kb)
        self.t3_watcher = T3ConclusionWatcher(config, self.db, self.lark, self.agy, self.sender)
        self.stop_event = threading.Event()
        self._card_listener: CardCallbackListener | None = None
        self._last_scan_heartbeat = time.monotonic()
        self._expected_scan_interval = float(config.schedule.work_interval_seconds)
        self._consecutive_scan_failures = 0

    def check_uat_health(self) -> None:
        """Warn user proactively if lark-cli user refresh token is invalid or expiring soon."""
        tz = self.config.schedule.tz
        now = datetime.now(tz)
        last_alert = parse_lark_time(self.db.get_meta("last_uat_alert_at"), tz)
        if last_alert and (now - last_alert) < timedelta(hours=6):
            return

        try:
            status = self.lark.auth_status()
        except LarkCLIError as exc:
            logger.warning("auth_status check failed: %s", exc)
            return

        user_info = (status.get("identities") or {}).get("user") or {}
        token_status = str(user_info.get("tokenStatus") or "")
        refresh_exp = parse_lark_time(user_info.get("refreshExpiresAt"), tz)

        warn_msg = ""
        # `needs_refresh` is normal every 2h when short-lived access_token awaits automatic refresh
        # via refresh_token on the next API call; only alert on truly unusable token states.
        if token_status and token_status not in {"valid", "needs_refresh"}:
            warn_msg = f"你的 `lark-cli` 用户登录态当前为 `{token_status}`，私聊扫描和代发功能已暂停。"
        elif refresh_exp is not None:
            remaining = refresh_exp - now
            if remaining < timedelta(hours=self.config.storage.uat_warn_before_hours):
                hours_left = max(0.0, remaining.total_seconds() / 3600.0)
                warn_msg = (
                    f"你的 `lark-cli` 用户刷新令牌将在约 **{hours_left:.1f} 小时** 后过期"
                    f"（{refresh_exp.strftime('%Y-%m-%d %H:%M')}）。"
                )

        if not warn_msg:
            return

        notice = (
            f"**【Feishu DM Copilot 授权提醒】**\n\n{warn_msg}\n\n"
            "请在终端执行一次 `lark-cli auth login --domain im --domain docs` 刷新授权。"
        )
        try:
            target_chat = self.config.approval.approval_chat_id
            if target_chat and self.config.approval.mode == "approval_chat":
                self.lark.send_markdown(notice, chat_id=target_chat, as_bot=self.config.lark.notify_as_bot)
            else:
                self.lark.send_markdown(notice, user_id=self.config.user.effective_bot_open_id, as_bot=True)
            self.db.set_meta("last_uat_alert_at", now.isoformat(timespec="seconds"))
        except LarkCLIError as exc:
            logger.warning("Failed to send UAT expiry alert: %s", exc)

    def _run_approval_poller(self) -> None:
        poller = ApprovalChatPoller(self.config, self.db, self.lark, self.agy, self.sender)
        interval = max(3, self.config.approval.poll_interval_seconds)
        logger.info(
            "Approval chat poller active (chat_id=%s, interval=%ds)",
            self.config.approval.approval_chat_id or "<UNSET>",
            interval,
        )
        while not self.stop_event.is_set():
            try:
                poller.poll_once()
            except Exception:
                logger.exception("Unhandled error in approval chat poller")
            self.stop_event.wait(interval)

    def _send_system_alert(self, title: str, body: str, *, meta_key: str, cooldown_hours: int = 1) -> None:
        tz = self.config.schedule.tz
        now = datetime.now(tz)
        last_alert = parse_lark_time(self.db.get_meta(meta_key), tz)
        if last_alert and (now - last_alert) < timedelta(hours=cooldown_hours):
            return
        notice = f"**【{title}】**\n\n{body}"
        try:
            target_chat = self.config.approval.approval_chat_id
            if target_chat and self.config.approval.mode == "approval_chat":
                self.lark.send_markdown(notice, chat_id=target_chat, as_bot=self.config.lark.notify_as_bot)
            else:
                self.lark.send_markdown(notice, user_id=self.config.user.effective_bot_open_id, as_bot=True)
            self.db.set_meta(meta_key, now.isoformat(timespec="seconds"))
        except LarkCLIError as exc:
            logger.warning("Failed to send system alert (%s): %s", title, exc)

    def _run_scanner_loop(self) -> None:
        while not self.stop_event.is_set():
            cycle_started = time.monotonic()
            now = datetime.now(self.config.schedule.tz)
            mode_label = "工作时间" if self.config.schedule.is_work_time(now) else "非工作时间"
            has_debounced = False
            cycle_err = ""
            try:
                stats = self.scanner.scan_once(now=now)
                self.check_uat_health()
                elapsed = time.monotonic() - cycle_started
                has_debounced = stats.skipped_debounced > 0
                logger.info(
                    "[%s] Scan done in %.1fs: p2p=%d group_at_me=%d created=%d replied=%d no_reply=%d debounced=%d errors=%d",
                    mode_label,
                    elapsed,
                    stats.candidate_chats,
                    stats.candidate_group_chats,
                    stats.drafts_created,
                    stats.skipped_replied,
                    stats.skipped_no_reply_needed,
                    stats.skipped_debounced,
                    len(stats.errors),
                )
                if stats.errors and stats.drafts_created == 0:
                    cycle_err = "; ".join(stats.errors[:3])
                else:
                    self._consecutive_scan_failures = 0
            except Exception as exc:
                elapsed = time.monotonic() - cycle_started
                cycle_err = str(exc)[:300]
                logger.exception("Unhandled error in DM scan cycle (elapsed %.1fs)", elapsed)

            if cycle_err:
                self._consecutive_scan_failures += 1
                if self._consecutive_scan_failures >= 3:
                    self._send_system_alert(
                        "Feishu DM Copilot 连续扫描异常",
                        f"已连续 **{self._consecutive_scan_failures}** 轮扫描出错，可能导致新消息延迟推送。\n\n"
                        f"最近报错：`{cycle_err}`\n\n"
                        "可运行 `journalctl --user -u feishu-dm-copilot -n 40` 或 `feishu-dm-copilot status` 排查。",
                        meta_key="last_error_alert_at",
                        cooldown_hours=1,
                    )

            self._last_scan_heartbeat = time.monotonic()
            self.db.set_meta("last_heartbeat_at", datetime.now(self.config.schedule.tz).isoformat(timespec="seconds"))

            target_interval = self.config.schedule.next_scan_interval()
            self._expected_scan_interval = float(target_interval)
            sleep_sec = compute_next_sleep_seconds(
                target_interval,
                elapsed,
                min_sleep=5.0,
                has_debounced=has_debounced,
                debounce_seconds=self.config.schedule.debounce_seconds,
            )
            logger.info(
                "Next DM scan in %.1fs (target=%ds, elapsed=%.1fs%s, %s)",
                sleep_sec,
                target_interval,
                elapsed,
                ", debounced_quick_rescan" if has_debounced else "",
                mode_label,
            )
            self.stop_event.wait(sleep_sec)

    def _run_t3_watcher_loop(self) -> None:
        interval = max(10, int(self.config.t3code.watch_poll_seconds or 20))
        logger.info("T3 Code conclusion watcher active (interval=%ds)", interval)
        while not self.stop_event.is_set():
            try:
                generated = self.t3_watcher.poll_once()
                if generated:
                    logger.info("T3 watcher generated %d conclusion follow-up draft(s)", generated)
            except Exception:
                logger.exception("Unhandled error in T3 conclusion watcher")
            self.stop_event.wait(interval)

    def _run_kb_sync_loop(self) -> None:
        interval_hours = max(1, int(self.config.knowledge_base.sync_interval_hours or 6))
        logger.info("Team KB auto-sync active (interval=%dh)", interval_hours)
        while not self.stop_event.is_set():
            try:
                tz = self.config.schedule.tz
                now = datetime.now(tz)
                last_sync = parse_lark_time(self.db.get_meta("kb_last_sync_at"), tz)
                due = (
                    last_sync is None
                    or self.db.count_kb_docs() == 0
                    or (now - last_sync) >= timedelta(hours=interval_hours)
                )
                if due:
                    self.kb.sync(fetch_bodies=True, max_body_fetches=60)
            except Exception:
                logger.exception("Unhandled error in Team KB sync loop")
            self.stop_event.wait(1800)

    def _spawn_worker(self, name: str, target: Callable[[], None]) -> threading.Thread:
        t = threading.Thread(target=target, name=name, daemon=True)
        t.start()
        return t

    def run(self) -> None:
        def _handle_sig(signum: int, _frame: object) -> None:
            logger.info("Received signal %s, shutting down gracefully...", signum)
            self.stop_event.set()
            if self._card_listener:
                self._card_listener.stop()

        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)

        worker_targets: dict[str, Callable[[], None]] = {}
        if self.config.approval.mode == "card_callback":
            self._card_listener = CardCallbackListener(
                self.config, self.db, self.lark, self.agy, self.sender, self.stop_event
            )
            worker_targets["card-listener"] = self._card_listener.run_forever
        else:
            worker_targets["approval-poller"] = self._run_approval_poller

        worker_targets["dm-scanner"] = self._run_scanner_loop
        if self.config.t3code.enabled:
            worker_targets["t3-watcher"] = self._run_t3_watcher_loop
        if self.config.knowledge_base.enabled and (
            self.config.knowledge_base.author_open_ids or self.config.knowledge_base.wiki_space_ids
        ):
            worker_targets["kb-syncer"] = self._run_kb_sync_loop
        if self.config.web.enabled:
            web_app = create_web_app(
                self.config,
                self.db,
                self.sender,
                self.agy,
                scanner=self.scanner,
                kb=self.kb,
            )
            worker_targets["web-console"] = lambda: run_web_server(
                web_app,
                host=self.config.web.host,
                port=self.config.web.port,
                stop_event=self.stop_event,
            )

        workers: dict[str, threading.Thread] = {
            name: self._spawn_worker(name, fn) for name, fn in worker_targets.items()
        }
        self._last_scan_heartbeat = time.monotonic()

        while not self.stop_event.is_set():
            self.stop_event.wait(5.0)
            if self.stop_event.is_set():
                break

            # 1. Self-heal any worker thread that exited unexpectedly
            for name, fn in worker_targets.items():
                if not workers[name].is_alive():
                    logger.error("Worker thread %r exited unexpectedly; restarting it automatically", name)
                    workers[name] = self._spawn_worker(name, fn)

            # 2. Hung-scanner watchdog: if dm-scanner hasn't completed a cycle far past its interval,
            #    exit non-zero so systemd Restart=always brings up a clean process.
            stale_limit = max(600.0, self._expected_scan_interval + 420.0)
            stale_for = time.monotonic() - self._last_scan_heartbeat
            if stale_for > stale_limit:
                logger.critical(
                    "DM scanner watchdog triggered: no completed scan for %.0fs (limit %.0fs); exiting for systemd restart",
                    stale_for,
                    stale_limit,
                )
                self.stop_event.set()
                if self._card_listener:
                    self._card_listener.stop()
                os._exit(1)

        for t in workers.values():
            t.join(timeout=5)
        logger.info("Feishu DM Copilot stopped.")
