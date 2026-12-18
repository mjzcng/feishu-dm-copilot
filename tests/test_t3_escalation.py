from __future__ import annotations

import json
from pathlib import Path
import threading

from feishu_dm_copilot.agy_engine import AgyEngine
from feishu_dm_copilot.card_builder import build_pending_card
from feishu_dm_copilot.card_listener import CardCallbackListener
from feishu_dm_copilot.config import (
    AntigravityConfig,
    AppConfig,
    ApprovalConfig,
    FilterConfig,
    LarkConfig,
    ScheduleConfig,
    StorageConfig,
    T3CodeConfig,
    UserConfig,
)
from feishu_dm_copilot.db import StateDB
from feishu_dm_copilot.sender import DraftSender
from feishu_dm_copilot.t3_client import T3ClientError, T3LaunchResult, discover_t3_binary


class FakeLarkForT3:
    def __init__(self):
        self.sent_replies = []
        self.updated_tokens = []
        self.patched_cards = []

    def list_chat_messages(self, _chat_id, **_kwargs):
        return [{"message_id": "om_peer_1", "create_time": "2026-12-08 15:00", "deleted": False, "sender": {"id": "ou_peer"}}]

    def send_reply_as_user(self, *, chat_id, text, reply_to_message_id=None, idempotency_key=None):
        self.sent_replies.append({"chat_id": chat_id, "text": text, "reply_to": reply_to_message_id, "idem": idempotency_key})
        return {"message_id": f"om_sent_{len(self.sent_replies)}"}

    def update_card_by_token(self, token, card):
        self.updated_tokens.append((token, card))

    def patch_card_message(self, message_id, card, **_kwargs):
        self.patched_cards.append((message_id, card))


class FakeT3Client:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls = []
        self.send_calls = []

    def start_thread(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise T3ClientError("mock t3 server offline")
        return T3LaunchResult(
            thread_id="th_abc123",
            link="https://app.t3.codes/threads/env1/th_abc123",
            project_id="proj_1",
            reused=False,
        )

    def send_to_thread(self, **kwargs):
        self.send_calls.append(kwargs)
        if self.fail:
            raise T3ClientError("mock t3 server offline")
        return T3LaunchResult(
            thread_id=kwargs["thread_id"],
            link=kwargs.get("link") or f"https://app.t3.codes/threads/env1/{kwargs['thread_id']}",
            project_id="proj_1",
            reused=True,
        )


def _make_cfg_with_apps(tmp_path: Path) -> AppConfig:
    apps_file = tmp_path / "owned_apps.toml"
    apps_file.write_text(
        """
[[apps]]
id = "backend-api"
name = "核心后端 API 服务"
t3_project = "/workspace/backend-api"
description = "每日智能巡检与后端接口"
""".strip(),
        encoding="utf-8",
    )
    return AppConfig(
        root_dir=tmp_path,
        user=UserConfig(open_id="ou_me", bot_open_id="ou_bot_me", name="王明"),
        lark=LarkConfig(notify_as_bot=True),
        approval=ApprovalConfig(mode="card_callback"),
        schedule=ScheduleConfig(),
        filter=FilterConfig(),
        antigravity=AntigravityConfig(),
        storage=StorageConfig(db_path=str(tmp_path / "state.db")),
        t3code=T3CodeConfig(enabled=True, apps_file=str(apps_file)),
    )


def test_sanitize_t3_task_rejects_unowned_apps(tmp_path: Path):
    cfg = _make_cfg_with_apps(tmp_path)
    agy = AgyEngine(cfg)

    # Hallucinated / unowned app is strictly rejected
    bad = agy._sanitize_t3_task(
        {
            "should_submit": True,
            "app_id": "unknown-hr-system",
            "t3_project": "/etc/passwd",
            "title": "hack",
            "prompt": "do bad",
            "reason": "test",
        }
    )
    assert bad["should_submit"] is False

    # Valid owned app is normalized against catalog
    good = agy._sanitize_t3_task(
        {
            "should_submit": True,
            "app_id": "backend-api",
            "t3_project": "/wrong/path/overridden",
            "title": "巡检增加 4 个维度",
            "prompt": "请分析巡检模块代码",
            "reason": "归属 backend-api 生产巡检模块",
        }
    )
    assert good["should_submit"] is True
    assert good["t3_project"] == "/workspace/backend-api"
    assert good["app_name"] == "核心后端 API 服务"


def test_card_t3_buttons_and_callback_submission_flows(tmp_path: Path):
    cfg = _make_cfg_with_apps(tmp_path)
    db = StateDB(cfg.db_file)
    draft = db.create_draft(
        chat_id="oc_group_1",
        chat_type="group",
        chat_name="AI研发群",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="https://applink.feishu.cn/client/chat/open?openChatId=oc_group_1",
        source_last_msg_id="om_peer_1",
        source_last_msg_time="2026-12-08 15:00",
        source_last_msg_ts=1796713200.0,
        source_messages=[{"create_time": "2026-12-08 15:00", "content": "@王明 巡检模块补充4个维度", "msg_type": "text"}],
        topic_summary="巡检模块补充 4 个维度",
        urgency="normal",
        confidence="high",
        summary="属于 backend-api 巡检模块改造",
        draft_reply="收到，我先建个任务看下巡检模块代码，评估完给你排期。",
        t3_task={
            "should_submit": True,
            "app_id": "backend-api",
            "app_name": "核心后端 API 服务",
            "t3_project": "/workspace/backend-api",
            "title": "生产每日巡检补充 4 个维度",
            "prompt": "根据李华需求排查巡检模块代码并给出实现方案。",
            "reason": "归属 backend-api 生产巡检模块",
        },
    )
    db.set_approval_message(draft.id, "oc_bot", "om_card_1")

    # 1. Pending card shows T3 proposal and both confirmation buttons
    card = build_pending_card(draft, interactive_mode="card_callback")
    form = next(e for e in card["body"]["elements"] if e["tag"] == "form")
    btn_names: list[str] = []
    for elem in form["elements"]:
        if elem["tag"] == "button":
            btn_names.append(elem["name"])
        elif elem["tag"] == "column_set":
            for col in elem["columns"]:
                for child in col["elements"]:
                    if child["tag"] == "button":
                        btn_names.append(child["name"])
    assert btn_names == ["btn_send", "btn_rewrite", "btn_t3_only", "btn_t3_and_send", "btn_t3_adjust"]

    # 2. Clicking btn_t3_only submits to T3 WITHOUT sending Feishu reply and updates card in-place
    lark = FakeLarkForT3()
    t3 = FakeT3Client()
    sender = DraftSender(cfg, db, lark, t3=t3)
    listener = CardCallbackListener(cfg, db, lark, AgyEngine(cfg), sender, threading.Event())

    listener.handle_event(
        {
            "event_id": "ev_1",
            "operator_id": "ou_bot_me",
            "message_id": "om_card_1",
            "token": "tok_1",
            "action_name": "btn_t3_only",
            "form_value": json.dumps({"reply_text": draft.draft_reply, "rewrite_note": "先用 worktree 分支"}),
        }
    )
    assert len(t3.calls) == 1
    assert t3.calls[0]["project"] == "/workspace/backend-api"
    assert "先用 worktree 分支" in t3.calls[0]["prompt"]
    assert len(lark.sent_replies) == 0  # Only submitted T3, did not message peer
    assert len(lark.updated_tokens) == 1

    updated = db.get_draft(draft.id)
    assert updated.t3_status == "submitted"
    assert updated.t3_thread_id == "th_abc123"
    assert updated.t3_thread_link == "https://app.t3.codes/threads/env1/th_abc123"

    # Re-rendering pending card after T3 submit hides T3 buttons and keeps thread link
    card_after = build_pending_card(updated, interactive_mode="card_callback")
    card_after_str = json.dumps(card_after, ensure_ascii=False)
    assert "https://app.t3.codes/threads/env1/th_abc123" in card_after_str
    assert "btn_t3_only" not in card_after_str

    # Double-clicking T3 submit is idempotent (no duplicate T3 thread)
    out_dup = sender.submit_t3_task(draft.id)
    assert out_dup.status == "already_submitted"
    assert len(t3.calls) == 1


def test_card_t3_and_send_aborts_reply_if_t3_fails(tmp_path: Path):
    cfg = _make_cfg_with_apps(tmp_path)
    db = StateDB(cfg.db_file)
    draft = db.create_draft(
        chat_id="oc_1",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_peer_1",
        source_last_msg_time="2026-12-08 15:00",
        source_last_msg_ts=1796713200.0,
        source_messages=[],
        topic_summary="修 bug",
        urgency="high",
        confidence="high",
        summary="",
        draft_reply="收到我马上看。",
        t3_task={
            "should_submit": True,
            "app_id": "backend-api",
            "app_name": "核心后端 API 服务",
            "t3_project": "/workspace/backend-api",
            "title": "修复线上 bug",
            "prompt": "排查报错",
            "reason": "归属 backend-api",
        },
    )
    db.set_approval_message(draft.id, "oc_bot", "om_card_2")

    lark = FakeLarkForT3()
    t3_fail = FakeT3Client(fail=True)
    sender = DraftSender(cfg, db, lark, t3=t3_fail)
    listener = CardCallbackListener(cfg, db, lark, AgyEngine(cfg), sender, threading.Event())

    listener.handle_event(
        {
            "event_id": "ev_2",
            "operator_id": "ou_bot_me",
            "message_id": "om_card_2",
            "token": "tok_2",
            "action_name": "btn_t3_and_send",
            "form_value": json.dumps({"reply_text": "收到我马上看。", "rewrite_note": ""}),
        }
    )
    assert len(t3_fail.calls) == 1
    assert len(lark.sent_replies) == 0


def test_discover_local_t3_binary():
    binary = discover_t3_binary("")
    assert Path(binary).exists()


def test_t3_thread_reuse_and_force_new_override(tmp_path: Path):
    cfg = _make_cfg_with_apps(tmp_path)
    agy = AgyEngine(cfg)
    recent_threads = [
        {
            "thread_id": "th_existing_99",
            "title": "生产每日智能巡检改造",
            "link": "https://app.t3.codes/threads/env1/th_existing_99",
            "app_id": "backend-api",
            "t3_project": "/workspace/backend-api",
            "same_chat": True,
        }
    ]

    # 1. Valid continue proposal preserves authoritative thread title/link
    sanitized = agy._sanitize_t3_task(
        {
            "should_submit": True,
            "action": "continue",
            "target_thread_id": "th_existing_99",
            "target_thread_title": "旧标题",
            "target_thread_link": "",
            "app_id": "backend-api",
            "t3_project": "/workspace/backend-api",
            "title": "巡检再加 2 个指标",
            "prompt": "对方补充要求：再加内存与磁盘水位指标",
            "reason": "属于本会话刚发起的巡检改造后续要求",
        },
        recent_t3_threads=recent_threads,
    )
    assert sanitized["action"] == "continue"
    assert sanitized["target_thread_id"] == "th_existing_99"
    assert sanitized["target_thread_title"] == "生产每日智能巡检改造"
    assert sanitized["target_thread_link"] == "https://app.t3.codes/threads/env1/th_existing_99"

    # 2. Hallucinated thread_id safely downgrades to action=new
    downgraded = agy._sanitize_t3_task(
        {
            "should_submit": True,
            "action": "continue",
            "target_thread_id": "th_fake_does_not_exist",
            "app_id": "backend-api",
            "t3_project": "/workspace/backend-api",
            "title": "新任务",
            "prompt": "do it",
            "reason": "test",
        },
        recent_t3_threads=recent_threads,
    )
    assert downgraded["action"] == "new"
    assert downgraded["target_thread_id"] == ""

    # 3. Card shows continue button labels & existing thread link
    db = StateDB(cfg.db_file)
    draft = db.create_draft(
        chat_id="oc_group_1",
        chat_type="group",
        chat_name="AI研发群",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_peer_2",
        source_last_msg_time="2026-12-08 15:20",
        source_last_msg_ts=1796714400.0,
        source_messages=[],
        topic_summary="巡检补充指标",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="收到，我把这两个指标一并加进去。",
        t3_task=sanitized,
    )
    card_str = json.dumps(build_pending_card(draft, interactive_mode="card_callback"), ensure_ascii=False)
    assert "先不回，续接 T3 等结论" in card_str
    assert "先回并续接 T3" in card_str
    assert "https://app.t3.codes/threads/env1/th_existing_99" in card_str

    # 4. Submitting invokes send_to_thread (NOT start_thread)
    lark = FakeLarkForT3()
    t3 = FakeT3Client()
    sender = DraftSender(cfg, db, lark, t3=t3)
    out = sender.submit_t3_task(draft.id, extra_note="顺便补单测")
    assert out.ok is True
    assert out.reused is True
    assert len(t3.send_calls) == 1
    assert len(t3.calls) == 0
    assert t3.send_calls[0]["thread_id"] == "th_existing_99"
    assert "顺便补单测" in t3.send_calls[0]["prompt"]

    # 5. Same-chat history lookup returns this thread for subsequent messages
    prior = db.list_recent_t3_threads_for_chat("oc_group_1")
    assert len(prior) == 1
    assert prior[0]["thread_id"] == "th_existing_99"
    assert prior[0]["same_chat"] is True

    # 6. Typing "新建：..." in note forces a brand-new thread even when proposal was action=continue
    draft2 = db.create_draft(
        chat_id="oc_group_1",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_peer_3",
        source_last_msg_time="2026-12-08 15:25",
        source_last_msg_ts=1796714700.0,
        source_messages=[],
        topic_summary="另一个需求",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="收到。",
        t3_task=sanitized,
    )
    out2 = sender.submit_t3_task(draft2.id, extra_note="新建：单独开分支做")
    assert out2.ok is True
    assert out2.reused is False
    assert len(t3.calls) == 1
    assert "单独开分支做" in t3.calls[0]["prompt"]


def test_send_first_retains_t3_button_for_followup_submission(tmp_path: Path):
    cfg = _make_cfg_with_apps(tmp_path)
    db = StateDB(cfg.db_file)
    draft = db.create_draft(
        chat_id="oc_p2p_1",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="https://applink.feishu.cn/client/chat/open?openChatId=oc_p2p_1",
        source_last_msg_id="om_peer_1",
        source_last_msg_time="2026-12-08 17:10",
        source_last_msg_ts=1796721000.0,
        source_messages=[{"create_time": "2026-12-08 17:10", "content": "帮排查下中间产物 UUID 出错原因", "msg_type": "text"}],
        topic_summary="排查中间产物 UUID 出错",
        urgency="normal",
        confidence="high",
        summary="归属 backend-api 后端排查",
        draft_reply="好的，我看一下",
        t3_task={
            "should_submit": True,
            "action": "continue",
            "target_thread_id": "th_existing_88",
            "target_thread_title": "压缩模型复刻排查",
            "target_thread_link": "https://app.t3.codes/threads/env1/th_existing_88",
            "app_id": "backend-api",
            "app_name": "核心后端 API 服务",
            "t3_project": "/workspace/backend-api",
            "title": "排查中间产物 UUID 出错",
            "prompt": "排查中间产物 UUID 错位原因。",
            "reason": "归属 backend-api 近期同主题会话",
        },
    )
    db.set_approval_message(draft.id, "oc_bot", "om_card_followup")

    lark = FakeLarkForT3()
    t3 = FakeT3Client()
    sender = DraftSender(cfg, db, lark, t3=t3)
    listener = CardCallbackListener(cfg, db, lark, AgyEngine(cfg), sender, threading.Event())

    # 1. User clicks "确认以我身份发送" first
    listener.handle_event(
        {
            "event_id": "ev_send_first",
            "operator_id": "ou_bot_me",
            "message_id": "om_card_followup",
            "token": "tok_send",
            "action_name": "btn_send",
            "form_value": json.dumps({"reply_text": "好的，我看一下", "rewrite_note": ""}),
        }
    )
    assert len(lark.sent_replies) == 1
    assert len(t3.send_calls) == 0
    assert len(lark.updated_tokens) == 1

    # Card after sending MUST still retain the T3 Code proposal & submit button!
    sent_card = lark.updated_tokens[0][1]
    sent_card_str = json.dumps(sent_card, ensure_ascii=False)
    assert sent_card["header"]["template"] == "green"
    assert "待提交T3" in sent_card_str
    assert "btn_t3_only" in sent_card_str
    assert "确认续接该 T3 会话" in sent_card_str
    assert "btn_send" not in sent_card_str

    # 2. User then clicks the retained T3 button on the already-sent card
    listener.handle_event(
        {
            "event_id": "ev_t3_after_send",
            "operator_id": "ou_bot_me",
            "message_id": "om_card_followup",
            "token": "tok_t3",
            "action_name": "btn_t3_only",
            "form_value": json.dumps({"rewrite_note": "优先看任务调度层"}),
        }
    )
    assert len(t3.send_calls) == 1
    assert t3.send_calls[0]["thread_id"] == "th_existing_88"
    assert "优先看任务调度层" in t3.send_calls[0]["prompt"]
    assert len(lark.updated_tokens) == 2

    # Card after T3 submission removes the T3 form and shows the submitted T3 thread link
    final_card = lark.updated_tokens[1][1]
    final_card_str = json.dumps(final_card, ensure_ascii=False)
    assert "btn_t3_only" not in final_card_str
    assert "待提交T3" not in final_card_str
    assert "https://app.t3.codes/threads/env1/th_existing_88" in final_card_str

    # 3. Ignoring a draft should NOT retain the T3 submit button
    draft_ignored = db.create_draft(
        chat_id="oc_p2p_2",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_peer_2",
        source_last_msg_time="2026-12-08 17:12",
        source_last_msg_ts=1796721120.0,
        source_messages=[],
        topic_summary="忽略测试",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好的",
        t3_task=draft.t3_task,
    )
    db.set_approval_message(draft_ignored.id, "oc_bot", "om_card_ign")
    sender.ignore_draft(draft_ignored.id, update_token="tok_ign")
    ignored_card_str = json.dumps(lark.updated_tokens[-1][1], ensure_ascii=False)
    assert "btn_t3_only" not in ignored_card_str


def test_extract_completed_conclusion_phases():
    from feishu_dm_copilot.t3_client import T3ThreadState, extract_completed_conclusion

    # 1. Running while activeRunId present
    st_running = T3ThreadState(
        thread_id="th_1",
        title="排查任务",
        link="https://app.t3.codes/threads/e/th_1",
        status="running",
        latest_run_id="run:1",
        active_run_id="run:1",
        run_count=1,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[],
    )
    assert extract_completed_conclusion(st_running) == ("running", "")

    # 2. Stale completed state on a continued thread (no new run yet beyond baseline)
    st_stale = T3ThreadState(
        thread_id="th_1",
        title="排查任务",
        link="https://app.t3.codes/threads/e/th_1",
        status="completed",
        latest_run_id="run:5",
        active_run_id="",
        run_count=5,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[{"role": "assistant", "runId": "run:5", "text": "旧一轮结论"}],
    )
    assert extract_completed_conclusion(
        st_stale, baseline_run_count=5, baseline_latest_run_id="run:5", submitted_run_id="run:6"
    ) == ("running", "")

    # 3. Waiting for user input
    st_wait = T3ThreadState(
        thread_id="th_1",
        title="排查任务",
        link="",
        status="waiting",
        latest_run_id="run:6",
        active_run_id="run:6",
        run_count=6,
        pending_request_count=1,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[],
    )
    assert extract_completed_conclusion(st_wait, baseline_run_count=5) == ("waiting", "")

    # 4. Failed thread
    st_fail = T3ThreadState(
        thread_id="th_1",
        title="排查任务",
        link="",
        status="failed",
        latest_run_id="run:6",
        active_run_id="",
        run_count=6,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[],
    )
    assert extract_completed_conclusion(st_fail, baseline_run_count=5) == ("failed", "")

    # 5. Completed new turn extracts assistant conclusion cleanly
    st_done = T3ThreadState(
        thread_id="th_1",
        title="排查任务",
        link="https://app.t3.codes/threads/e/th_1",
        status="completed",
        latest_run_id="run:6",
        active_run_id="",
        run_count=6,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[
            {"role": "assistant", "runId": "run:5", "text": "旧一轮结论"},
            {"role": "user", "runId": "run:6", "text": "新排查要求"},
            {"role": "assistant", "runId": "run:6", "text": "查清楚了，是 Redis 连接池超时，已经调大并验证通过。"},
        ],
    )
    phase, text = extract_completed_conclusion(
        st_done, baseline_run_count=5, baseline_latest_run_id="run:5", submitted_run_id="run:6"
    )
    assert phase == "completed"
    assert "Redis 连接池超时" in text
    assert "旧一轮结论" not in text


def test_t3_watcher_end_to_end_followup_card_and_interim_conflict_guard(tmp_path: Path):
    from feishu_dm_copilot.agy_engine import DraftOutput
    from feishu_dm_copilot.t3_client import T3ThreadState
    from feishu_dm_copilot.t3_watcher import T3ConclusionWatcher

    cfg = _make_cfg_with_apps(tmp_path)
    db = StateDB(cfg.db_file)

    class WatchLark(FakeLarkForT3):
        def __init__(self):
            super().__init__()
            self.sent_cards = []
            self.sent_markdowns = []
            self.chat_history = []

        def list_chat_messages(self, _chat_id, **_kwargs):
            return self.chat_history

        def send_card(self, card, **kwargs):
            self.sent_cards.append((card, kwargs))
            return {"chat_id": "oc_bot", "message_id": f"om_card_new_{len(self.sent_cards)}"}

        def send_markdown(self, text, **kwargs):
            self.sent_markdowns.append((text, kwargs))
            return {"chat_id": "oc_bot", "message_id": f"om_md_{len(self.sent_markdowns)}"}

    class WatchT3(FakeT3Client):
        def __init__(self):
            super().__init__()
            self.states: dict[str, T3ThreadState] = {}

        def show_thread(self, thread_id: str, **_kwargs):
            return self.states[thread_id]

    class FakeConclusionAgy:
        def __init__(self):
            self.calls = []

        def summarize_t3_conclusion(self, **kwargs):
            self.calls.append(kwargs)
            return DraftOutput(
                summary="定位到是 Excel 超大 Sheet 解析缺少流式限制，已修复并上线。",
                draft_reply="查了下，是 Excel 里有个超大空行 Sheet 导致解析卡住，我已经把流式限制加上并重新跑通了，你那边现在可以再试下。",
                alt_reply="",
                confidence="high",
                missing_info="",
                evidence=[{"source": "T3 Code 结论", "detail": "已修复", "url": kwargs.get("t3_link", "")}],
            )

    lark = WatchLark()
    t3 = WatchT3()
    agy = FakeConclusionAgy()
    sender = DraftSender(cfg, db, lark, t3=t3)
    watcher = T3ConclusionWatcher(cfg, db, lark, agy, sender, t3=t3)

    # --- Case 1: "先不回对方，新建 T3 等结论" ---
    d1 = db.create_draft(
        chat_id="oc_lh",
        peer_open_id="ou_lh",
        peer_name="李华",
        chat_app_link="https://a/zy",
        source_last_msg_id="om_lh_1",
        source_last_msg_time="2026-12-08 18:00",
        source_last_msg_ts=1796724000.0,
        source_messages=[{"create_time": "2026-12-08 18:00", "content": "任务耗时 35 分钟帮看下", "msg_type": "text"}],
        topic_summary="任务耗时 35 分钟排查",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好的，我看一下",
        t3_task={
            "should_submit": True,
            "action": "new",
            "app_id": "backend-api",
            "app_name": "核心后端 API 服务",
            "t3_project": "/workspace/backend-api",
            "title": "排查 Excel 耗时",
            "prompt": "排查耗时原因",
            "reason": "归属 backend-api",
        },
    )
    db.set_approval_message(d1.id, "oc_bot", "om_card_d1")
    out = sender.submit_t3_task(d1.id, refresh_card=True)
    assert out.ok is True
    assert db.get_draft(d1.id).t3_watch_state == "watching"

    # Poll 1: T3 waiting for user input -> sends 1 reminder, does not spam on Poll 2
    t3.states[out.thread_id] = T3ThreadState(
        thread_id=out.thread_id,
        title="排查 Excel 耗时",
        link=out.thread_link,
        status="waiting",
        latest_run_id="run:1",
        active_run_id="run:1",
        run_count=1,
        pending_request_count=1,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[],
    )
    assert watcher.poll_once() == 0
    assert len(lark.sent_markdowns) == 1
    assert watcher.poll_once() == 0
    assert len(lark.sent_markdowns) == 1  # No duplicate reminder

    # Poll 3: T3 completes -> reuses the live card in-place as a turquoise T3 conclusion card (no duplicate spam)
    t3.states[out.thread_id] = T3ThreadState(
        thread_id=out.thread_id,
        title="排查 Excel 耗时",
        link=out.thread_link,
        status="completed",
        latest_run_id="run:1",
        active_run_id="",
        run_count=1,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[{"role": "assistant", "runId": "run:1", "text": "定位到 Excel 超大空行 Sheet 导致解析耗时 35 分钟，已修复。"}],
    )
    assert watcher.poll_once() == 1
    assert len(lark.sent_cards) == 1
    followup_card, _ = lark.sent_cards[-1]
    assert followup_card["header"]["template"] == "turquoise"
    assert "T3已出结论" in json.dumps(followup_card, ensure_ascii=False)
    assert db.get_draft(d1.id).status == "superseded"
    assert db.get_draft(d1.id).t3_watch_state == "completed"
    followup_id_1 = db.get_draft(d1.id).t3_followup_draft_id
    assert followup_id_1 > 0
    assert db.get_draft(followup_id_1).approval_message_id == "om_card_new_1"

    # --- Case 2: "先回一句 + 续接 T3" -> conclusion reply ignores our own interim ack, still blocks real manual reply ---
    d2 = db.create_draft(
        chat_id="oc_lf",
        peer_open_id="ou_lf",
        peer_name="林芳",
        chat_app_link="https://a/wj",
        source_last_msg_id="om_lf_1",
        source_last_msg_time="2026-12-08 18:10",
        source_last_msg_ts=1796724600.0,
        source_messages=[{"create_time": "2026-12-08 18:10", "content": "工作区报错帮看下", "msg_type": "text"}],
        topic_summary="工作区报错排查",
        urgency="high",
        confidence="high",
        summary="",
        draft_reply="好的，我看一下",
        t3_task={
            "should_submit": True,
            "action": "new",
            "app_id": "backend-api",
            "app_name": "核心后端 API 服务",
            "t3_project": "/workspace/backend-api",
            "title": "排查工作区报错",
            "prompt": "排查报错",
            "reason": "归属 backend-api",
        },
    )
    lark.chat_history = [
        {"message_id": "om_lf_1", "create_time": "2026-12-08 18:10", "deleted": False, "sender": {"id": "ou_lf"}}
    ]
    out_t3_2 = sender.submit_t3_task(d2.id, refresh_card=False)
    out_send_2 = sender.approve_and_send(d2.id)
    assert out_send_2.ok is True
    interim_id = out_send_2.sent_message_id

    # Chat history now includes our interim ack right after peer's question
    lark.chat_history = [
        {"message_id": interim_id, "create_time": "2026-12-08 18:11", "deleted": False, "sender": {"id": "ou_me"}},
        {"message_id": "om_lf_1", "create_time": "2026-12-08 18:10", "deleted": False, "sender": {"id": "ou_lf"}},
    ]
    t3.states[out_t3_2.thread_id] = T3ThreadState(
        thread_id=out_t3_2.thread_id,
        title="排查工作区报错",
        link=out_t3_2.thread_link,
        status="completed",
        latest_run_id="run:1",
        active_run_id="",
        run_count=1,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[{"role": "assistant", "runId": "run:1", "text": "工作区权限配置漏了写权限，已修复。"}],
    )
    assert watcher.poll_once() == 1
    followup_id = db.get_draft(d2.id).t3_followup_draft_id
    assert agy.calls[-1]["interim_reply"] == "好的，我看一下"

    # Sending the T3 conclusion reply MUST succeed (must NOT falsely conflict on our own interim ack!)
    res_final = sender.approve_and_send(followup_id)
    assert res_final.ok is True
    assert res_final.status == "sent"


def test_reaction_while_t3_watching_shows_waiting_state_until_conclusion(tmp_path: Path):
    from feishu_dm_copilot.agy_engine import DraftOutput
    from feishu_dm_copilot.t3_client import T3ThreadState
    from feishu_dm_copilot.t3_watcher import T3ConclusionWatcher

    cfg = _make_cfg_with_apps(tmp_path)
    db = StateDB(cfg.db_file)

    class ReactLark(FakeLarkForT3):
        def __init__(self):
            super().__init__()
            self.sent_cards = []

        def add_reaction_as_user(self, *, message_id, emoji_type):
            return {"reaction_id": "rx_get_1"}

        def send_card(self, card, **kwargs):
            self.sent_cards.append((card, kwargs))
            return {"chat_id": "oc_bot", "message_id": f"om_card_{len(self.sent_cards)}"}

    class SingleWatchT3(FakeT3Client):
        def __init__(self):
            super().__init__()
            self.state = None

        def show_thread(self, _tid, **_kwargs):
            return self.state

    class StubAgy:
        def __init__(self):
            self.last_interim = ""

        def summarize_t3_conclusion(self, **kwargs):
            self.last_interim = kwargs.get("interim_reply", "")
            return DraftOutput(
                summary="定位到看图任务瓶颈",
                draft_reply="看了下，主要是图片分辨率过高导致首帧解码慢，可以先压缩到 1600px 再测下",
                alt_reply="",
                confidence="high",
                missing_info="",
                evidence=[],
            )

    lark = ReactLark()
    t3 = SingleWatchT3()
    agy = StubAgy()
    sender = DraftSender(cfg, db, lark, t3=t3)
    watcher = T3ConclusionWatcher(cfg, db, lark, agy, sender, t3=t3)

    d = db.create_draft(
        chat_id="oc_lh",
        peer_open_id="ou_lh",
        peer_name="李华",
        chat_app_link="https://a/zy",
        source_last_msg_id="om_lh_1",
        source_last_msg_time="2026-12-09 10:32",
        source_last_msg_ts=1796783520.0,
        source_messages=[{"create_time": "2026-12-09 10:32", "content": "看图任务效率没提升，帮看看", "msg_type": "text"}],
        topic_summary="看图任务效率排查",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="我看下",
        t3_task={
            "should_submit": True,
            "action": "new",
            "app_id": "backend-api",
            "app_name": "核心后端 API 服务",
            "t3_project": "/workspace/backend-api",
            "title": "看图任务效率优化",
            "prompt": "排查看图任务耗时",
            "reason": "归属 backend-api",
        },
    )
    db.set_approval_message(d.id, "oc_bot", "om_card_d")

    # 1. Submit T3 first, then click "贴 Get" reaction
    out_t3 = sender.submit_t3_task(d.id, refresh_card=True)
    assert out_t3.ok is True
    out_rx = sender.send_reaction_as_user(d.id, "Get", update_token="tok_rx")
    assert out_rx.ok is True

    # Card after "贴 Get" MUST clearly show "已先回复 · 等待 T3 结论" + "T3分析中", NOT look closed!
    rx_card = lark.updated_tokens[-1][1]
    rx_str = json.dumps(rx_card, ensure_ascii=False)
    assert rx_card["header"]["template"] == "wathet"
    assert "T3分析中" in rx_str
    assert "正在等待本地 T3 Code 分析结论" in rx_str

    # 2. When T3 finishes, watcher summarizes conclusion (knowing user reacted Get) and flips parent card to completed
    t3.state = T3ThreadState(
        thread_id=out_t3.thread_id,
        title="看图任务效率优化",
        link=out_t3.thread_link,
        status="completed",
        latest_run_id="run:1",
        active_run_id="",
        run_count=1,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[{"role": "assistant", "runId": "run:1", "text": "查到是图片分辨率过高导致首帧解码慢。"}],
    )
    assert watcher.poll_once() == 1
    assert "Get 表情" in agy.last_interim
    # T3 conclusion always sends a brand-new card at bottom of chat so Feishu rings/alerts the user
    assert len(lark.sent_cards) == 1
    assert lark.sent_cards[-1][0]["header"]["template"] == "turquoise"
    assert "T3已出结论" in json.dumps(lark.sent_cards[-1][0], ensure_ascii=False)


def test_supplement_on_running_t3_thread_coalesces_watch_and_combines_turns(tmp_path: Path):
    from feishu_dm_copilot.agy_engine import DraftOutput
    from feishu_dm_copilot.t3_client import T3LaunchResult, T3ThreadState
    from feishu_dm_copilot.t3_watcher import T3ConclusionWatcher

    cfg = _make_cfg_with_apps(tmp_path)
    db = StateDB(cfg.db_file)

    class CoalesceLark(FakeLarkForT3):
        def __init__(self):
            super().__init__()
            self.sent_cards = []

        def add_reaction_as_user(self, *, message_id, emoji_type):
            return {"reaction_id": "rx_get_44"}

        def send_card(self, card, **kwargs):
            self.sent_cards.append((card, kwargs))
            return {"chat_id": "oc_bot", "message_id": f"om_card_{len(self.sent_cards)}"}

    class MultiTurnT3:
        def __init__(self):
            self.send_calls = []
            self.state = T3ThreadState(
                thread_id="th_shared",
                title="看图排查",
                link="https://app.t3.codes/threads/e/th_shared",
                status="completed",
                latest_run_id="run:1",
                active_run_id="",
                run_count=1,
                pending_request_count=0,
                pending_background_tasks=[],
                blocked_on_thread_wait=False,
                messages=[],
            )
            self._next_ord = 2

        def show_thread(self, _tid, **_kwargs):
            return self.state

        def send_to_thread(self, **kwargs):
            self.send_calls.append(kwargs)
            rid = f"run:{self._next_ord}"
            self._next_ord += 1
            return T3LaunchResult(
                thread_id=kwargs["thread_id"],
                link=kwargs.get("link") or "https://app.t3.codes/threads/e/th_shared",
                run_id=rid,
                reused=True,
            )

    class CaptureAgy:
        def __init__(self):
            self.conclusions = []
            self.interims = []

        def summarize_t3_conclusion(self, **kwargs):
            self.conclusions.append(kwargs["t3_conclusion"])
            self.interims.append(kwargs["interim_reply"])
            return DraftOutput(
                summary="合并两轮排查结论",
                draft_reply="看了下，两轮线索合起来确认是并发锁+大图解码引起的波动。",
                alt_reply="",
                confidence="high",
                missing_info="",
                evidence=[],
            )

    lark = CoalesceLark()
    t3 = MultiTurnT3()
    agy = CaptureAgy()
    sender = DraftSender(cfg, db, lark, t3=t3)
    watcher = T3ConclusionWatcher(cfg, db, lark, agy, sender, t3=t3)

    base_task = {
        "should_submit": True,
        "action": "continue",
        "target_thread_id": "th_shared",
        "target_thread_title": "看图排查",
        "target_thread_link": "https://app.t3.codes/threads/e/th_shared",
        "app_id": "backend-api",
        "app_name": "核心后端 API 服务",
        "t3_project": "/workspace/backend-api",
        "title": "看图排查",
        "prompt": "第一轮排查要求",
        "reason": "同主题续接",
    }

    # Draft 1 submitted & user reacted Get
    d1 = db.create_draft(
        chat_id="oc_lh",
        peer_open_id="ou_lh",
        peer_name="李华",
        chat_app_link="https://a/zy",
        source_last_msg_id="om_1",
        source_last_msg_time="2026-12-09 10:32",
        source_last_msg_ts=1796783520.0,
        source_messages=[{"create_time": "2026-12-09 10:32", "content": "看图效率没提升", "msg_type": "text"}],
        topic_summary="看图效率排查",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="我看下",
        t3_task=base_task,
    )
    db.set_approval_message(d1.id, "oc_bot", "om_card_d1")
    sender.submit_t3_task(d1.id, refresh_card=False)
    sender.send_reaction_as_user(d1.id, "Get")

    # T3 is now running Turn 2 (run:2)
    t3.state = T3ThreadState(
        thread_id="th_shared",
        title="看图排查",
        link="https://app.t3.codes/threads/e/th_shared",
        status="running",
        latest_run_id="run:2",
        active_run_id="run:2",
        run_count=2,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[],
    )

    # Draft 2 arrives 2 mins later as an incremental supplement while Turn 2 is still running
    supp_task = dict(base_task, prompt="新增线索：重跑可能 3-4 个，多次重跑时好时坏，请合并排查。")
    d2 = db.create_draft(
        chat_id="oc_lh",
        peer_open_id="ou_lh",
        peer_name="李华",
        chat_app_link="https://a/zy",
        source_last_msg_id="om_2",
        source_last_msg_time="2026-12-09 10:34",
        source_last_msg_ts=1796783640.0,
        source_messages=[{"create_time": "2026-12-09 10:34", "content": "重跑3-4个，时好时坏", "msg_type": "text"}],
        topic_summary="补充重跑波动线索",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好",
        t3_task=supp_task,
    )
    db.set_approval_message(d2.id, "oc_bot", "om_card_d2")
    out2 = sender.submit_t3_task(d2.id, refresh_card=False)
    assert out2.ok is True
    assert "飞书增量补充线索" in t3.send_calls[-1]["prompt"]
    assert db.get_draft(d1.id).t3_watch_state == "merged"
    assert db.get_draft(d2.id).t3_watch_state == "watching"

    # When Turn 2 finishes but Turn 3 (run:3) hasn't completed yet -> watcher MUST wait!
    t3.state = T3ThreadState(
        thread_id="th_shared",
        title="看图排查",
        link="https://app.t3.codes/threads/e/th_shared",
        status="completed",
        latest_run_id="run:2",
        active_run_id="",
        run_count=2,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[{"role": "assistant", "runId": "run:2", "text": "第一轮定位到4个根因"}],
    )
    assert watcher.poll_once() == 0

    # Once Turn 3 completes -> ONE unified conclusion card combining run:2 + run:3!
    t3.state = T3ThreadState(
        thread_id="th_shared",
        title="看图排查",
        link="https://app.t3.codes/threads/e/th_shared",
        status="completed",
        latest_run_id="run:3",
        active_run_id="",
        run_count=3,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[
            {"role": "assistant", "runId": "run:2", "text": "第一轮定位到4个根因"},
            {"role": "assistant", "runId": "run:3", "text": "结合补充线索确认重跑波动是并发锁引起"},
        ],
    )
    assert watcher.poll_once() == 1
    # T3 conclusion always sends a brand-new card at bottom of chat so Feishu rings/alerts the user
    assert len(lark.sent_cards) == 1
    assert lark.sent_cards[-1][0]["header"]["template"] == "turquoise"
    assert "第一轮定位到4个根因" in agy.conclusions[0]
    assert "并发锁" in agy.conclusions[0]
    assert "Get 表情" in agy.interims[0]
    assert db.get_draft(d1.id).t3_watch_state == "completed"
    assert db.get_draft(d2.id).t3_watch_state == "completed"


def test_card_input_max_length_never_exceeds_feishu_limit(tmp_path: Path):
    """Feishu Card 2.0 rejects input elements with max_length > 1000 (ErrCode 11310)."""
    from feishu_dm_copilot.card_builder import build_resolved_card

    cfg = _make_cfg_with_apps(tmp_path)
    db = StateDB(cfg.db_file)
    long_prompt = "排查网关超时和自动切流配置" * 120  # > 1500 chars
    draft = db.create_draft(
        chat_id="oc_p2p_limit",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_limit_1",
        source_last_msg_time="2026-12-09 22:30",
        source_last_msg_ts=1796826600.0,
        source_messages=[{"create_time": "22:30", "content": "网关优化完成了吗", "msg_type": "text"}],
        topic_summary="网关优化进度",
        urgency="normal",
        confidence="high",
        summary="归属后端项目",
        draft_reply="好的，我看一下" * 200,
        t3_task={
            "should_submit": True,
            "action": "new",
            "app_id": "backend-api",
            "app_name": "核心后端 API 服务",
            "t3_project": "/workspace/backend-api",
            "title": "排查网关优化",
            "prompt": long_prompt,
            "reason": "test",
        },
    )

    def _collect_inputs(node):
        found = []
        if isinstance(node, dict):
            if node.get("tag") == "input":
                found.append(node)
            for v in node.values():
                found.extend(_collect_inputs(v))
        elif isinstance(node, list):
            for item in node:
                found.extend(_collect_inputs(item))
        return found

    pending_card = build_pending_card(draft, interactive_mode="card_callback", t3_enabled=True)
    resolved_card = build_resolved_card(draft, status="sent", interactive_mode="card_callback")

    for card in (pending_card, resolved_card):
        inputs = _collect_inputs(card)
        assert inputs, "expected form inputs in card"
        for inp in inputs:
            ml = inp.get("max_length")
            assert isinstance(ml, int) and 1 <= ml <= 1000, f"invalid max_length on {inp.get('name')}: {ml}"
            dv = inp.get("default_value") or ""
            assert len(dv) <= ml, f"default_value exceeds max_length on {inp.get('name')}"


def test_notify_pending_draft_falls_back_to_markdown_on_card_error(tmp_path: Path):
    from feishu_dm_copilot.lark_client import LarkCLIError

    cfg = _make_cfg_with_apps(tmp_path)
    cfg.approval.mode = "card_callback"
    db = StateDB(cfg.db_file)
    draft = db.create_draft(
        chat_id="oc_p2p_fb",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_fb_1",
        source_last_msg_time="2026-12-09 22:35",
        source_last_msg_ts=1796826900.0,
        source_messages=[{"create_time": "22:35", "content": "帮忙看下报错", "msg_type": "text"}],
        topic_summary="查看报错",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好的，我看一下",
    )

    class FailingCardLark(FakeLarkForT3):
        def __init__(self):
            super().__init__()
            self.sent_markdowns = []

        def send_card(self, card, **kwargs):
            raise LarkCLIError("Failed to create card content, ext=ErrCode: 11310")

        def send_markdown(self, markdown, **kwargs):
            self.sent_markdowns.append((markdown, kwargs))
            return {"chat_id": "oc_bot", "message_id": "om_md_1"}

    lark = FailingCardLark()
    sender = DraftSender(cfg, db, lark, t3=FakeT3Client())
    reused = sender.notify_pending_draft(draft, allow_reuse_live_card=False)
    assert reused is False
    assert len(lark.sent_markdowns) == 1
    assert "交互卡片渲染失败" in lark.sent_markdowns[0][0]
    assert db.get_draft(draft.id).approval_message_id == ""


def test_promoted_steer_cancelled_placeholder_still_completes():
    """When user promotes a queued follow-up (ordinal:2) to steer ordinal:1, T3 cancels the empty
    ordinal:2 placeholder and reports thread.status='cancelled' once ordinal:1 finishes.
    extract_completed_conclusion must recognize ordinal:1's completed conclusion instead of failing."""
    from feishu_dm_copilot.t3_client import T3ThreadState, extract_completed_conclusion

    # 1. While ordinal:1 is still running with ordinal:2 promoted into it -> stay running
    running_state = T3ThreadState(
        thread_id="mcp:th_steer",
        title="排查网关报错",
        link="https://app.t3.codes/threads/e/mcp%3Ath_steer",
        status="cancelled",  # even if status reflects cancelled placeholder while active_run_id is live
        latest_run_id="run:thread:mcp%3Ath_steer:ordinal:2",
        active_run_id="run:thread:mcp%3Ath_steer:ordinal:1",
        run_count=2,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[
            {"role": "user", "runId": "run:thread:mcp%3Ath_steer:ordinal:1", "text": "初始排查"},
            {"role": "user", "runId": "run:thread:mcp%3Ath_steer:ordinal:1", "text": "增量补充线索"},
        ],
    )
    phase, _ = extract_completed_conclusion(
        running_state,
        baseline_run_count=1,
        baseline_latest_run_id="run:thread:mcp%3Ath_steer:ordinal:1",
        submitted_run_id="run:thread:mcp%3Ath_steer:ordinal:2",
        collect_from_run_id="run:thread:mcp%3Ath_steer:ordinal:1",
    )
    assert phase == "running"

    # 2. Once ordinal:1 finishes with assistant reply, latestRunId=ordinal:2 has status='cancelled' & 0 msgs
    done_state = T3ThreadState(
        thread_id="mcp:th_steer",
        title="排查网关报错",
        link="https://app.t3.codes/threads/e/mcp%3Ath_steer",
        status="cancelled",
        latest_run_id="run:thread:mcp%3Ath_steer:ordinal:2",
        active_run_id="",
        run_count=2,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[
            {"role": "user", "runId": "run:thread:mcp%3Ath_steer:ordinal:1", "text": "初始排查"},
            {"role": "user", "runId": "run:thread:mcp%3Ath_steer:ordinal:1", "text": "增量补充线索"},
            {"role": "assistant", "runId": "run:thread:mcp%3Ath_steer:ordinal:1", "text": "已查明两项报错原因与修复建议"},
        ],
    )
    phase, conclusion = extract_completed_conclusion(
        done_state,
        baseline_run_count=1,
        baseline_latest_run_id="run:thread:mcp%3Ath_steer:ordinal:1",
        submitted_run_id="run:thread:mcp%3Ath_steer:ordinal:2",
        collect_from_run_id="run:thread:mcp%3Ath_steer:ordinal:1",
    )
    assert phase == "completed"
    assert "已查明两项报错原因" in conclusion

    # 3. Genuine cancellation (no assistant output on ordinal:1) must still report failed
    real_cancel = T3ThreadState(
        thread_id="mcp:th_steer",
        title="排查网关报错",
        link="https://app.t3.codes/threads/e/mcp%3Ath_steer",
        status="cancelled",
        latest_run_id="run:thread:mcp%3Ath_steer:ordinal:2",
        active_run_id="",
        run_count=2,
        pending_request_count=0,
        pending_background_tasks=[],
        blocked_on_thread_wait=False,
        messages=[
            {"role": "user", "runId": "run:thread:mcp%3Ath_steer:ordinal:1", "text": "初始排查"},
            {"role": "user", "runId": "run:thread:mcp%3Ath_steer:ordinal:1", "text": "增量补充线索"},
        ],
    )
    phase_fail, _ = extract_completed_conclusion(
        real_cancel,
        baseline_run_count=1,
        baseline_latest_run_id="run:thread:mcp%3Ath_steer:ordinal:1",
        submitted_run_id="run:thread:mcp%3Ath_steer:ordinal:2",
        collect_from_run_id="run:thread:mcp%3Ath_steer:ordinal:1",
    )
    assert phase_fail == "failed"


def test_manual_t3_handoff_never_blindly_reuses_unrelated_old_thread(tmp_path: Path):
    """Manual T3 handoff must match live topically-relevant threads (including user-created ones)
    and fall back to a NEW thread rather than blindly reusing yesterday's unrelated thread."""
    cfg = _make_cfg_with_apps(tmp_path)
    db = StateDB(cfg.db_file)

    # Yesterday's unrelated T3 thread recorded in DB for the same colleague
    old_draft = db.create_draft(
        chat_id="oc_colleague",
        peer_open_id="ou_col",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_old_1",
        source_last_msg_time="2026-12-16 15:35",
        source_last_msg_ts=1797406500.0,
        source_messages=[{"create_time": "15:35", "content": "任务 81c33060 输出截断"}],
        topic_summary="排查任务 81c33060 超长截断及 Excel 未生成",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="我看下",
        t3_task={
            "should_submit": True,
            "action": "new",
            "app_id": "backend-api",
            "app_name": "核心后端 API 服务",
            "t3_project": "/workspace/backend-api",
            "title": "排查任务 81c33060 超长截断及 Excel 未生成",
            "prompt": "排查 81c33060",
        },
    )
    db.mark_t3_submitted(
        old_draft.id,
        thread_id="th_old_81c33060",
        thread_link="https://app.t3.codes/threads/e/th_old_81c33060",
    )
    db.update_t3_watch_state(old_draft.id, "completed")

    class LiveThreadsT3(FakeT3Client):
        def __init__(self, live_list):
            super().__init__()
            self.live_list = live_list

        def list_recent_threads_for_owned_apps(self, **_kwargs):
            return list(self.live_list)

    class ContextLark(FakeLarkForT3):
        def __init__(self, history_desc):
            super().__init__()
            self.history_desc = history_desc

        def list_chat_messages(self, _chat_id, **_kwargs):
            return list(self.history_desc)

    # Case 1: Live T3 has a user-created thread "修复 MissingGreenlet 汇总失败" matching earlier chat context
    d_match = db.create_draft(
        chat_id="oc_colleague",
        peer_open_id="ou_col",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_new_1",
        source_last_msg_time="2026-12-17 15:01",
        source_last_msg_ts=1797490860.0,
        source_messages=[
            {"create_time": "14:50", "content": "这个问题我改完了。有个并发问题"},
            {"create_time": "15:01", "content": "你看下前天的有没有用户，把名单发我下"},
        ],
        topic_summary="查询前天是否有相关用户并发送名单",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好，我查下",
        t3_task={"should_submit": False},
    )
    lark_ctx = ContextLark(
        [
            {"message_id": "om_new_1", "create_time": "15:01", "content": "你看下前天的有没有用户，把名单发我下"},
            {"message_id": "om_new_0", "create_time": "14:50", "content": "这个问题我改完了，有个并发问题"},
            {"message_id": "om_prev_greenlet", "create_time": "14:49", "content": "刚才出现 MissingGreenlet 汇总失败报错"},
        ]
    )
    t3_live = LiveThreadsT3(
        [
            {
                "thread_id": "th_old_81c33060",
                "title": "排查任务 81c33060 超长截断及 Excel 未生成",
                "link": "https://app.t3.codes/threads/e/th_old_81c33060",
                "app_id": "backend-api",
                "t3_project": "/workspace/backend-api",
            },
            {
                "thread_id": "th_manual_greenlet",
                "title": "修复 MissingGreenlet 汇总失败",
                "link": "https://app.t3.codes/threads/e/th_manual_greenlet",
                "app_id": "backend-api",
                "t3_project": "/workspace/backend-api",
            },
        ]
    )
    sender = DraftSender(cfg, db, lark_ctx, t3=t3_live)
    out1 = sender.submit_t3_task(d_match.id, extra_note="你确认下前天的用户", refresh_card=False)
    assert out1.ok is True
    assert out1.reused is True
    assert out1.thread_id == "th_manual_greenlet"
    db.update_t3_watch_state(d_match.id, "completed")

    # Case 2: No active watch & no topically-matching thread exists -> MUST start a NEW thread!
    d_unrelated = db.create_draft(
        chat_id="oc_colleague",
        peer_open_id="ou_col",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_new_2",
        source_last_msg_time="2026-12-17 15:10",
        source_last_msg_ts=1797491400.0,
        source_messages=[{"create_time": "15:10", "content": "登录页验证码按钮样式错位了"}],
        topic_summary="登录页验证码按钮样式错位",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好",
        t3_task={"should_submit": False},
    )
    lark_unrel = ContextLark(
        [{"message_id": "om_new_2", "create_time": "15:10", "content": "登录页验证码按钮样式错位了"}]
    )
    t3_unrel = LiveThreadsT3(
        [
            {
                "thread_id": "th_old_81c33060",
                "title": "排查任务 81c33060 超长截断及 Excel 未生成",
                "link": "https://app.t3.codes/threads/e/th_old_81c33060",
                "app_id": "backend-api",
                "t3_project": "/workspace/backend-api",
            }
        ]
    )
    sender2 = DraftSender(cfg, db, lark_unrel, t3=t3_unrel)
    out2 = sender2.submit_t3_task(d_unrelated.id, extra_note="看下样式", refresh_card=False)
    assert out2.ok is True
    assert out2.reused is False
    assert len(t3_unrel.calls) == 1
    assert len(t3_unrel.send_calls) == 0
    db.update_t3_watch_state(d_unrelated.id, "completed")

    # Case 3: Older unrelated message (>30 min earlier, e.g. last night's empty_semantic_stream) sits in
    # the last 12 chat messages -> MUST be excluded by time window so it NEVER hijacks a brand-new topic!
    d_news = db.create_draft(
        chat_id="oc_colleague",
        peer_open_id="ou_col",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_news_1",
        source_last_msg_time="2026-12-18 11:07",
        source_last_msg_ts=1797563220.0,
        source_messages=[{"create_time": "2026-12-18 11:07", "content": "今天发一个ai资讯，以后每2周发一个"}],
        topic_summary="同步今天发AI资讯及以后每两周发一次",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好",
        t3_task={"should_submit": False},
    )
    lark_old_history = ContextLark(
        [
            {"message_id": "om_news_1", "create_time": "2026-12-18 11:07", "content": "今天发一个ai资讯，以后每2周发一个"},
            {"message_id": "om_old_stream", "create_time": "2026-12-17 23:26", "content": "已确认 empty_semantic_stream 是统一网关流式响应错误"},
        ]
    )
    t3_stream = LiveThreadsT3(
        [
            {
                "thread_id": "th_old_stream",
                "title": "排查统一网关 empty_semantic_stream 错误类型",
                "link": "https://app.t3.codes/threads/e/th_old_stream",
                "app_id": "backend-api",
                "t3_project": "/workspace/backend-api",
            }
        ]
    )
    sender3 = DraftSender(cfg, db, lark_old_history, t3=t3_stream)
    out3 = sender3.submit_t3_task(d_news.id, extra_note="帮忙整理一份本周重要 AI 资讯草稿", refresh_card=False)
    assert out3.ok is True
    assert out3.reused is False
    assert len(t3_stream.calls) == 1
    assert len(t3_stream.send_calls) == 0









