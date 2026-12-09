from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import html
import logging
import re
from typing import Any

from .config import AppConfig
from .db import StateDB
from .lark_client import LarkCLIError, LarkClient

logger = logging.getLogger(__name__)

_EXCLUDE_TITLE_PATTERNS = (
    re.compile(r"日报|周报|个人每日工作总结|每日工作总结|工作周报"),
    re.compile(r"^\d{4}[-._/]\d{2,4}([-._/]\d{2})?$"),
    re.compile(r"复刻对比|对比测试报告|试跑|跑批记录|账单|发票|报销|对公付款|签报|考勤|请假|候选人|面试|简历"),
    re.compile(r"^(副本|草稿|未命名|无标题|测试文档)"),
)

_INCLUDE_TITLE_KEYWORDS = (
    "指南",
    "配置",
    "安装",
    "说明",
    "手册",
    "使用",
    "操作",
    "教程",
    "接入",
    "上线",
    "通知",
    "清单",
    "faq",
    "常见问题",
    "规范",
    "方案",
    "架构",
    "介绍",
    "指引",
    "文档",
    "mcp",
    "skill",
    "codex",
    "claude",
    "网关",
    "客户端",
    "平台",
    "系统",
    "权限",
    "工具",
    "key",
    "api",
    "部署",
    "运维",
    "培训",
    "知识库",
    "代理",
    "vpn",
    "邮箱",
    "飞书",
    "数据库",
    "chatgpt",
    "gemini",
    "deepseek",
    "qwen",
    "模型",
    "docker",
    "wsl",
    "git",
    "脚本",
    "插件",
    "同步",
    "工作区",
    "登录",
    "账号",
    "重置",
    "报错",
    "排查",
    "问题",
    "agent",
)

_TOPIC_SWEEP_QUERIES = (
    "MCP",
    "指南",
    "配置",
    "安装",
    "说明",
    "手册",
    "Skill",
    "工作区",
    "网关",
    "权限",
)

_CHINESE_STOPWORDS = {
    "你好",
    "您好",
    "请问",
    "希望",
    "应该",
    "如何",
    "怎么",
    "怎样",
    "什么",
    "一下",
    "帮我",
    "帮忙",
    "看下",
    "看一下",
    "谢谢",
    "好的",
    "收到",
    "这个",
    "那个",
    "一个",
    "可以",
    "需要",
    "现在",
    "目前",
    "今天",
    "昨天",
    "明天",
    "我们",
    "你们",
    "他们",
    "自己",
    "这里",
    "那里",
    "已经",
    "还是",
    "或者",
    "以及",
    "因为",
    "所以",
    "如果",
    "但是",
    "就是",
    "不是",
    "没有",
    "不能",
    "无法",
    "怎么弄",
    "怎么用",
    "同事",
    "老师",
    "方便",
    "麻烦",
    "咨询",
    "问下",
    "请教",
    "一下哈",
}

_EN_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "this",
    "that",
    "from",
    "http",
    "https",
    "com",
    "cn",
    "www",
    "hi",
    "ok",
    "yes",
    "no",
    "feishu",
    "docx",
    "wiki",
}

_REDACT_PATTERNS = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "<REDACTED_API_KEY>"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._-]{16,}"), r"\1<REDACTED_TOKEN>"),
    (re.compile(r"(?i)((?:api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?)[A-Za-z0-9._-]{12,}"), r"\1<REDACTED>"),
)


def strip_highlight_tags(text: str) -> str:
    clean = re.sub(r"</?h>", "", text or "")
    return html.unescape(clean).strip()


def canonicalize_doc_url(url: str) -> str:
    clean = (url or "").strip()
    if "#" in clean:
        clean = clean.split("#", 1)[0]
    return clean


def redact_sensitive_text(text: str) -> str:
    out = text or ""
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    # Collapse excessive blank lines
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def is_kb_worthy_doc(
    title: str,
    *,
    from_wiki: bool = False,
    extra_keywords: list[str] | tuple[str, ...] | None = None,
) -> bool:
    clean = (title or "").strip()
    if not clean or len(clean) < 2:
        return False
    for pat in _EXCLUDE_TITLE_PATTERNS:
        if pat.search(clean):
            return False
    if from_wiki:
        return True
    low = clean.lower()
    if any(kw in low for kw in _INCLUDE_TITLE_KEYWORDS):
        return True
    if extra_keywords:
        return any(str(kw).strip().lower() in low for kw in extra_keywords if str(kw).strip())
    return False


def extract_query_terms(
    text: str,
    *,
    extra_stopwords: set[str] | list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Extract (english_tokens, chinese_terms) from user chat message(s)."""
    clean = re.sub(r"https?://\S+", " ", text or "")
    clean = re.sub(r"<[^>]+>", " ", clean)
    stop_zh = set(_CHINESE_STOPWORDS)
    extra_stop_list = [str(x).strip() for x in (extra_stopwords or []) if str(x).strip()]
    stop_zh.update(extra_stop_list)

    # 1. English / alphanumeric technical tokens (e.g. mcp, codex, docker, 409, 502)
    en_seen: set[str] = set()
    en_tokens: list[str] = []
    for m in re.findall(r"[A-Za-z][A-Za-z0-9_.-]{1,24}|\b[45]\d{2}\b", clean):
        tok = m.lower().strip("._-")
        if len(tok) < 2 or tok in _EN_STOPWORDS:
            continue
        if tok not in en_seen:
            en_seen.add(tok)
            en_tokens.append(tok)

    # 2. Chinese segments & overlapping 2/3-char terms
    zh_seen: set[str] = set()
    zh_terms: list[str] = []
    # Remove common Chinese filler characters/particles to isolate noun phrases
    stripped = re.sub(r"[，。！？、；：（）()【】\[\]“”\"'‘’\s,.!?;:/\\|—–-]+", " ", clean)
    for sw in extra_stop_list:
        stripped = stripped.replace(sw, " ")
    filler_split = re.split(
        r"(?:您好|你好|请问|麻烦|方便|帮忙|帮我|希望把|希望|把|装到|放到|应该|如何|怎么|怎样|一下哈|一下|哈|吗|呢|啊|吧|的|了|在|是|有|和|与|给|让|用|我|你|您|他|她|这|那)",
        stripped,
    )
    for seg in filler_split:
        for run in re.findall(r"[\u4e00-\u9fff]{2,}", seg):
            if run in stop_zh:
                continue
            if len(run) <= 5 and run not in zh_seen:
                zh_seen.add(run)
                zh_terms.append(run)
            if len(run) >= 3:
                for n in (3, 2):
                    for i in range(0, len(run) - n + 1):
                        sub = run[i : i + n]
                        if sub in stop_zh or sub in zh_seen:
                            continue
                        zh_seen.add(sub)
                        zh_terms.append(sub)

    return en_tokens[:12], zh_terms[:20]


@dataclass(slots=True)
class KBSyncStats:
    scanned_candidates: int = 0
    kept_docs: int = 0
    bodies_fetched: int = 0
    wiki_nodes_indexed: int = 0
    total_kb_docs: int = 0
    errors: int = 0


class TeamKnowledgeBase:
    """Local SQLite index + live author-scoped fallback for team config/operation/system Feishu docs."""

    def __init__(self, config: AppConfig, db: StateDB, lark: LarkClient) -> None:
        self.config = config
        self.db = db
        self.lark = lark

    def _parse_search_item(self, item: dict[str, Any], *, source_tag: str = "author") -> dict[str, Any] | None:
        meta = item.get("result_meta") or {}
        token = str(meta.get("token") or "").strip()
        url = canonicalize_doc_url(str(meta.get("url") or ""))
        title = strip_highlight_tags(str(item.get("title_highlighted") or ""))
        if not token or not url or not title:
            return None
        doc_type = str(meta.get("doc_types") or "").upper()
        if doc_type and doc_type not in {"DOCX", "DOC", "WIKI"}:
            return None
        summary = redact_sensitive_text(strip_highlight_tags(str(item.get("summary_highlighted") or "")))
        return {
            "doc_token": token,
            "url": url,
            "title": title,
            "owner_id": str(meta.get("owner_id") or ""),
            "owner_name": str(meta.get("owner_name") or ""),
            "entity_type": str(item.get("entity_type") or "DOC"),
            "source_tag": source_tag,
            "updated_ts": int(meta.get("update_time") or meta.get("create_time") or 0),
            "updated_iso": str(meta.get("update_time_iso") or meta.get("create_time_iso") or ""),
            "summary": summary[:400],
        }

    def _collect_wiki_space_docs(self, space_id: str, *, max_nodes: int = 60) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        queue: list[tuple[str, int]] = [("", 0)]
        seen_nodes: set[str] = set()

        while queue and len(results) < max_nodes:
            parent_token, depth = queue.pop(0)
            page_token = ""
            for _ in range(3):
                try:
                    data = self.lark.list_wiki_nodes(
                        space_id,
                        parent_node_token=parent_token,
                        page_token=page_token,
                    )
                except LarkCLIError as exc:
                    logger.warning("KB wiki node-list failed for space=%s parent=%s: %s", space_id, parent_token, exc)
                    break

                for node in data.get("nodes") or []:
                    ntok = str(node.get("node_token") or "").strip()
                    if not ntok or ntok in seen_nodes:
                        continue
                    seen_nodes.add(ntok)
                    title = str(node.get("title") or "").strip()
                    obj_type = str(node.get("obj_type") or "").lower()
                    if node.get("has_child") and depth < 2:
                        queue.append((ntok, depth + 1))
                    if obj_type not in {"docx", "doc"} or not title:
                        continue
                    if not is_kb_worthy_doc(title, from_wiki=True):
                        continue
                    base_url = (self.config.knowledge_base.feishu_base_url or "https://feishu.cn").rstrip("/")
                    url = f"{base_url}/wiki/{ntok}"
                    results.append(
                        {
                            "doc_token": ntok,
                            "url": url,
                            "title": title,
                            "owner_id": "",
                            "owner_name": "部门知识库",
                            "entity_type": "WIKI",
                            "source_tag": f"wiki:{space_id}",
                            "updated_ts": int(node.get("obj_edit_time") or 0),
                            "updated_iso": "",
                            "summary": "",
                        }
                    )
                    if len(results) >= max_nodes:
                        break
                if not data.get("has_more") or not data.get("page_token") or len(results) >= max_nodes:
                    break
                page_token = str(data.get("page_token") or "")
        return results

    def sync(self, *, fetch_bodies: bool = True, max_body_fetches: int = 80) -> KBSyncStats:
        stats = KBSyncStats()
        kb_cfg = self.config.knowledge_base
        if not kb_cfg.enabled:
            return stats

        candidates: dict[str, dict[str, Any]] = {}
        authors = list(kb_cfg.author_open_ids)
        per_author_pages = max(1, (int(kb_cfg.max_docs_per_author or 80) + 19) // 20)

        # 1. Recent docs per configured author
        for author_id in authors:
            page_token = ""
            for _ in range(per_author_pages):
                try:
                    data = self.lark.search_docs(
                        query="",
                        creator_ids=[author_id],
                        doc_types=["DOCX", "WIKI"],
                        page_size=20,
                        page_token=page_token,
                    )
                except LarkCLIError as exc:
                    logger.warning("KB author search failed (%s): %s", author_id, exc)
                    stats.errors += 1
                    break

                for raw in data.get("results") or []:
                    stats.scanned_candidates += 1
                    parsed = self._parse_search_item(raw, source_tag="author")
                    if parsed and is_kb_worthy_doc(
                        parsed["title"],
                        from_wiki=False,
                        extra_keywords=kb_cfg.extra_include_keywords,
                    ):
                        candidates.setdefault(parsed["doc_token"], parsed)

                if not data.get("has_more") or not data.get("page_token"):
                    break
                page_token = str(data.get("page_token") or "")

        # 2. Topic sweep across all configured authors to catch older cornerstone guides
        sweep_queries = list(_TOPIC_SWEEP_QUERIES)
        for q in kb_cfg.topic_sweep_queries:
            q_clean = str(q).strip()
            if q_clean and q_clean not in sweep_queries:
                sweep_queries.append(q_clean)
        if authors:
            for topic_kw in sweep_queries:
                try:
                    data = self.lark.search_docs(
                        query=topic_kw,
                        creator_ids=authors,
                        doc_types=["DOCX", "WIKI"],
                        page_size=20,
                    )
                except LarkCLIError as exc:
                    logger.warning("KB topic sweep failed (%s): %s", topic_kw, exc)
                    stats.errors += 1
                    continue
                for raw in data.get("results") or []:
                    stats.scanned_candidates += 1
                    parsed = self._parse_search_item(raw, source_tag="author_topic")
                    if parsed and is_kb_worthy_doc(
                        parsed["title"],
                        from_wiki=False,
                        extra_keywords=kb_cfg.extra_include_keywords,
                    ):
                        existing = candidates.get(parsed["doc_token"])
                        if existing is None or (not existing["summary"] and parsed["summary"]):
                            candidates[parsed["doc_token"]] = parsed

        # 3. Configured department Wiki spaces
        for space_id in kb_cfg.wiki_space_ids:
            wiki_docs = self._collect_wiki_space_docs(space_id, max_nodes=50)
            stats.wiki_nodes_indexed += len(wiki_docs)
            for doc in wiki_docs:
                candidates.setdefault(doc["doc_token"], doc)

        stats.kept_docs = len(candidates)

        # 4. Incremental body fetch for new or updated docs
        to_fetch: list[dict[str, Any]] = []
        for doc in sorted(candidates.values(), key=lambda d: d["updated_ts"], reverse=True):
            existing = self.db.get_kb_doc(doc["doc_token"])
            needs_body = (
                fetch_bodies
                and (
                    existing is None
                    or not (existing.get("content_excerpt") or "").strip()
                    or (doc["updated_ts"] > 0 and doc["updated_ts"] > int(existing.get("updated_ts") or 0))
                )
            )
            if needs_body and len(to_fetch) < max_body_fetches:
                to_fetch.append(doc)
            else:
                self.db.upsert_kb_doc(**doc)

        if to_fetch:
            max_chars = max(500, int(kb_cfg.max_body_chars or 2600))

            def _fetch_one(doc: dict[str, Any]) -> tuple[dict[str, Any], str]:
                try:
                    md = self.lark.fetch_doc_markdown(doc["url"], timeout=35)
                    clean_md = redact_sensitive_text(md)
                    return doc, clean_md[:max_chars]
                except LarkCLIError as exc:
                    logger.debug("KB body fetch failed for %s (%s): %s", doc["title"], doc["url"], exc)
                    return doc, ""

            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="kb-fetch") as pool:
                futures = [pool.submit(_fetch_one, d) for d in to_fetch]
                for fut in as_completed(futures):
                    doc, excerpt = fut.result()
                    if excerpt:
                        stats.bodies_fetched += 1
                    self.db.upsert_kb_doc(content_excerpt=excerpt, **doc)

        stats.total_kb_docs = self.db.count_kb_docs()
        self.db.set_meta("kb_last_sync_at", datetime.now(self.config.schedule.tz).isoformat(timespec="seconds"))
        logger.info(
            "KB sync done: scanned=%d kept=%d bodies_fetched=%d wiki=%d total=%d errors=%d",
            stats.scanned_candidates,
            stats.kept_docs,
            stats.bodies_fetched,
            stats.wiki_nodes_indexed,
            stats.total_kb_docs,
            stats.errors,
        )
        return stats

    def _score_doc(
        self,
        doc: dict[str, Any],
        en_tokens: list[str],
        zh_terms: list[str],
        now_ts: float,
    ) -> tuple[float, list[str]]:
        title_low = (doc.get("title") or "").lower()
        body_low = ((doc.get("summary") or "") + "\n" + (doc.get("content_excerpt") or "")).lower()

        score = 0.0
        matched: list[str] = []

        for tok in en_tokens:
            # Word-boundary-friendly match for short English tokens
            in_title = bool(re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", title_low))
            in_body = bool(re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", body_low))
            if in_title:
                score += 14.0
                matched.append(tok)
            elif in_body:
                score += 6.5
                matched.append(tok)

        for term in zh_terms:
            in_title = term in title_low
            in_body = term in body_low
            if in_title:
                score += 7.5 if len(term) >= 3 else 4.5
                matched.append(term)
            elif in_body:
                score += 3.0 if len(term) >= 3 else 1.5
                matched.append(term)

        if not matched:
            return 0.0, []

        # Coverage multiplier rewards docs matching multiple distinct concepts from the question
        unique_hits = len(set(matched))
        if unique_hits >= 2:
            score *= 1.0 + min(1.2, 0.35 * (unique_hits - 1))

        # Slight recency and owner tie-break boost
        updated_ts = int(doc.get("updated_ts") or 0)
        if updated_ts > 0:
            age_days = max(0.0, (now_ts - updated_ts) / 86400.0)
            if age_days <= 30:
                score += 1.5
            elif age_days <= 180:
                score += 0.8
        if doc.get("owner_id") and doc.get("owner_id") == self.config.user.open_id:
            score += 0.8

        return score, matched[:6]

    def search(
        self,
        query_text: str,
        *,
        top_k: int | None = None,
        allow_live_fallback: bool | None = None,
    ) -> list[dict[str, Any]]:
        kb_cfg = self.config.knowledge_base
        if not kb_cfg.enabled:
            return []

        extra_sw = list(kb_cfg.extra_stopwords)
        if self.config.user.name:
            extra_sw.append(self.config.user.name)
        en_tokens, zh_terms = extract_query_terms(query_text, extra_stopwords=extra_sw)
        if not en_tokens and not zh_terms:
            return []

        limit = max(1, int(top_k or kb_cfg.top_k or 5))
        now_ts = datetime.now(timezone.utc).timestamp()

        docs = self.db.list_kb_docs(limit=1000)
        scored: list[tuple[float, list[str], dict[str, Any]]] = []
        for doc in docs:
            sc, matched = self._score_doc(doc, en_tokens, zh_terms, now_ts)
            if sc >= 8.0:
                scored.append((sc, matched, doc))

        scored.sort(key=lambda item: (item[0], int(item[2].get("updated_ts") or 0)), reverse=True)
        top_score = scored[0][0] if scored else 0.0

        use_live = kb_cfg.live_search_fallback if allow_live_fallback is None else allow_live_fallback
        if use_live and kb_cfg.author_open_ids and (top_score < 22.0 or len(scored) < 2):
            live_parts = en_tokens[:3] + zh_terms[:2]
            live_query = " ".join(live_parts[:3]).strip()
            if live_query:
                try:
                    data = self.lark.search_docs(
                        query=live_query,
                        creator_ids=list(kb_cfg.author_open_ids),
                        doc_types=["DOCX", "WIKI"],
                        page_size=8,
                    )
                    existing_tokens = {d["doc_token"] for _, _, d in scored}
                    for raw in data.get("results") or []:
                        parsed = self._parse_search_item(raw, source_tag="live_fallback")
                        if not parsed or not is_kb_worthy_doc(
                            parsed["title"],
                            from_wiki=False,
                            extra_keywords=kb_cfg.extra_include_keywords,
                        ):
                            continue
                        self.db.upsert_kb_doc(**parsed)
                        if parsed["doc_token"] in existing_tokens:
                            continue
                        sc, matched = self._score_doc(parsed, en_tokens, zh_terms, now_ts)
                        # Live search returned by Feishu's own full-text index gets a relevance floor
                        eff_score = max(sc, 10.0)
                        scored.append((eff_score, matched or [live_query], parsed))
                        existing_tokens.add(parsed["doc_token"])
                    scored.sort(key=lambda item: (item[0], int(item[2].get("updated_ts") or 0)), reverse=True)
                except LarkCLIError as exc:
                    logger.debug("KB live fallback search failed for %r: %s", live_query, exc)

        results: list[dict[str, Any]] = []
        for sc, matched, doc in scored[:limit]:
            results.append(
                {
                    "doc_token": doc["doc_token"],
                    "url": doc["url"],
                    "title": doc["title"],
                    "owner_name": doc.get("owner_name") or "",
                    "updated_iso": str(doc.get("updated_iso") or "")[:10],
                    "summary": doc.get("summary") or "",
                    "content_excerpt": doc.get("content_excerpt") or "",
                    "score": round(sc, 2),
                    "matched_terms": matched,
                }
            )
        return results

    def search_for_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        top_k: int | None = None,
    ) -> list[dict[str, Any]]:
        """Build query from the latest peer message bundle and retrieve matching team docs."""
        texts = [
            str(m.get("content") or "").strip()
            for m in messages[-4:]
            if str(m.get("content") or "").strip()
        ]
        if not texts:
            return []
        return self.search("\n".join(texts), top_k=top_k)
