from __future__ import annotations

import json
from pathlib import Path
import time

from fastapi.testclient import TestClient

from feishu_dm_copilot.agy_engine import DraftOutput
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
    WebConfig,
)
from feishu_dm_copilot.db import StateDB
from feishu_dm_copilot.sender import DraftSender
from feishu_dm_copilot.t3_client import T3LaunchResult
from feishu_dm_copilot.web_server import create_web_app


def _make_cfg(tmp_path: Path, *, access_token: str = "", max_intervening: int = 4) -> AppConfig:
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
        web=WebConfig(
            enabled=True,
            host="127.0.0.1",
            port=8795,
            public_base_url="http://192.0.2.10:8795",
            access_token=access_token,
            reuse_live_card_minutes=120,
            reuse_live_card_max_intervening=max_intervening,
        ),
    )


class FakeLark:
    def __init__(self) -> None:
        self.sent_cards: list[tuple[dict, dict]] = []
        self.patched_cards: list[tuple[str, dict]] = []
        self.sent_replies: list[dict] = []
        self.reactions: list[dict] = []
        self.chat_history: list[dict] = []

    def send_card(self, card: dict, **kwargs) -> dict:
        self.sent_cards.append((card, kwargs))
        return {"chat_id": "oc_bot", "message_id": f"om_card_{len(self.sent_cards)}"}

    def patch_card_message(self, message_id: str, card: dict, **_kwargs) -> dict:
        self.patched_cards.append((message_id, card))
        return {"message_id": message_id}

    def list_chat_messages(self, _chat_id: str, **_kwargs) -> list[dict]:
        return self.chat_history

    def send_reply_as_user(
        self,
        *,
        chat_id: str,
        text: str,
        reply_to_message_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        self.sent_replies.append(
            {
                "chat_id": chat_id,
                "text": text,
                "reply_to": reply_to_message_id,
                "idem": idempotency_key,
            }
        )
        return {"message_id": f"om_sent_{len(self.sent_replies)}"}

    def add_reaction_as_user(self, *, message_id: str, emoji_type: str) -> dict:
        self.reactions.append({"message_id": message_id, "emoji_type": emoji_type})
        return {"reaction_id": f"rx_{len(self.reactions)}"}


class FakeT3:
    def __init__(self) -> None:
        self.launched: list[dict] = []

    def start_thread(self, **kwargs) -> T3LaunchResult:
        self.launched.append(kwargs)
        return T3LaunchResult(
            thread_id=f"th_{len(self.launched)}",
            link=f"https://app.t3.codes/threads/e/th_{len(self.launched)}",
            run_id="run:1",
            reused=False,
        )

    def send_to_thread(self, **kwargs) -> T3LaunchResult:
        self.launched.append(kwargs)
        return T3LaunchResult(
            thread_id=kwargs["thread_id"],
            link=kwargs.get("link") or "https://app.t3.codes/threads/e/reused",
            run_id="run:2",
            reused=True,
        )


class FakeAgy:
    def rewrite_draft(self, **kwargs) -> DraftOutput:
        return DraftOutput(
            summary="已按指令重写",
            draft_reply=f"好的，已按「{kwargs['user_instruction']}」调整回复",
            alt_reply="",
            confidence="high",
            missing_info="",
            evidence=[],
        )


class FakeKB:
    def search(self, query: str, *, top_k: int = 8, allow_live_fallback: bool = True) -> list[dict]:
        return [
            {
                "doc_id": "doc_openclaw",
                "title": "OpenClaw 飞书接入配置指南",
                "owner_name": "王明",
                "source_type": "wiki",
                "space_name": "AI应用",
                "url": "https://example.feishu.cn/wiki/doc_openclaw",
                "snippet": f"命中关键词：{query}",
                "score": 12.5,
            }
        ][:top_k]


def test_single_live_card_reuse_and_intervening_threshold(tmp_path: Path):
    cfg = _make_cfg(tmp_path, max_intervening=2)
    db = StateDB(cfg.db_file)
    lark = FakeLark()
    sender = DraftSender(cfg, db, lark)

    # 1. First draft for 李华 -> sends a fresh card with console link
    d1 = db.create_draft(
        chat_id="oc_lh",
        peer_open_id="ou_lh",
        peer_name="李华",
        chat_app_link="https://applink/zy",
        source_last_msg_id="om_1",
        source_last_msg_time="2026-12-09 10:30",
        source_last_msg_ts=1796783400.0,
        source_messages=[{"create_time": "2026-12-09 10:30", "content": "看图任务帮看下", "msg_type": "text"}],
        topic_summary="看图任务排查",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好的，我看一下",
    )
    sender.notify_pending_draft(d1)
    assert len(lark.sent_cards) == 1
    assert len(lark.patched_cards) == 0
    first_card_id = db.get_draft(d1.id).approval_message_id
    assert first_card_id == "om_card_1"
    card_json = json.dumps(lark.sent_cards[0][0], ensure_ascii=False)
    assert "http://192.0.2.10:8795/?chat=oc_lh" in card_json

    # 2. Follow-up draft for 李华 while 0 other cards intervened -> patches om_card_1 in-place!
    reusable = db.get_reusable_live_card_for_chat("oc_lh", max_age_minutes=120, max_intervening_cards=2)
    assert reusable is not None and reusable["approval_message_id"] == "om_card_1"
    db.supersede_pending_drafts_for_chat("oc_lh")
    d2 = db.create_draft(
        chat_id="oc_lh",
        peer_open_id="ou_lh",
        peer_name="李华",
        chat_app_link="https://applink/zy",
        source_last_msg_id="om_2",
        source_last_msg_time="2026-12-09 10:32",
        source_last_msg_ts=1796783520.0,
        source_messages=[
            {"create_time": "2026-12-09 10:30", "content": "看图任务帮看下", "msg_type": "text"},
            {"create_time": "2026-12-09 10:32", "content": "补充：重跑时好时坏", "msg_type": "text"},
        ],
        topic_summary="看图任务补充线索",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好，我一并看下",
    )
    sender.notify_pending_draft(d2, allow_reuse_live_card=True, reuse_live_card=reusable)
    assert len(lark.sent_cards) == 1  # No duplicate card!
    assert len(lark.patched_cards) == 1
    assert lark.patched_cards[0][0] == "om_card_1"
    assert db.get_draft(d2.id).approval_message_id == "om_card_1"

    # 3. Three other chats' cards intervene (> max_intervening=2) -> next draft for 李华 sends a new card
    for idx in range(3):
        other = db.create_draft(
            chat_id=f"oc_other_{idx}",
            peer_open_id=f"ou_other_{idx}",
            peer_name=f"同事{idx}",
            chat_app_link=f"https://applink/o{idx}",
            source_last_msg_id=f"om_o_{idx}",
            source_last_msg_time="2026-12-09 10:35",
            source_last_msg_ts=1796783700.0 + idx,
            source_messages=[{"create_time": "2026-12-09 10:35", "content": "hi", "msg_type": "text"}],
            topic_summary=f"其他事{idx}",
            urgency="normal",
            confidence="high",
            summary="",
            draft_reply="好的",
        )
        sender.notify_pending_draft(other)

    reusable_after_buried = db.get_reusable_live_card_for_chat("oc_lh", max_age_minutes=120, max_intervening_cards=2)
    assert reusable_after_buried is None


def test_web_console_api_end_to_end_and_auth(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    db = StateDB(cfg.db_file)
    lark = FakeLark()
    t3 = FakeT3()
    agy = FakeAgy()
    kb = FakeKB()
    sender = DraftSender(cfg, db, lark, t3=t3)

    d1 = db.create_draft(
        chat_id="oc_lh",
        peer_open_id="ou_lh",
        peer_name="李华",
        chat_app_link="https://applink/zy",
        source_last_msg_id="om_lh_1",
        source_last_msg_time="2026-12-09 10:32",
        source_last_msg_ts=1796783520.0,
        source_messages=[{"create_time": "2026-12-09 10:32", "content": "看图任务帮看下", "msg_type": "text"}],
        topic_summary="看图任务效率",
        urgency="high",
        confidence="high",
        summary="需要排查 backend-api 看图任务",
        draft_reply="好的，我看一下",
        t3_task={
            "should_submit": True,
            "action": "new",
            "app_id": "backend-api",
            "app_name": "核心后端 API 服务",
            "t3_project": "/workspace/backend-api",
            "title": "看图任务排查",
            "prompt": "排查看图效率",
            "reason": "归属 backend-api",
        },
    )
    sender.notify_pending_draft(d1)

    d2 = db.create_draft(
        chat_id="oc_zq",
        peer_open_id="ou_zq",
        peer_name="赵强",
        chat_app_link="https://applink/zk",
        source_last_msg_id="om_zq_1",
        source_last_msg_time="2026-12-09 10:20",
        source_last_msg_ts=1796782800.0,
        source_messages=[{"create_time": "2026-12-09 10:20", "content": "OpenClaw 飞书怎么配？", "msg_type": "text"}],
        topic_summary="OpenClaw 配置",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="发你文档看下",
    )
    sender.notify_pending_draft(d2)

    app = create_web_app(cfg, db, sender, agy, scanner=None, kb=kb)
    client = TestClient(app)

    # Health & HTML
    r_health = client.get("/healthz")
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True

    r_html = client.get("/")
    assert r_html.status_code == 200
    assert "飞书智能回复台" in r_html.text

    # Overview & sessions grouped by chat_id
    r_ov = client.get("/api/overview")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert ov["counts"]["actionable"] == 2
    assert ov["counts"]["all"] == 2

    r_sess = client.get("/api/sessions")
    assert r_sess.status_code == 200
    sessions = r_sess.json()["sessions"]
    assert len(sessions) == 2
    assert {s["chat_id"] for s in sessions} == {"oc_lh", "oc_zq"}

    # Session detail
    r_det = client.get("/api/sessions/oc_lh")
    assert r_det.status_code == 200
    detail = r_det.json()
    assert detail["peer_name"] == "李华"
    assert len(detail["drafts"]) == 1

    # Inline KB search
    r_kb = client.get("/api/kb/search?q=OpenClaw")
    assert r_kb.status_code == 200
    assert r_kb.json()["results"][0]["url"] == "https://example.feishu.cn/wiki/doc_openclaw"

    # Submit T3 + send interim reply from Web Console
    r_t3 = client.post(
        f"/api/drafts/{d1.id}/t3",
        json={"extra_note": "顺便查下缓存", "also_send": True, "reply_text": "好，我马上去看"},
    )
    assert r_t3.status_code == 200
    body_t3 = r_t3.json()
    assert body_t3["ok"] is True
    assert body_t3["thread_id"] == "th_1"
    assert body_t3["send_result"]["ok"] is True
    assert lark.sent_replies[-1]["text"] == "好，我马上去看"
    assert db.get_draft(d1.id).t3_watch_state == "watching"

    # Async AI rewrite on d2
    r_rw = client.post(
        f"/api/drafts/{d2.id}/rewrite",
        json={"instruction": "更口语一点", "previous_draft": "发你文档看下"},
    )
    assert r_rw.status_code == 200
    for _ in range(30):
        if db.get_draft(d2.id).version >= 2:
            break
        time.sleep(0.05)
    assert "更口语一点" in db.get_draft(d2.id).draft_reply

    # React Get on d2
    r_rx = client.post(f"/api/drafts/{d2.id}/react", json={"emoji": "Get"})
    assert r_rx.status_code == 200
    assert r_rx.json()["ok"] is True
    assert lark.reactions[-1]["emoji_type"] == "Get"

    # Auth enforcement when access_token is configured (TestClient client.host is 'testclient' != 127.0.0.1)
    cfg_auth = _make_cfg(tmp_path, access_token="secret-xyz")
    app_auth = create_web_app(cfg_auth, db, sender, agy, scanner=None, kb=kb)
    client_auth = TestClient(app_auth)
    assert client_auth.get("/api/overview").status_code == 401
    assert client_auth.get("/api/overview?token=secret-xyz").status_code == 200
    assert client_auth.get("/api/overview", headers={"X-Copilot-Token": "secret-xyz"}).status_code == 200


def test_scanner_reconciles_stale_pending_draft_after_manual_reply_and_peer_closing(tmp_path: Path):
    from feishu_dm_copilot.agy_engine import TriageOutput
    from feishu_dm_copilot.scanner import DMScanner

    cfg = _make_cfg(tmp_path)
    db = StateDB(cfg.db_file)
    lark = FakeLark()
    sender = DraftSender(cfg, db, lark)

    # Old pending draft from 18:28
    old_draft = db.create_draft(
        chat_id="oc_lf",
        peer_open_id="ou_lf",
        peer_name="林芳",
        chat_app_link="https://applink/wj",
        source_last_msg_id="om_1828",
        source_last_msg_time="2026-12-08 18:28",
        source_last_msg_ts=1796725680.0,
        source_messages=[{"create_time": "2026-12-08 18:28", "content": "同步失败", "msg_type": "text"}],
        topic_summary="同步失败",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="我看下",
    )
    sender.notify_pending_draft(old_draft)

    # User replied manually at 18:35, then peer sent closing "成功啦！" at 18:40
    lark.chat_history = [
        {
            "message_id": "om_1840",
            "create_time": "2026-12-08 18:40",
            "deleted": False,
            "msg_type": "text",
            "content": "成功啦！",
            "sender": {"id": "ou_lf", "name": "林芳", "sender_type": "user"},
        },
        {
            "message_id": "om_1835",
            "create_time": "2026-12-08 18:35",
            "deleted": False,
            "msg_type": "text",
            "content": "选下级子文件夹试试",
            "sender": {"id": "ou_me", "name": "王明", "sender_type": "user"},
        },
        {
            "message_id": "om_1828",
            "create_time": "2026-12-08 18:28",
            "deleted": False,
            "msg_type": "text",
            "content": "同步失败",
            "sender": {"id": "ou_lf", "name": "林芳", "sender_type": "user"},
        },
    ]

    class NoReplyAgy:
        def triage(self, **_kwargs) -> TriageOutput:
            return TriageOutput(
                needs_reply=False,
                needs_investigation=False,
                urgency="low",
                topic_summary="同步成功反馈",
                reason="对方回复成功啦，无需再回",
                quick_draft="",
                investigation_hints="",
            )

    scanner = DMScanner(cfg, db, lark, NoReplyAgy(), sender)
    scanner._discover_candidate_chats = lambda _now: {  # type: ignore[method-assign]
        "oc_lf": {"peer_open_id": "ou_lf", "peer_name": "林芳", "chat_app_link": "https://applink/wj"}
    }
    scanner._discover_group_at_me_chats = lambda _now: {}  # type: ignore[method-assign]
    stats = scanner.scan_once(respect_debounce=False)
    assert stats.skipped_no_reply_needed == 1
    assert db.get_draft(old_draft.id).status == "superseded"


def test_manual_t3_handoff_from_card_and_web_when_ai_did_not_propose(tmp_path: Path):
    from feishu_dm_copilot.card_builder import build_pending_card

    cfg = _make_cfg(tmp_path)
    db = StateDB(cfg.db_file)
    lark = FakeLark()
    t3 = FakeT3()
    agy = FakeAgy()
    kb = FakeKB()
    sender = DraftSender(cfg, db, lark, t3=t3)

    # Draft WITHOUT an AI-proposed t3_task
    d = db.create_draft(
        chat_id="oc_manual",
        peer_open_id="ou_m",
        peer_name="赵强",
        chat_app_link="https://applink/m",
        source_last_msg_id="om_m1",
        source_last_msg_time="2026-12-09 14:16",
        source_last_msg_ts=1796796960.0,
        source_messages=[
            {"create_time": "2026-12-09 14:16", "content": "网关超时和自动切换供应商怎么配？", "msg_type": "text"}
        ],
        topic_summary="网关超时与供应商切换",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好的，我看下",
    )

    # 1. Feishu card shows dedicated manual T3 button & aligned input prompt
    card = build_pending_card(d, interactive_mode="card_callback", t3_enabled=True)
    card_s = json.dumps(card, ensure_ascii=False)
    assert "交 T3 处理（带上指令）" in card_s
    assert "点「交 T3 处理」则带给 T3 Code" in card_s

    # 2. Web Console session detail exposes owned_apps & supports manual T3 submit with custom instruction
    app = create_web_app(cfg, db, sender, agy, scanner=None, kb=kb)
    client = TestClient(app)
    det = client.get("/api/sessions/oc_manual").json()
    assert det["t3_enabled"] is True
    assert len(det["owned_apps"]) == 1
    assert det["owned_apps"][0]["id"] == "backend-api"

    r_t3 = client.post(
        f"/api/drafts/{d.id}/t3",
        json={"app_id": "backend-api", "extra_note": "先查下当前超时配置并起草切换方案"},
    )
    assert r_t3.status_code == 200
    assert r_t3.json()["ok"] is True
    assert len(t3.launched) == 1
    assert "先查下当前超时配置并起草切换方案" in t3.launched[0]["prompt"]
    assert "网关超时和自动切换供应商怎么配" in t3.launched[0]["prompt"]
    assert db.get_draft(d.id).t3_watch_state == "watching"


def test_direct_edit_t3_prompt_and_ai_adjust_t3_task(tmp_path: Path):
    from feishu_dm_copilot.card_builder import build_pending_card

    cfg = _make_cfg(tmp_path)
    db = StateDB(cfg.db_file)
    lark = FakeLark()
    t3 = FakeT3()
    kb = FakeKB()
    sender = DraftSender(cfg, db, lark, t3=t3)

    class AdjustAgy(FakeAgy):
        def adjust_t3_task(self, **kwargs) -> dict:
            return {
                "should_submit": True,
                "action": "new",
                "app_id": "backend-api",
                "app_name": "核心后端 API 服务",
                "t3_project": "/workspace/backend-api",
                "title": "只查 502 日志不改代码",
                "prompt": f"按用户要求调整后的任务：{kwargs['user_instruction']}",
                "reason": "已按用户指令调整",
            }

    agy = AdjustAgy()
    d = db.create_draft(
        chat_id="oc_adj",
        peer_open_id="ou_adj",
        peer_name="李华",
        chat_app_link="https://applink/adj",
        source_last_msg_id="om_adj1",
        source_last_msg_time="2026-12-09 14:30",
        source_last_msg_ts=1796797800.0,
        source_messages=[{"create_time": "2026-12-09 14:30", "content": "服务 502 帮看下", "msg_type": "text"}],
        topic_summary="服务 502 排查",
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
            "title": "排查 502 并修复代码",
            "prompt": "原 AI 生成的不满意提示词：直接修改线上代码并重启服务。",
            "reason": "归属 backend-api",
        },
    )

    # 1. Feishu card renders editable t3_prompt_v1 input and btn_t3_adjust
    card = build_pending_card(d, interactive_mode="card_callback", t3_enabled=True)
    card_s = json.dumps(card, ensure_ascii=False)
    assert "t3_prompt_v1" in card_s
    assert "btn_t3_adjust" in card_s

    # 2. Web API /t3-adjust revises ONLY t3_task without submitting or altering draft_reply
    app = create_web_app(cfg, db, sender, agy, scanner=None, kb=kb)
    client = TestClient(app)
    r_adj = client.post(
        f"/api/drafts/{d.id}/t3-adjust",
        json={"instruction": "不要改代码，只查 502 日志原因"},
    )
    assert r_adj.status_code == 200
    assert r_adj.json()["ok"] is True
    refreshed = db.get_draft(d.id)
    assert refreshed.draft_reply == "好的，我看一下"
    assert "只查 502 日志原因" in refreshed.t3_task["prompt"]
    assert len(t3.launched) == 0  # Not submitted yet!

    # 3. Direct-edited override_prompt replaces AI prompt completely on submit
    r_sub = client.post(
        f"/api/drafts/{d.id}/t3",
        json={
            "app_id": "backend-api",
            "prompt": "我手工改好的精确 T3 任务：仅检查 nginx access.log 与 worker 内存峰值。",
        },
    )
    assert r_sub.status_code == 200
    assert r_sub.json()["ok"] is True
    assert len(t3.launched) == 1
    assert "我手工改好的精确 T3 任务" in t3.launched[0]["prompt"]
    assert "不满意提示词" not in t3.launched[0]["prompt"]


def test_live_card_reuse_respects_original_card_position_and_zero_intervening(tmp_path: Path):
    """If another peer's card was sent below an earlier card (intervening >= 1), reusing the old card
    must be blocked even after a chain of prior reuses so new drafts pop a fresh card at bottom."""
    cfg = _make_cfg(tmp_path, max_intervening=0)
    db = StateDB(cfg.db_file)
    lark = FakeLark()
    sender = DraftSender(cfg, db, lark, t3=FakeT3())

    # 1. Peer A draft #1 creates card om_card_1 at the bottom
    a1 = db.create_draft(
        chat_id="oc_a",
        peer_open_id="ou_a",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_a1",
        source_last_msg_time="2026-12-16 11:46",
        source_last_msg_ts=1797392760.0,
        source_messages=[{"create_time": "11:46", "content": "问题1"}],
        topic_summary="问题1",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好的",
    )
    assert sender.notify_pending_draft(a1) is False
    assert db.get_draft(a1.id).approval_message_id == "om_card_1"

    # 2. Peer A draft #2 arrives immediately with ZERO intervening cards -> reuses om_card_1 in-place
    a2 = db.create_draft(
        chat_id="oc_a",
        peer_open_id="ou_a",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_a2",
        source_last_msg_time="2026-12-16 11:48",
        source_last_msg_ts=1797392880.0,
        source_messages=[{"create_time": "11:48", "content": "补充一句"}],
        topic_summary="补充一句",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好的收到",
    )
    assert sender.notify_pending_draft(a2) is True
    assert db.get_draft(a2.id).approval_message_id == "om_card_1"

    # 3. Peer B draft #3 creates om_card_2 BELOW om_card_1
    b1 = db.create_draft(
        chat_id="oc_b",
        peer_open_id="ou_b",
        peer_name="陈明",
        chat_app_link="",
        source_last_msg_id="om_b1",
        source_last_msg_time="2026-12-16 13:51",
        source_last_msg_ts=1797400260.0,
        source_messages=[{"create_time": "13:51", "content": "另一个问题"}],
        topic_summary="另一个问题",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好的",
    )
    assert sender.notify_pending_draft(b1) is False
    assert db.get_draft(b1.id).approval_message_id == "om_card_2"

    # 4. Peer A draft #4 arrives after Peer B's card -> MUST NOT silently patch buried om_card_1;
    # MUST send a fresh card om_card_3 at the bottom!
    a3 = db.create_draft(
        chat_id="oc_a",
        peer_open_id="ou_a",
        peer_name="李华",
        chat_app_link="",
        source_last_msg_id="om_a3",
        source_last_msg_time="2026-12-16 15:07",
        source_last_msg_ts=1797404820.0,
        source_messages=[{"create_time": "15:07", "content": "新消息"}],
        topic_summary="新消息",
        urgency="normal",
        confidence="high",
        summary="",
        draft_reply="好，我来弄",
    )
    assert sender.notify_pending_draft(a3) is False
    assert db.get_draft(a3.id).approval_message_id == "om_card_3"


