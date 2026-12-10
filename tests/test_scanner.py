from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from feishu_dm_copilot.agy_engine import DraftOutput, TriageOutput
from feishu_dm_copilot.config import (
    AntigravityConfig,
    AppConfig,
    ApprovalConfig,
    FilterConfig,
    LarkConfig,
    ScheduleConfig,
    StorageConfig,
    UserConfig,
)
from feishu_dm_copilot.db import StateDB
from feishu_dm_copilot.scanner import DMScanner
from feishu_dm_copilot.sender import DraftSender


class FakeLark:
    def __init__(self, p2p_chats, search_msgs, chat_messages):
        self.p2p_chats = p2p_chats
        self.search_msgs = search_msgs
        self.chat_messages = chat_messages
        self.sent_cards = []
        self.patched_cards = []

    def list_p2p_chats(self, **_kwargs):
        return self.p2p_chats

    def search_p2p_messages(self, **_kwargs):
        return self.search_msgs

    def list_chat_messages(self, chat_id, **_kwargs):
        return self.chat_messages.get(chat_id, [])

    def send_card(self, card, **kwargs):
        self.sent_cards.append((card, kwargs))
        return {"chat_id": kwargs.get("chat_id") or "oc_app", "message_id": f"om_card_{len(self.sent_cards)}"}

    def patch_card_message(self, message_id, card, **_kwargs):
        self.patched_cards.append((message_id, card))


class FakeAgy:
    def __init__(self, triage_map, draft_map=None):
        self.triage_map = triage_map
        self.draft_map = draft_map or {}
        self.triage_calls = []
        self.investigate_calls = []

    def triage(self, *, peer_name, messages, **_kwargs):
        self.triage_calls.append(peer_name)
        return self.triage_map[peer_name]

    def investigate_and_draft(self, *, peer_name, messages, triage, **_kwargs):
        self.investigate_calls.append(peer_name)
        return self.draft_map[peer_name]


def _make_cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        root_dir=tmp_path,
        user=UserConfig(open_id="ou_me", name="王明"),
        lark=LarkConfig(notify_as_bot=True),
        approval=ApprovalConfig(mode="approval_chat", approval_chat_id="oc_approval"),
        schedule=ScheduleConfig(debounce_seconds=90),
        filter=FilterConfig(deny_users=["ou_blocked"], download_attachments=False),
        antigravity=AntigravityConfig(),
        storage=StorageConfig(db_path=str(tmp_path / "state.db")),
    )


def test_scanner_filters_replied_debounced_noreply_and_drafts(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    db = StateDB(cfg.db_file)
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 7, 16, 0, 0, tzinfo=tz)
    t_old = (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    t_fresh = (now - timedelta(seconds=20)).strftime("%Y-%m-%d %H:%M:%S")

    p2p_chats = [
        {"chat_id": "oc_replied", "name": "已回同事", "p2p_target_id": "ou_1", "chat_app_link": "https://a/1"},
        {"chat_id": "oc_debounce", "name": "刚发同事", "p2p_target_id": "ou_2", "chat_app_link": "https://a/2"},
        {"chat_id": "oc_noreply", "name": "客套同事", "p2p_target_id": "ou_3", "chat_app_link": "https://a/3"},
        {"chat_id": "oc_investigate", "name": "运维同事", "p2p_target_id": "ou_4", "chat_app_link": "https://a/4"},
        {"chat_id": "oc_blocked", "name": "生活朋友", "p2p_target_id": "ou_blocked", "chat_app_link": "https://a/5"},
    ]
    search_msgs = [
        {"chat_id": c["chat_id"], "sender": {"id": c["p2p_target_id"], "name": c["name"]}, "deleted": False}
        for c in p2p_chats
    ]
    chat_messages = {
        "oc_replied": [
            {"message_id": "om_r2", "create_time": t_old, "msg_type": "text", "content": "好的我看看", "deleted": False, "sender": {"id": "ou_me", "name": "王明", "sender_type": "user"}},
            {"message_id": "om_r1", "create_time": t_old, "msg_type": "text", "content": "在吗", "deleted": False, "sender": {"id": "ou_1", "name": "已回同事", "sender_type": "user"}},
        ],
        "oc_debounce": [
            {"message_id": "om_d1", "create_time": t_fresh, "msg_type": "text", "content": "在吗", "deleted": False, "sender": {"id": "ou_2", "name": "刚发同事", "sender_type": "user"}},
        ],
        "oc_noreply": [
            {"message_id": "om_n1", "create_time": t_old, "msg_type": "text", "content": "收到，谢谢！", "deleted": False, "sender": {"id": "ou_3", "name": "客套同事", "sender_type": "user"}},
        ],
        "oc_investigate": [
            {"message_id": "om_i2", "create_time": t_old, "msg_type": "text", "content": "报错 502 了能帮查下日志吗", "deleted": False, "sender": {"id": "ou_4", "name": "运维同事", "sender_type": "user"}},
            {"message_id": "om_i1", "create_time": t_old, "msg_type": "text", "content": "网关出问题了", "deleted": False, "sender": {"id": "ou_4", "name": "运维同事", "sender_type": "user"}},
        ],
        "oc_blocked": [
            {"message_id": "om_b1", "create_time": t_old, "msg_type": "text", "content": "晚上吃啥", "deleted": False, "sender": {"id": "ou_blocked", "name": "生活朋友", "sender_type": "user"}},
        ],
    }

    lark = FakeLark(p2p_chats, search_msgs, chat_messages)
    agy = FakeAgy(
        triage_map={
            "客套同事": TriageOutput(False, False, "low", "结束语", "纯感谢无需回复", "", []),
            "运维同事": TriageOutput(True, True, "high", "网关 502 排查", "需查日志", "", ["查网关日志"]),
        },
        draft_map={
            "运维同事": DraftOutput(
                summary="上游超时引起 502",
                draft_reply="刚查了下日志，是上游超时导致的 502，我调宽下超时参数马上验证。",
                alt_reply="",
                confidence="high",
                missing_info="",
                evidence=[{"source": "nginx.log", "detail": "upstream timed out", "url": ""}],
                conversation_id="conv_42",
            )
        },
    )
    sender = DraftSender(cfg, db, lark)
    scanner = DMScanner(cfg, db, lark, agy, sender)

    stats = scanner.scan_once(now=now)
    assert stats.skipped_replied == 1
    assert stats.skipped_debounced == 1
    assert stats.skipped_filtered == 1
    assert stats.skipped_no_reply_needed == 1
    assert stats.drafts_created == 1
    assert len(lark.sent_cards) == 1

    draft = db.get_draft(stats.created_draft_ids[0])
    assert draft is not None
    assert draft.peer_name == "运维同事"
    assert draft.agy_conversation_id == "conv_42"
    assert len(draft.source_messages) == 2

    # Second scan should not recreate duplicate drafts
    stats2 = scanner.scan_once(now=now)
    assert stats2.drafts_created == 0
    assert stats2.skipped_already_handled >= 2


def test_scanner_group_at_me_detection_and_reply_guards(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    cfg.filter.enable_group_at_me = True
    cfg.filter.include_at_all = False
    cfg.filter.deny_groups = ["屏蔽群"]
    db = StateDB(cfg.db_file)
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 8, 10, 30, 0, tzinfo=tz)
    t_old = (now - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    t_mid = (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")

    class FakeGroupLark(FakeLark):
        def __init__(self, group_chats, group_search_msgs, chat_messages):
            super().__init__([], [], chat_messages)
            self.group_chats = group_chats
            self.group_search_msgs = group_search_msgs

        def list_group_chats(self, **_kwargs):
            return self.group_chats

        def search_group_at_me_messages(self, **_kwargs):
            return self.group_search_msgs

    group_chats = [
        {"chat_id": "oc_g_unreplied", "name": "项目讨论群", "chat_app_link": "https://g/1"},
        {"chat_id": "oc_g_replied_main", "name": "已主群回复", "chat_app_link": "https://g/2"},
        {"chat_id": "oc_g_replied_thread", "name": "已话题回复", "chat_app_link": "https://g/3"},
        {"chat_id": "oc_g_at_all", "name": "全员通知群", "chat_app_link": "https://g/4"},
        {"chat_id": "oc_g_denied", "name": "屏蔽群", "chat_app_link": "https://g/5"},
    ]
    group_search_msgs = [
        {
            "chat_id": "oc_g_unreplied",
            "chat_name": "项目讨论群",
            "message_id": "om_g1",
            "deleted": False,
            "sender": {"id": "ou_tao", "name": "陈涛", "sender_type": "user"},
            "mentions": [{"id": "ou_me", "name": "王明"}],
            "message_app_link": "https://g/msg/1",
        },
        {
            "chat_id": "oc_g_replied_main",
            "chat_name": "已主群回复",
            "message_id": "om_g2",
            "deleted": False,
            "sender": {"id": "ou_tao", "name": "陈涛", "sender_type": "user"},
            "mentions": [{"id": "ou_me", "name": "王明"}],
        },
        {
            "chat_id": "oc_g_replied_thread",
            "chat_name": "已话题回复",
            "message_id": "om_g3",
            "deleted": False,
            "sender": {"id": "ou_tao", "name": "陈涛", "sender_type": "user"},
            "mentions": [{"id": "ou_me", "name": "王明"}],
        },
        {
            "chat_id": "oc_g_at_all",
            "chat_name": "全员通知群",
            "message_id": "om_g4",
            "deleted": False,
            "sender": {"id": "ou_hr", "name": "HR", "sender_type": "user"},
            "mentions": [{"id": "all", "name": "所有人"}],
        },
        {
            "chat_id": "oc_g_denied",
            "chat_name": "屏蔽群",
            "message_id": "om_g5",
            "deleted": False,
            "sender": {"id": "ou_tao", "name": "陈涛", "sender_type": "user"},
            "mentions": [{"id": "ou_me", "name": "王明"}],
        },
    ]
    chat_messages = {
        # Someone else chatted after 陈涛 @me, but I still haven't replied -> MUST trigger!
        "oc_g_unreplied": [
            {"message_id": "om_g1_other", "create_time": t_mid, "msg_type": "text", "content": "我也关注这个问题", "deleted": False, "sender": {"id": "ou_liang", "name": "黄亮", "sender_type": "user"}},
            {"message_id": "om_g1", "create_time": t_old, "msg_type": "text", "content": "@王明 帮看下网关配置", "deleted": False, "sender": {"id": "ou_tao", "name": "陈涛", "sender_type": "user"}, "mentions": [{"id": "ou_me", "name": "王明"}]},
        ],
        # I already replied in main stream after @me -> MUST skip!
        "oc_g_replied_main": [
            {"message_id": "om_g2_me", "create_time": t_mid, "msg_type": "text", "content": "已处理", "deleted": False, "sender": {"id": "ou_me", "name": "王明", "sender_type": "user"}},
            {"message_id": "om_g2", "create_time": t_old, "msg_type": "text", "content": "@王明 看下", "deleted": False, "sender": {"id": "ou_tao", "name": "陈涛", "sender_type": "user"}, "mentions": [{"id": "ou_me", "name": "王明"}]},
        ],
        # I already replied inside the thread -> MUST skip!
        "oc_g_replied_thread": [
            {
                "message_id": "om_g3",
                "create_time": t_old,
                "msg_type": "text",
                "content": "@王明 话题里看下",
                "deleted": False,
                "sender": {"id": "ou_tao", "name": "陈涛", "sender_type": "user"},
                "mentions": [{"id": "ou_me", "name": "王明"}],
                "thread_replies": [
                    {"message_id": "om_g3_tr", "deleted": False, "sender": {"id": "ou_me", "name": "王明"}}
                ],
            }
        ],
    }

    lark = FakeGroupLark(group_chats, group_search_msgs, chat_messages)
    agy = FakeAgy(
        triage_map={
            "陈涛": TriageOutput(True, False, "normal", "网关配置咨询", "群里@我提问", "好的，我马上查一下网关配置后在群里同步。", []),
        }
    )
    sender = DraftSender(cfg, db, lark)
    scanner = DMScanner(cfg, db, lark, agy, sender)

    stats = scanner.scan_once(now=now)
    # Denied group is excluded; @all group may be inspected via active-group fallback but creates no draft
    assert stats.candidate_group_chats == 4
    assert stats.skipped_replied == 2
    assert stats.drafts_created == 1

    draft = db.get_draft(stats.created_draft_ids[0])
    assert draft is not None
    assert draft.chat_type == "group"
    assert draft.chat_name == "项目讨论群"
    assert draft.peer_name == "陈涛"
    assert draft.source_last_msg_id == "om_g1"

    # Second scan must NOT duplicate
    stats2 = scanner.scan_once(now=now)
    assert stats2.drafts_created == 0
    assert stats2.skipped_already_handled == 1


def test_scanner_timeout_fallback_and_active_p2p_post_discovery(tmp_path: Path):
    from feishu_dm_copilot.agy_engine import AgyEngineError

    cfg = _make_cfg(tmp_path)
    db = StateDB(cfg.db_file)
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 8, 16, 10, 0, tzinfo=tz)
    t_recent = (now - timedelta(minutes=8)).strftime("%Y-%m-%d %H:%M:%S")

    # Simulate search_p2p_messages missing a fresh `post` message, while list_p2p_chats has it at top
    p2p_chats = [
        {
            "chat_id": "oc_post_only",
            "name": "李华",
            "p2p_target_id": "ou_lh",
            "p2p_target_type": "user",
            "chat_app_link": "https://a/zy",
        }
    ]
    chat_messages = {
        "oc_post_only": [
            {
                "message_id": "om_post_1",
                "create_time": t_recent,
                "msg_type": "post",
                "content": "排查任务 8b555a08 耗时 35.2 分钟是否因 Excel 导致",
                "deleted": False,
                "sender": {"id": "ou_lh", "name": "李华", "sender_type": "user"},
            }
        ]
    }
    lark = FakeLark(p2p_chats, search_msgs=[], chat_messages=chat_messages)

    class TimeoutAgy:
        def __init__(self):
            self.fallback_called = 0

        def triage(self, **_kwargs):
            return TriageOutput(True, True, "normal", "排查任务耗时", "需深度排查", "", ["查日志"])

        def investigate_and_draft(self, **_kwargs):
            raise AgyEngineError("print timeout after 120s")

        def fallback_draft_no_tools(self, **_kwargs):
            self.fallback_called += 1
            return DraftOutput(
                summary="排查任务耗时原因",
                draft_reply="收到，我马上拉任务查一下具体耗时原因，有结论同步你。",
                alt_reply="",
                confidence="low",
                missing_info="深度调研超时，已降级生成快速草稿",
                evidence=[],
                t3_task={"should_submit": False},
            )

    agy = TimeoutAgy()
    sender = DraftSender(cfg, db, lark)
    scanner = DMScanner(cfg, db, lark, agy, sender)

    stats = scanner.scan_once(now=now)
    assert stats.drafts_created == 1
    assert stats.errors == []
    assert agy.fallback_called == 1
    assert len(lark.sent_cards) == 1

    # Next scan must NOT retry-loop on the same message
    stats2 = scanner.scan_once(now=now)
    assert stats2.drafts_created == 0
    assert agy.fallback_called == 1


def test_scanner_stage1_direct_t3_handoff_skips_investigation(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    db = StateDB(cfg.db_file)
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 8, 16, 30, 0, tzinfo=tz)
    t_old = (now - timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M:%S")

    p2p_chats = [
        {"chat_id": "oc_bug", "name": "李华", "p2p_target_id": "ou_lh", "chat_app_link": "https://a/zy"},
    ]
    search_msgs = [
        {"chat_id": "oc_bug", "sender": {"id": "ou_lh", "name": "李华"}, "deleted": False},
    ]
    chat_messages = {
        "oc_bug": [
            {
                "message_id": "om_bug_1",
                "create_time": t_old,
                "msg_type": "text",
                "content": "backend-api 巡检任务耗时 35 分钟，帮排查下是不是 Excel 解析卡住了",
                "deleted": False,
                "sender": {"id": "ou_lh", "name": "李华", "sender_type": "user"},
            }
        ]
    }
    lark = FakeLark(p2p_chats, search_msgs, chat_messages)
    agy = FakeAgy(
        triage_map={
            "李华": TriageOutput(
                needs_reply=True,
                needs_investigation=False,
                urgency="normal",
                topic_summary="排查巡检任务耗时异常",
                reason="归属 backend-api 后端排查，直接转交 T3 Code",
                quick_draft="好的，我看一下",
                investigation_hints=[],
                conversation_id="conv_stage1_fast",
                direct_t3_handoff=True,
                t3_task={
                    "should_submit": True,
                    "action": "new",
                    "target_thread_id": "",
                    "target_thread_title": "",
                    "target_thread_link": "",
                    "app_id": "backend-api",
                    "app_name": "核心后端 API 服务",
                    "t3_project": "/workspace/backend-api",
                    "title": "排查巡检任务耗时 35 分钟原因",
                    "prompt": "排查 Excel 解析是否导致任务耗时异常。",
                    "reason": "归属 backend-api",
                },
            )
        }
    )
    sender = DraftSender(cfg, db, lark)
    scanner = DMScanner(cfg, db, lark, agy, sender)

    stats = scanner.scan_once(now=now)
    assert stats.drafts_created == 1
    assert stats.errors == []
    assert agy.triage_calls == ["李华"]
    assert agy.investigate_calls == []  # Stage 2 completely bypassed!

    draft = db.get_draft(stats.created_draft_ids[0])
    assert draft is not None
    assert draft.draft_reply == "好的，我看一下"
    assert draft.t3_task.get("should_submit") is True
    assert draft.t3_task.get("app_id") == "backend-api"


def test_scanner_parallel_processing_and_shared_t3_cache(tmp_path: Path):
    import threading
    import time

    cfg = _make_cfg(tmp_path)
    cfg.antigravity.max_concurrency = 3
    cfg.t3code.enabled = True
    db = StateDB(cfg.db_file)
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 8, 16, 40, 0, tzinfo=tz)
    t_old = (now - timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M:%S")

    peers = [("oc_p1", "ou_p1", "同事A"), ("oc_p2", "ou_p2", "同事B"), ("oc_p3", "ou_p3", "同事C")]
    p2p_chats = [
        {"chat_id": cid, "name": name, "p2p_target_id": uid, "chat_app_link": f"https://a/{cid}"}
        for cid, uid, name in peers
    ]
    search_msgs = [
        {"chat_id": cid, "sender": {"id": uid, "name": name}, "deleted": False}
        for cid, uid, name in peers
    ]
    chat_messages = {
        cid: [
            {
                "message_id": f"om_{cid}",
                "create_time": t_old,
                "msg_type": "text",
                "content": f"{name} 发来的问题",
                "deleted": False,
                "sender": {"id": uid, "name": name, "sender_type": "user"},
            }
        ]
        for cid, uid, name in peers
    }

    class ThreadSafeFakeLark(FakeLark):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._lock = threading.Lock()

        def send_card(self, card, **kwargs):
            with self._lock:
                return super().send_card(card, **kwargs)

    class CountingT3:
        def __init__(self):
            self.list_calls = 0

        def list_recent_threads_for_owned_apps(self, **_kwargs):
            self.list_calls += 1
            return [
                {
                    "thread_id": "th_recent_1",
                    "title": "已有任务",
                    "app_id": "backend-api",
                    "t3_project": "/tmp/backend-api",
                }
            ]

    class ParallelAgy:
        def __init__(self):
            self._lock = threading.Lock()
            self.active = 0
            self.peak_active = 0
            self.seen_recent_counts: list[int] = []

        def triage(self, *, peer_name, recent_t3_threads=None, **_kwargs):
            with self._lock:
                self.active += 1
                self.peak_active = max(self.peak_active, self.active)
                self.seen_recent_counts.append(len(recent_t3_threads or []))
            time.sleep(0.2)
            with self._lock:
                self.active -= 1
            return TriageOutput(
                needs_reply=True,
                needs_investigation=False,
                urgency="normal",
                topic_summary=f"{peer_name}咨询",
                reason="直接回复",
                quick_draft="好的",
                investigation_hints=[],
            )

    lark = ThreadSafeFakeLark(p2p_chats, search_msgs, chat_messages)
    t3 = CountingT3()
    agy = ParallelAgy()
    sender = DraftSender(cfg, db, lark, t3=t3)
    scanner = DMScanner(cfg, db, lark, agy, sender)

    started = time.monotonic()
    stats = scanner.scan_once(now=now)
    elapsed = time.monotonic() - started

    assert stats.drafts_created == 3
    assert stats.errors == []
    assert len(lark.sent_cards) == 3
    assert agy.peak_active >= 2  # Executed concurrently across workers
    assert elapsed < 0.55  # 3 x 0.2s would take >= 0.6s serially
    assert t3.list_calls == 1  # Live T3 threads cached once per scan
    assert agy.seen_recent_counts == [1, 1, 1]


def test_fixed_cadence_sleep_calculation():
    from feishu_dm_copilot.daemon import compute_next_sleep_seconds

    assert compute_next_sleep_seconds(120, 0.0) == 120.0
    assert compute_next_sleep_seconds(120, 45.5) == 74.5
    assert compute_next_sleep_seconds(120, 118.0) == 5.0
    assert compute_next_sleep_seconds(120, 200.0) == 5.0
    # When fresh messages are debounced, wake right after debounce window even in off-work mode
    assert compute_next_sleep_seconds(300, 6.0, has_debounced=True, debounce_seconds=30) == 35.0
    assert compute_next_sleep_seconds(60, 40.0, has_debounced=True, debounce_seconds=30) == 20.0


def test_lark_client_read_retry_and_fast_fail_on_auth_error(tmp_path: Path, monkeypatch):
    from feishu_dm_copilot.lark_client import LarkCLIError, LarkClient

    cfg = _make_cfg(tmp_path)
    client = LarkClient(cfg)
    monkeypatch.setattr("feishu_dm_copilot.lark_client.time.sleep", lambda _s: None)

    calls = {"n": 0}

    def flaky_once(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise LarkCLIError("connection reset by peer", returncode=1)
        return {"ok": True, "data": {"ok": 1}}

    monkeypatch.setattr(client, "_run_json_once", flaky_once)
    res = client._run_json(["im", "+chat-list"], identity="user", retries=2)
    assert res["ok"] is True
    assert calls["n"] == 2

    # Auth/scope errors must fail immediately without retrying
    auth_calls = {"n": 0}

    def auth_fail(*_args, **_kwargs):
        auth_calls["n"] += 1
        raise LarkCLIError("missing_scope: im:message:readonly", returncode=3)

    monkeypatch.setattr(client, "_run_json_once", auth_fail)
    try:
        client._run_json(["im", "+chat-list"], identity="user", retries=2)
        assert False, "Expected LarkCLIError"
    except LarkCLIError:
        pass
    assert auth_calls["n"] == 1


def test_copilot_sent_interim_reply_does_not_supersede_followup_or_t3_conclusion(tmp_path: Path):
    """Copilot's own sent interim reply ('我看下') must NOT supersede a pending follow-up or T3 conclusion draft."""
    cfg = _make_cfg(tmp_path)
    db = StateDB(cfg.db_file)
    now = datetime(2026, 12, 10, 9, 34, 0, tzinfo=cfg.schedule.tz)

    # 1. Earlier draft #1 was sent by copilot itself ('我看下') with sent_message_id='om_copilot_interim'
    d1 = db.create_draft(
        chat_id="oc_p2p_1",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_peer_1",
        source_last_msg_time="2026-12-10 09:25",
        source_last_msg_ts=(now - timedelta(minutes=9)).timestamp(),
        source_messages=[{"message_id": "om_peer_1", "content": "看板用量异常", "create_time": "2026-12-10 09:25"}],
        topic_summary="看板用量异常",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="我看下",
    )
    db.mark_draft_sent(d1.id, sent_message_id="om_copilot_interim", sent_reply_text="我看下")

    # 2. A newer pending follow-up draft #2 (created for peer's follow-up msg before/around the interim reply)
    d2 = db.create_draft(
        chat_id="oc_p2p_1",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_peer_2",
        source_last_msg_time="2026-12-10 09:26",
        source_last_msg_ts=(now - timedelta(minutes=8)).timestamp(),
        source_messages=[{"message_id": "om_peer_2", "content": "补充统计也对不上", "create_time": "2026-12-10 09:26"}],
        topic_summary="补充统计异常",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好，我一并查下",
    )

    # 3. And a pending T3 conclusion draft #3 created after T3 finished
    d3 = db.create_draft(
        chat_id="oc_p2p_1",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_peer_1",
        source_last_msg_time="2026-12-10 09:25",
        source_last_msg_ts=(now - timedelta(minutes=9)).timestamp(),
        source_messages=[{"message_id": "om_peer_1", "content": "看板用量异常", "create_time": "2026-12-10 09:25"}],
        topic_summary="T3结论 · 看板用量异常",
        urgency="normal",
        confidence="high",
        summary="查明原因",
        draft_reply="查了下是异步扣款状态误判，点重试就行",
        t3_task={"source": "t3_conclusion", "interim_sent_msg_id": "om_copilot_interim"},
    )

    # Latest message in Feishu chat is copilot's own interim reply ('om_copilot_interim')
    p2p_chats = [{"chat_id": "oc_p2p_1", "name": "李华", "p2p_target_id": "ou_peer", "p2p_target_type": "user"}]
    chat_messages = {
        "oc_p2p_1": [
            {
                "message_id": "om_copilot_interim",
                "msg_type": "text",
                "create_time": "2026-12-10 09:27:13+08:00",
                "sender": {"id": "ou_me", "name": "本人", "sender_type": "user"},
                "content": "我看下",
            },
            {
                "message_id": "om_peer_2",
                "msg_type": "text",
                "create_time": "2026-12-10 09:26:10+08:00",
                "sender": {"id": "ou_peer", "name": "李华", "sender_type": "user"},
                "content": "补充统计也对不上",
            },
            {
                "message_id": "om_peer_1",
                "msg_type": "text",
                "create_time": "2026-12-10 09:25:00+08:00",
                "sender": {"id": "ou_peer", "name": "李华", "sender_type": "user"},
                "content": "看板用量异常",
            },
        ]
    }

    lark = FakeLark(p2p_chats=p2p_chats, search_msgs=[], chat_messages=chat_messages)
    sender = DraftSender(cfg, db, lark)
    scanner = DMScanner(cfg, db, lark, FakeAgy({}), sender)
    stats = scanner.scan_once(now=now)

    assert stats.skipped_replied == 1
    # Neither d2 nor d3 should be superseded!
    assert db.get_draft(d2.id).status == "pending"
    assert db.get_draft(d3.id).status == "pending"

    # Clicking send on d2 (which doesn't have interim_sent_msg_id) must NOT false-trigger conflict_aborted!
    assert sender._has_manual_reply_after_draft(db.get_draft(d2.id)) is False
    assert sender._has_manual_reply_after_draft(db.get_draft(d3.id)) is False

    # Now if the user genuinely types a manual reply in Feishu AFTER d3 was created -> BOTH d2 and d3 supersede!
    future_time = (datetime.now(cfg.schedule.tz) + timedelta(minutes=2)).isoformat(timespec="seconds")
    chat_messages["oc_p2p_1"].insert(
        0,
        {
            "message_id": "om_real_manual",
            "msg_type": "text",
            "create_time": future_time,
            "sender": {"id": "ou_me", "name": "本人", "sender_type": "user"},
            "content": "我直接在飞书里自己回复了",
        },
    )
    scanner.scan_once(now=now + timedelta(minutes=3))
    assert db.get_draft(d2.id).status == "superseded"
    assert db.get_draft(d3.id).status == "superseded"
    assert "亲自回复" in (db.get_draft(d3.id).error_message or "")





