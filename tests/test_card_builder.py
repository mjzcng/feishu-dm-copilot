from __future__ import annotations

import json

from feishu_dm_copilot.card_builder import build_pending_card, build_resolved_card
from feishu_dm_copilot.db import DraftRecord


def _sample_draft(**overrides) -> DraftRecord:
    base = dict(
        id=7,
        chat_id="oc_123",
        peer_open_id="ou_peer",
        peer_name="王小明",
        chat_app_link="https://applink.feishu.cn/client/chat/open?openChatId=oc_123",
        source_last_msg_id="om_last",
        source_last_msg_time="2026-12-07 15:20",
        source_last_msg_ts=1796628000.0,
        source_messages_json=json.dumps(
            [{"create_time": "2026-12-07 15:20", "content": "帮我看下昨日账单脚本为什么报错", "msg_type": "text"}],
            ensure_ascii=False,
        ),
        topic_summary="昨日账单脚本报错",
        urgency="high",
        confidence="high",
        summary="查了 cron 日志，发现是 token 过期导致 401。",
        draft_reply="刚看了一下日志，是昨天接口 token 过期返回 401。我已经记下来了，半小时内刷新重跑一下同步你。",
        alt_reply="",
        missing_info="",
        evidence_json=json.dumps(
            [{"source": "cron.log", "detail": "HTTP 401 unauthorized at 02:00", "url": ""}],
            ensure_ascii=False,
        ),
        agy_conversation_id="conv_abc",
        version=1,
        status="pending",
        approval_chat_id="oc_app",
        approval_message_id="om_card",
        sent_message_id="",
        sent_reply_text="",
        error_message="",
        created_at="2026-12-07T07:22:00+00:00",
        updated_at="2026-12-07T07:22:00+00:00",
    )
    base.update(overrides)
    return DraftRecord(**base)


def test_card_callback_mode_structure():
    draft = _sample_draft()
    card = build_pending_card(draft, interactive_mode="card_callback")
    assert card["schema"] == "2.0"
    assert card["header"]["template"] == "orange"
    elements = card["body"]["elements"]
    # Root elements include form, collapsible_panel, column_sets (and no nested forms)
    tags = [e["tag"] for e in elements]
    assert "form" in tags
    assert "collapsible_panel" in tags
    form = next(e for e in elements if e["tag"] == "form")
    assert form["name"] == "draft_form_7_v1"
    input_names = [e["name"] for e in form["elements"] if e["tag"] == "input"]
    assert input_names == ["reply_text_v1", "rewrite_note_v1"]
    # Verify form has submit buttons without behaviors
    btn_names = []
    for elem in form["elements"]:
        if elem["tag"] == "column_set":
            for col in elem["columns"]:
                for child in col["elements"]:
                    if child["tag"] == "button":
                        btn_names.append(child["name"])
                        assert child["form_action_type"] == "submit"
                        assert "behaviors" not in child
    assert btn_names == ["btn_send", "btn_rewrite"]
    # Card JSON must stay well below 30KB Feishu limit
    assert len(json.dumps(card, ensure_ascii=False).encode("utf-8")) < 30000


def test_approval_chat_mode_and_resolved_card():
    draft = _sample_draft(urgency="normal")
    card = build_pending_card(draft, interactive_mode="approval_chat")
    assert card["schema"] == "2.0"
    assert card["header"]["template"] == "blue"
    tags = [e["tag"] for e in card["body"]["elements"]]
    assert "form" not in tags

    resolved = build_resolved_card(draft, status="sent", note="已发出")
    assert resolved["schema"] == "2.0"
    assert resolved["header"]["template"] == "green"


def test_group_at_me_card_display():
    draft = _sample_draft(chat_type="group", chat_name="AI应用系统群", peer_name="陈涛")
    card = build_pending_card(draft, interactive_mode="card_callback")
    assert card["schema"] == "2.0"
    assert card["header"]["title"]["content"] == "群聊@我 · AI应用系统群"
    assert "提问人 陈涛" in card["header"]["subtitle"]["content"]
    assert card["config"]["summary"]["content"].startswith("[群聊@我] AI应用系统群")


def test_card_rewrite_instant_loading_versioned_inputs_and_error_recovery(tmp_path):
    import threading
    from feishu_dm_copilot.agy_engine import AgyEngineError, DraftOutput
    from feishu_dm_copilot.card_listener import CardCallbackListener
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
    from feishu_dm_copilot.sender import DraftSender

    cfg = AppConfig(
        root_dir=tmp_path,
        user=UserConfig(open_id="ou_me", bot_open_id="ou_bot_me", name="王明"),
        lark=LarkConfig(notify_as_bot=True),
        approval=ApprovalConfig(mode="card_callback"),
        schedule=ScheduleConfig(),
        filter=FilterConfig(),
        antigravity=AntigravityConfig(),
        storage=StorageConfig(db_path=str(tmp_path / "state.db")),
    )
    db = StateDB(cfg.db_file)
    draft = db.create_draft(
        chat_id="oc_1",
        peer_open_id="ou_peer",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_1",
        source_last_msg_time="2026-12-08 20:00",
        source_last_msg_ts=1796731200.0,
        source_messages=[{"create_time": "2026-12-08 20:00", "content": "后来有回吗？", "msg_type": "text"}],
        topic_summary="询问工作区问题后续",
        urgency="normal",
        confidence="medium",
        summary="",
        draft_reply="我确认下再回你。",
    )
    db.set_approval_message(draft.id, "oc_bot", "om_card_rw")

    class FakeLarkRW:
        def __init__(self):
            self.updated = []

        def update_card_by_token(self, token, card):
            self.updated.append((token, card))

        def patch_card_message(self, message_id, card, **_kwargs):
            self.updated.append((f"patch:{message_id}", card))

    class CountingT3:
        def __init__(self):
            self.list_calls = 0

        def list_recent_threads_for_owned_apps(self, **_kwargs):
            self.list_calls += 1
            return []

    class FakeAgyRW:
        def __init__(self, fail: bool = False):
            self.fail = fail
            self.calls = []

        def rewrite_draft(self, **kwargs):
            self.calls.append(kwargs)
            if self.fail:
                raise AgyEngineError("mock timeout")
            return DraftOutput(
                summary="已查林芳聊天记录",
                draft_reply="回了，已经帮她解决好了。",
                alt_reply="",
                confidence="high",
                missing_info="",
                evidence=[],
                conversation_id="conv_new",
            )

    lark = FakeLarkRW()
    t3 = CountingT3()
    agy = FakeAgyRW()
    sender = DraftSender(cfg, db, lark, t3=t3)
    listener = CardCallbackListener(cfg, db, lark, agy, sender, threading.Event())

    # 1. Rewrite click using versioned input names (`reply_text_v1`, `rewrite_note_v1`)
    listener.handle_event(
        {
            "event_id": "ev_rw_1",
            "operator_id": "ou_bot_me",
            "message_id": "om_card_rw",
            "token": "tok_rw_1",
            "action_name": "btn_rewrite",
            "form_value": json.dumps(
                {"reply_text_v1": "我确认下再回你。", "rewrite_note_v1": "查下和林芳的聊天记录再回"}
            ),
        }
    )
    assert len(agy.calls) == 1
    assert agy.calls[0]["user_instruction"] == "查下和林芳的聊天记录再回"
    # Non-T3 rewrite must NOT waste 10~15s listing live T3 threads
    assert t3.list_calls == 0

    # Must emit TWO card updates: (1) instant loading card, (2) refreshed v2 card with new input names
    assert len(lark.updated) == 2
    loading_card = lark.updated[0][1]
    assert "AI重写中" in json.dumps(loading_card, ensure_ascii=False)
    assert "form" not in [e["tag"] for e in loading_card["body"]["elements"]]

    v2_card = lark.updated[1][1]
    v2_form = next(e for e in v2_card["body"]["elements"] if e["tag"] == "form")
    assert v2_form["name"] == f"draft_form_{draft.id}_v2"
    v2_inputs = {e["name"]: e.get("default_value", "") for e in v2_form["elements"] if e["tag"] == "input"}
    assert v2_inputs == {"reply_text_v2": "回了，已经帮她解决好了。", "rewrite_note_v2": ""}

    # 2. Rewrite error must restore interactive pending card with notice_banner (NOT dead error card)
    listener.agy = FakeAgyRW(fail=True)
    listener.handle_event(
        {
            "event_id": "ev_rw_2",
            "operator_id": "ou_bot_me",
            "message_id": "om_card_rw",
            "token": "tok_rw_2",
            "action_name": "btn_rewrite",
            "form_value": json.dumps({"reply_text_v2": "回了，已经帮她解决好了。", "rewrite_note_v2": "更短一点"}),
        }
    )
    recovered_card = lark.updated[-1][1]
    recovered_str = json.dumps(recovered_card, ensure_ascii=False)
    assert "AI 重写失败" in recovered_str
    assert "btn_send" in recovered_str
    assert "btn_rewrite" in recovered_str


