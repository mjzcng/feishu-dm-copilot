from __future__ import annotations

from pathlib import Path

from feishu_dm_copilot.agy_engine import DraftOutput, extract_structured_json
from feishu_dm_copilot.approval_chat import ApprovalChatPoller, parse_user_command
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


class FakeLarkApproval:
    def __init__(self, target_chat_msgs, approval_chat_msgs):
        self.target_chat_msgs = target_chat_msgs
        self.approval_chat_msgs = approval_chat_msgs
        self.sent_replies = []
        self.patched_cards = []
        self.feedbacks = []

    def list_chat_messages(self, chat_id, **_kwargs):
        if chat_id == "oc_approval":
            return self.approval_chat_msgs
        return self.target_chat_msgs

    def send_reply_as_user(self, *, chat_id, text, reply_to_message_id=None, idempotency_key=None):
        self.sent_replies.append(
            {
                "chat_id": chat_id,
                "text": text,
                "reply_to_message_id": reply_to_message_id,
                "idempotency_key": idempotency_key,
            }
        )
        return {"message_id": f"om_sent_{len(self.sent_replies)}"}

    def patch_card_message(self, message_id, card, **_kwargs):
        self.patched_cards.append((message_id, card))

    def send_markdown(self, markdown, **kwargs):
        self.feedbacks.append((markdown, kwargs))
        return {"message_id": f"om_fb_{len(self.feedbacks)}"}


class FakeAgyRewrite:
    def __init__(self):
        self.calls = []

    def rewrite_draft(self, *, peer_name, messages, previous_draft, user_instruction, conversation_id=None, **_kwargs):
        self.calls.append((peer_name, user_instruction, conversation_id))
        return DraftOutput(
            summary="已按要求调整",
            draft_reply="好的，我下午 3 点前查完发你。",
            alt_reply="",
            confidence="high",
            missing_info="",
            evidence=[],
            conversation_id=conversation_id or "conv_new",
        )


def _cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        root_dir=tmp_path,
        user=UserConfig(open_id="ou_me", name="王明"),
        lark=LarkConfig(notify_as_bot=True),
        approval=ApprovalConfig(mode="approval_chat", approval_chat_id="oc_approval"),
        schedule=ScheduleConfig(),
        filter=FilterConfig(),
        antigravity=AntigravityConfig(),
        storage=StorageConfig(db_path=str(tmp_path / "state.db")),
    )


def test_parse_user_commands():
    assert parse_user_command("发").action == "send"
    assert parse_user_command("#12 ok") == parse_user_command("#12 发")
    cmd_edit = parse_user_command("改：明天上午 10 点同步你")
    assert cmd_edit.action == "edit_send"
    assert cmd_edit.payload == "明天上午 10 点同步你"
    cmd_rw = parse_user_command("#5 重写：语气更委婉点")
    assert cmd_rw.action == "rewrite"
    assert cmd_rw.draft_id == 5
    assert cmd_rw.payload == "语气更委婉点"
    assert parse_user_command("忽略").action == "ignore"
    assert parse_user_command("强发").action == "force_send"
    assert parse_user_command("随便说点别的") is None


def test_conflict_guard_aborts_when_user_already_replied(tmp_path: Path):
    cfg = _cfg(tmp_path)
    db = StateDB(cfg.db_file)
    draft = db.create_draft(
        chat_id="oc_peer",
        peer_open_id="ou_peer",
        peer_name="张三",
        chat_app_link="",
        source_last_msg_id="om_peer_1",
        source_last_msg_time="2026-12-07 15:00",
        source_last_msg_ts=1796626800.0,
        source_messages=[],
        topic_summary="问题",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="草稿内容",
    )
    db.set_approval_message(draft.id, "oc_approval", "om_card_1")

    # Simulate user manually replied after om_peer_1
    lark = FakeLarkApproval(
        target_chat_msgs=[
            {"message_id": "om_manual", "create_time": "2026-12-07 15:05", "deleted": False, "sender": {"id": "ou_me"}},
            {"message_id": "om_peer_1", "create_time": "2026-12-07 15:00", "deleted": False, "sender": {"id": "ou_peer"}},
        ],
        approval_chat_msgs=[],
    )
    sender = DraftSender(cfg, db, lark)
    outcome = sender.approve_and_send(draft.id)
    assert outcome.ok is False
    assert outcome.status == "conflict_aborted"
    assert len(lark.sent_replies) == 0

    # Force send overrides conflict check
    outcome_force = sender.approve_and_send(draft.id, force=True)
    assert outcome_force.ok is True
    assert outcome_force.status == "sent"
    assert len(lark.sent_replies) == 1
    assert lark.sent_replies[0]["idempotency_key"] == f"dmcop-{draft.id}-v1"


def test_approval_chat_reaction_and_rewrite_flow(tmp_path: Path):
    cfg = _cfg(tmp_path)
    db = StateDB(cfg.db_file)
    draft = db.create_draft(
        chat_id="oc_peer",
        peer_open_id="ou_peer",
        peer_name="李四",
        chat_app_link="",
        source_last_msg_id="om_peer_1",
        source_last_msg_time="2026-12-07 15:00",
        source_last_msg_ts=1796626800.0,
        source_messages=[{"create_time": "2026-12-07 15:00", "content": "啥时候给结果", "sender": {"id": "ou_peer", "name": "李四"}}],
        topic_summary="进度询问",
        urgency="normal",
        confidence="medium",
        summary="",
        draft_reply="我晚点发你。",
        agy_conversation_id="conv_orig",
    )
    db.set_approval_message(draft.id, "oc_approval", "om_card_1")

    lark = FakeLarkApproval(
        target_chat_msgs=[
            {"message_id": "om_peer_1", "create_time": "2026-12-07 15:00", "deleted": False, "sender": {"id": "ou_peer"}},
        ],
        approval_chat_msgs=[
            {
                "message_id": "om_cmd_1",
                "parent_id": "om_card_1",
                "deleted": False,
                "content": "重写：加上下午 3 点前给结果",
                "sender": {"id": "ou_me"},
            },
            {
                "message_id": "om_card_1",
                "deleted": False,
                "content": "[card]",
                "sender": {"id": "cli_bot"},
            },
        ],
    )
    agy = FakeAgyRewrite()
    sender = DraftSender(cfg, db, lark)
    poller = ApprovalChatPoller(cfg, db, lark, agy, sender)

    # First poll executes rewrite and refreshes card to v2
    assert poller.poll_once() == 1
    assert agy.calls == [("李四", "加上下午 3 点前给结果", "conv_orig")]
    updated = db.get_draft(draft.id)
    assert updated.version == 2
    assert "下午 3 点前" in updated.draft_reply

    # Now owner reacts THUMBSUP on the card -> sends v2 draft as user
    lark.approval_chat_msgs[1]["reactions"] = {
        "counts": {"THUMBSUP": 1},
        "details": [{"operator": {"operator_id": "ou_me"}, "reaction_type": {"emoji_type": "THUMBSUP"}}],
    }
    assert poller.poll_once() == 1
    assert len(lark.sent_replies) == 1
    assert lark.sent_replies[0]["text"] == "好的，我下午 3 点前查完发你。"
    assert lark.sent_replies[0]["idempotency_key"] == f"dmcop-{draft.id}-v2"

    # Polling again is completely idempotent
    assert poller.poll_once() == 0
    assert len(lark.sent_replies) == 1


def test_extract_structured_json_fallbacks():
    assert extract_structured_json({"structured_output": {"a": 1}}) == {"a": 1}
    assert extract_structured_json({"response": "```json\n{\"b\": 2}\n```"}) == {"b": 2}


def test_uat_health_ignores_normal_needs_refresh(tmp_path: Path):
    from datetime import datetime, timedelta
    from feishu_dm_copilot.daemon import CopilotDaemon

    cfg = _cfg(tmp_path)
    daemon = CopilotDaemon(cfg)
    sent = []

    class FakeAuthLark:
        def __init__(self, status_val: str, refresh_hours: int):
            self.status_val = status_val
            self.refresh_hours = refresh_hours

        def auth_status(self):
            exp = (datetime.now(cfg.schedule.tz) + timedelta(hours=self.refresh_hours)).isoformat()
            return {
                "identities": {
                    "user": {
                        "tokenStatus": self.status_val,
                        "refreshExpiresAt": exp,
                    }
                }
            }

        def send_markdown(self, text, **kwargs):
            sent.append(text)
            return {}

    # Normal 2h access_token needs_refresh with 7d refresh_token -> NO alert
    daemon.lark = FakeAuthLark("needs_refresh", 168)
    daemon.check_uat_health()
    assert sent == []

    # Truly expired token -> sends alert
    daemon.lark = FakeAuthLark("expired", 168)
    daemon.check_uat_health()
    assert len(sent) == 1
    assert "expired" in sent[0]


def test_reaction_directive_and_quick_emoji_reply(tmp_path: Path):
    from feishu_dm_copilot.sender import parse_reaction_directive

    assert parse_reaction_directive("[reaction:Get]") == "Get"
    assert parse_reaction_directive("[reaction:ok]") == "OK"
    assert parse_reaction_directive("/get") == "Get"
    assert parse_reaction_directive("/ok") == "OK"
    assert parse_reaction_directive("好的") is None

    cfg = _cfg(tmp_path)
    db = StateDB(cfg.db_file)
    draft = db.create_draft(
        chat_id="oc_peer",
        peer_open_id="ou_peer",
        peer_name="张三",
        chat_app_link="",
        source_last_msg_id="om_peer_1",
        source_last_msg_time="2026-12-08 16:15",
        source_last_msg_ts=1796717700.0,
        source_messages=[],
        topic_summary="知会同步",
        urgency="low",
        confidence="high",
        summary="",
        draft_reply="[reaction:Get]",
    )

    class FakeReactionLark(FakeLarkApproval):
        def __init__(self):
            super().__init__(
                target_chat_msgs=[{"message_id": "om_peer_1", "deleted": False, "sender": {"id": "ou_peer"}}],
                approval_chat_msgs=[],
            )
            self.reactions = []

        def add_reaction_as_user(self, *, message_id, emoji_type):
            self.reactions.append((message_id, emoji_type))
            return {"reaction_id": "r_1"}

    lark = FakeReactionLark()
    sender = DraftSender(cfg, db, lark)
    outcome = sender.approve_and_send(draft.id)
    assert outcome.ok is True
    assert lark.reactions == [("om_peer_1", "Get")]
    assert len(lark.sent_replies) == 0
    saved = db.get_draft(draft.id)
    assert saved.status == "sent"
    assert saved.sent_reply_text == "[表情回复: Get]"


