from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
import tomllib
from zoneinfo import ZoneInfo


@dataclass(slots=True)
class UserConfig:
    open_id: str
    name: str = ""
    bot_open_id: str = ""

    @property
    def effective_bot_open_id(self) -> str:
        """User open_id under the bot app (Feishu open_id is app-scoped)."""
        return self.bot_open_id or self.open_id


@dataclass(slots=True)
class LarkConfig:
    user_profile: str = ""
    bot_profile: str = ""
    notify_as_bot: bool = True

    @property
    def effective_bot_profile(self) -> str:
        return self.bot_profile or self.user_profile


@dataclass(slots=True)
class ApprovalConfig:
    mode: str = "approval_chat"  # "approval_chat" | "card_callback"
    approval_chat_id: str = ""
    poll_interval_seconds: int = 10


@dataclass(slots=True)
class ScheduleConfig:
    timezone: str = "Asia/Shanghai"
    work_days: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4])
    work_start: str = "09:00"
    work_end: str = "20:00"
    work_interval_seconds: int = 600
    off_work_interval_seconds: int = 1800
    debounce_seconds: int = 90
    initial_lookback_hours: int = 4

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def _parse_hhmm(self, value: str) -> time:
        parts = value.strip().split(":")
        return time(int(parts[0]), int(parts[1]))

    def is_work_time(self, now: datetime | None = None) -> bool:
        current = (now or datetime.now(self.tz)).astimezone(self.tz)
        if current.weekday() not in self.work_days:
            return False
        start_t = self._parse_hhmm(self.work_start)
        end_t = self._parse_hhmm(self.work_end)
        now_t = current.time()
        return start_t <= now_t < end_t

    def next_scan_interval(self, now: datetime | None = None) -> int:
        """Return seconds until next scan, capping sleep so we wake promptly at work_start."""
        current = (now or datetime.now(self.tz)).astimezone(self.tz)
        if self.is_work_time(current):
            return max(30, self.work_interval_seconds)

        base = max(60, self.off_work_interval_seconds)
        # If work_start is coming up within `base` seconds on a workday, wake right at work_start.
        start_t = self._parse_hhmm(self.work_start)
        for day_offset in (0, 1):
            candidate_date = (current + timedelta(days=day_offset)).date()
            if candidate_date.weekday() not in self.work_days:
                continue
            boundary = datetime.combine(candidate_date, start_t, tzinfo=self.tz)
            delta = (boundary - current).total_seconds()
            if 5 < delta < base:
                return int(delta)
        return base


@dataclass(slots=True)
class FilterConfig:
    exclude_muted: bool = True
    exclude_muted_groups: bool = False
    enable_group_at_me: bool = True
    include_at_all: bool = False
    allow_users: list[str] = field(default_factory=list)
    deny_users: list[str] = field(default_factory=list)
    allow_groups: list[str] = field(default_factory=list)
    deny_groups: list[str] = field(default_factory=list)
    remind_only_users: list[str] = field(default_factory=list)
    context_message_limit: int = 15
    download_attachments: bool = True


@dataclass(slots=True)
class AntigravityConfig:
    binary: str = "agy"
    workspace: str = ""
    triage_model: str = "gemini-4-hydrogen-low"
    triage_timeout_seconds: int = 90
    research_model: str = "gemini-4-neon-medium"
    research_timeout_seconds: int = 120
    max_concurrency: int = 3
    style_file: str = "style.md"


@dataclass(slots=True)
class StorageConfig:
    db_path: str = "data/state.db"
    attachments_dir: str = "data/attachments"
    uat_warn_before_hours: int = 24


@dataclass(slots=True)
class T3CodeConfig:
    enabled: bool = True
    binary: str = ""
    apps_file: str = "owned_apps.toml"
    default_provider: str = ""
    default_model: str = ""
    watch_poll_seconds: int = 20
    watch_max_hours: int = 6


@dataclass(slots=True)
class KnowledgeBaseConfig:
    enabled: bool = True
    feishu_base_url: str = "https://feishu.cn"
    author_open_ids: list[str] = field(default_factory=list)
    wiki_space_ids: list[str] = field(default_factory=list)
    extra_include_keywords: list[str] = field(default_factory=list)
    extra_stopwords: list[str] = field(default_factory=list)
    topic_sweep_queries: list[str] = field(default_factory=list)
    sync_interval_hours: int = 6
    max_docs_per_author: int = 80
    max_body_chars: int = 2600
    top_k: int = 5
    live_search_fallback: bool = True


@dataclass(slots=True)
class WebConfig:
    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 8795
    public_base_url: str = ""
    access_token: str = ""
    reuse_live_card_minutes: int = 120
    reuse_live_card_max_intervening: int = 4

    def session_url(self, chat_id: str = "") -> str:
        base = (self.public_base_url or f"http://127.0.0.1:{self.port}").rstrip("/")
        params: list[str] = []
        if chat_id:
            params.append(f"chat={chat_id}")
        if self.access_token:
            params.append(f"token={self.access_token}")
        return f"{base}/?{'&'.join(params)}" if params else f"{base}/"


@dataclass(slots=True)
class OwnedApp:
    id: str
    name: str
    t3_project: str
    description: str
    provider: str = ""
    model: str = ""
    worktree: str = ""


@dataclass(slots=True)
class AppConfig:
    root_dir: Path
    user: UserConfig
    lark: LarkConfig
    approval: ApprovalConfig
    schedule: ScheduleConfig
    filter: FilterConfig
    antigravity: AntigravityConfig
    storage: StorageConfig
    t3code: T3CodeConfig = field(default_factory=T3CodeConfig)
    knowledge_base: KnowledgeBaseConfig = field(default_factory=KnowledgeBaseConfig)
    web: WebConfig = field(default_factory=WebConfig)

    def resolve_path(self, raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (self.root_dir / p).resolve()

    @property
    def db_file(self) -> Path:
        return self.resolve_path(self.storage.db_path)

    @property
    def attachments_path(self) -> Path:
        return self.resolve_path(self.storage.attachments_dir)

    @property
    def agy_workspace(self) -> Path:
        raw = (self.antigravity.workspace or "").strip()
        if not raw:
            return self.root_dir
        return Path(raw).expanduser().resolve() if Path(raw).expanduser().is_absolute() else (self.root_dir / raw).resolve()

    @property
    def style_path(self) -> Path:
        return self.resolve_path(self.antigravity.style_file)

    @property
    def apps_path(self) -> Path:
        return self.resolve_path(self.t3code.apps_file)

    @property
    def triage_schema_path(self) -> Path:
        return (self.root_dir / "schemas" / "triage_result.json").resolve()

    @property
    def draft_schema_path(self) -> Path:
        return (self.root_dir / "schemas" / "draft_result.json").resolve()

    def load_owned_apps(self) -> list[OwnedApp]:
        path = self.apps_path
        if not path.exists():
            return []
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        apps: list[OwnedApp] = []
        for item in data.get("apps", []):
            if not isinstance(item, dict) or not item.get("id") or not item.get("t3_project"):
                continue
            apps.append(
                OwnedApp(
                    id=str(item["id"]),
                    name=str(item.get("name") or item["id"]),
                    t3_project=str(item["t3_project"]),
                    description=str(item.get("description") or ""),
                    provider=str(item.get("provider") or ""),
                    model=str(item.get("model") or ""),
                    worktree=str(item.get("worktree") or ""),
                )
            )
        return apps


def load_config(config_path: str | Path) -> AppConfig:
    path = Path(config_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("rb") as fh:
        data = tomllib.load(fh)

    root_dir = path.parent
    user_raw = data.get("user", {})
    if not user_raw.get("open_id"):
        raise ValueError("config.toml missing required [user].open_id")

    approval_raw = data.get("approval", {})
    mode = approval_raw.get("mode", "approval_chat")
    if mode not in ("approval_chat", "card_callback"):
        raise ValueError(f"Unsupported [approval].mode: {mode!r}")

    return AppConfig(
        root_dir=root_dir,
        user=UserConfig(
            open_id=user_raw["open_id"],
            name=user_raw.get("name", ""),
            bot_open_id=user_raw.get("bot_open_id", ""),
        ),
        lark=LarkConfig(**data.get("lark", {})),
        approval=ApprovalConfig(**approval_raw),
        schedule=ScheduleConfig(**data.get("schedule", {})),
        filter=FilterConfig(**data.get("filter", {})),
        antigravity=AntigravityConfig(**data.get("antigravity", {})),
        storage=StorageConfig(**data.get("storage", {})),
        t3code=T3CodeConfig(**data.get("t3code", {})),
        knowledge_base=KnowledgeBaseConfig(**data.get("knowledge_base", {})),
        web=WebConfig(**data.get("web", {})),
    )
