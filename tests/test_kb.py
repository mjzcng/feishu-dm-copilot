from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from feishu_dm_copilot.agy_engine import TriageOutput
from feishu_dm_copilot.config import (
    AntigravityConfig,
    AppConfig,
    ApprovalConfig,
    FilterConfig,
    KnowledgeBaseConfig,
    LarkConfig,
    ScheduleConfig,
    StorageConfig,
    UserConfig,
)
from feishu_dm_copilot.db import StateDB
from feishu_dm_copilot.kb import (
    TeamKnowledgeBase,
    is_kb_worthy_doc,
    redact_sensitive_text,
)
from feishu_dm_copilot.scanner import DMScanner
from feishu_dm_copilot.sender import DraftSender


def _cfg(tmp_path: Path) -> AppConfig:
    return AppConfig(
        root_dir=tmp_path,
        user=UserConfig(open_id="ou_me", name="王明"),
        lark=LarkConfig(notify_as_bot=True),
        approval=ApprovalConfig(mode="approval_chat", approval_chat_id="oc_app"),
        schedule=ScheduleConfig(debounce_seconds=30),
        filter=FilterConfig(download_attachments=False),
        antigravity=AntigravityConfig(),
        storage=StorageConfig(db_path=str(tmp_path / "state.db")),
        knowledge_base=KnowledgeBaseConfig(
            enabled=True,
            author_open_ids=["ou_me", "ou_lh"],
            wiki_space_ids=[],
            live_search_fallback=False,
        ),
    )


def test_kb_doc_filter_and_redaction():
    assert is_kb_worthy_doc("各类 MCP 服务") is True
    assert is_kb_worthy_doc("桌面客户端接入统一网关配置说明") is True
    assert is_kb_worthy_doc("demo-mcp MCP 工具清单（v0.3.0）") is True
    assert is_kb_worthy_doc("AI工作日报 - 2026.12.08") is False
    assert is_kb_worthy_doc("1207-1211") is False
    assert is_kb_worthy_doc("智能助手上下文压缩模型与档位专项对比测试报告") is False
    assert is_kb_worthy_doc("VPN 安装指引", from_wiki=True) is True
    assert is_kb_worthy_doc("部门周报汇总", from_wiki=True) is False

    redacted = redact_sensitive_text("key: sk-abc1234567890xyz and Bearer eyJhbGciOiJIUzI1NiJ912345")
    assert "sk-abc1234567890xyz" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ912345" not in redacted
    assert "<REDACTED_API_KEY>" in redacted
    assert "<REDACTED_TOKEN>" in redacted


def test_kb_sync_search_and_scanner_injection(tmp_path: Path):
    cfg = _cfg(tmp_path)
    db = StateDB(cfg.db_file)

    class FakeKBLark:
        def __init__(self):
            self.sent_cards = []
            self.fetch_calls = 0

        def search_docs(self, *, query="", creator_ids=None, **_kwargs):
            if query == "":
                return {
                    "has_more": False,
                    "results": [
                        {
                            "entity_type": "DOC",
                            "title_highlighted": "各类 <h>MCP</h> 服务",
                            "summary_highlighted": "汇总常用外部 MCP 服务安装提示词",
                            "result_meta": {
                                "token": "doc_mcp",
                                "url": "https://example.feishu.cn/docx/doc_mcp_guide_001",
                                "doc_types": "DOCX",
                                "owner_id": "ou_me",
                                "owner_name": "王明",
                                "update_time": 1796054587,
                                "update_time_iso": "2026-12-01T00:03:07+08:00",
                            },
                        },
                        {
                            "entity_type": "DOC",
                            "title_highlighted": "AI工作日报 - 2026.12.08",
                            "summary_highlighted": "",
                            "result_meta": {
                                "token": "doc_daily",
                                "url": "https://example.feishu.cn/docx/doc_daily_001",
                                "doc_types": "DOCX",
                                "owner_id": "ou_me",
                                "owner_name": "王明",
                                "update_time": 1796738337,
                                "update_time_iso": "2026-12-08T21:58:57+08:00",
                            },
                        },
                        {
                            "entity_type": "DOC",
                            "title_highlighted": "桌面客户端接入统一网关配置说明",
                            "summary_highlighted": "桌面客户端配置 models.json",
                            "result_meta": {
                                "token": "doc_wb",
                                "url": "https://example.feishu.cn/docx/doc_gateway_cfg_002",
                                "doc_types": "DOCX",
                                "owner_id": "ou_me",
                                "owner_name": "王明",
                                "update_time": 1796719111,
                                "update_time_iso": "2026-12-08T16:38:31+08:00",
                            },
                        },
                    ],
                }
            return {"has_more": False, "results": []}

        def fetch_doc_markdown(self, url, **_kwargs):
            self.fetch_calls += 1
            if "doc_mcp_guide_001" in url:
                return "# 各类 MCP 服务\n\n## Data MCP\n把下方提示词发给 Codex 客户端自动安装 Data MCP，装完重启客户端即可。"
            return "# 桌面客户端配置说明\n通过 models.json 配置统一网关。"

        def list_p2p_chats(self, **_kwargs):
            return [{"chat_id": "oc_zq", "name": "赵强", "p2p_target_id": "ou_zq", "chat_app_link": "https://a/zk"}]

        def search_p2p_messages(self, **_kwargs):
            return [{"chat_id": "oc_zq", "sender": {"id": "ou_zq", "name": "赵强"}, "deleted": False}]

        def list_chat_messages(self, chat_id, **_kwargs):
            return [
                {
                    "message_id": "om_zq_1",
                    "create_time": "2026-12-09 09:50:00",
                    "msg_type": "text",
                    "content": "你好，希望把Data MCP 装到客户端的codex，应该如何操作哈",
                    "deleted": False,
                    "sender": {"id": "ou_zq", "name": "赵强", "sender_type": "user"},
                }
            ]

        def send_card(self, card, **kwargs):
            self.sent_cards.append((card, kwargs))
            return {"chat_id": "oc_app", "message_id": "om_card_1"}

    lark = FakeKBLark()
    kb = TeamKnowledgeBase(cfg, db, lark)
    sync_stats = kb.sync(fetch_bodies=True)
    assert sync_stats.kept_docs == 2  # Daily report filtered out!
    assert sync_stats.bodies_fetched == 2

    # Second sync with unchanged update_time should NOT re-fetch bodies
    sync_stats2 = kb.sync(fetch_bodies=True)
    assert sync_stats2.bodies_fetched == 0
    assert lark.fetch_calls == 2

    # Search nails 《各类 MCP 服务》 at #1
    hits = kb.search("你好，希望把Data MCP 装到客户端的codex，应该如何操作哈")
    assert len(hits) >= 1
    assert hits[0]["title"] == "各类 MCP 服务"
    assert "doc_mcp_guide_001" in hits[0]["url"]

    # Casual chitchat returns no spurious docs
    assert kb.search("好的 谢谢") == []

    # Scanner passes KB hits into Stage 1 triage and attaches cited doc to draft evidence
    class KBAwareAgy:
        def __init__(self):
            self.seen_kb_docs = []

        def triage(self, *, kb_docs=None, **_kwargs):
            self.seen_kb_docs = list(kb_docs or [])
            doc_url = self.seen_kb_docs[0]["url"]
            return TriageOutput(
                needs_reply=True,
                needs_investigation=False,
                urgency="normal",
                topic_summary="Codex 安装 Data MCP",
                reason="命中团队知识库《各类 MCP 服务》",
                quick_draft=f"您看下这个文档里的 Data MCP 部分，把提示词发给 Codex 装完重启下就行\n{doc_url}",
                investigation_hints=[],
            )

    agy = KBAwareAgy()
    sender = DraftSender(cfg, db, lark)
    scanner = DMScanner(cfg, db, lark, agy, sender, kb=kb)
    now = datetime(2026, 12, 9, 9, 55, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    stats = scanner.scan_once(now=now)
    assert stats.drafts_created == 1
    assert len(agy.seen_kb_docs) >= 1
    assert agy.seen_kb_docs[0]["title"] == "各类 MCP 服务"

    draft = db.get_draft(stats.created_draft_ids[0])
    assert draft is not None
    assert len(draft.evidence) == 1
    assert "doc_mcp_guide_001" in draft.evidence[0]["url"]
