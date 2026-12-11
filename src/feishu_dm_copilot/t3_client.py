from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from .config import AppConfig

logger = logging.getLogger(__name__)


class T3ClientError(RuntimeError):
    pass


@dataclass(slots=True)
class T3LaunchResult:
    thread_id: str
    link: str
    project_id: str = ""
    run_id: str = ""
    reused: bool = False
    raw: dict[str, Any] | None = None


@dataclass(slots=True)
class T3ThreadState:
    thread_id: str
    title: str
    link: str
    status: str
    latest_run_id: str
    active_run_id: str
    run_count: int
    pending_request_count: int
    pending_background_tasks: list[Any]
    blocked_on_thread_wait: bool
    messages: list[dict[str, Any]]


def extract_completed_conclusion(
    state: T3ThreadState,
    *,
    baseline_run_count: int = 0,
    baseline_latest_run_id: str = "",
    submitted_run_id: str = "",
    collect_from_run_id: str = "",
) -> tuple[str, str]:
    """Classify watched T3 thread state as ('running'|'waiting'|'failed'|'completed', conclusion_text).

    When multiple turns were coalesced into the same thread, waits for `submitted_run_id` (the latest turn)
    to finish, then collects assistant outputs starting from `collect_from_run_id` (the earliest turn) onward.
    """
    status = (state.status or "").strip().lower()

    if state.pending_request_count > 0 or status == "waiting":
        return ("waiting", "")

    if (
        status in {"preparing", "queued", "starting", "running"}
        or bool(state.active_run_id)
        or bool(state.pending_background_tasks)
        or state.blocked_on_thread_wait
    ):
        return ("running", "")

    assistant_msgs = [
        m for m in state.messages
        if isinstance(m, dict)
        and str(m.get("role") or "") == "assistant"
        and str(m.get("text") or "").strip()
    ]

    # When a queued follow-up run (`submitted_run_id`, e.g. ordinal:2) is promoted to steer the
    # active run (`collect_from_run_id` / `baseline_latest_run_id`, e.g. ordinal:1) via UI "立即提交",
    # T3 moves its message into ordinal:1 and marks the empty ordinal:2 placeholder as `cancelled`.
    # Once ordinal:1 finishes, `thread.status` may still reflect latestRunId (ordinal:2) = `cancelled`
    # even though ordinal:1 completed with a full assistant conclusion.
    promoted_steer_completed = False
    if status == "cancelled" and submitted_run_id:
        anchor = collect_from_run_id or baseline_latest_run_id
        if anchor and anchor != submitted_run_id:
            submitted_has_any_msg = any(
                isinstance(m, dict) and str(m.get("runId") or "") == submitted_run_id
                for m in state.messages
            )
            anchor_has_assistant = any(
                str(m.get("runId") or "") == anchor
                for m in assistant_msgs
            )
            if not submitted_has_any_msg and anchor_has_assistant:
                promoted_steer_completed = True

    if status in {"failed", "interrupted", "cancelled", "rolled_back"} and not promoted_steer_completed:
        return ("failed", "")

    # Ensure a new run beyond the submission baseline actually completed
    has_submitted_assistant = bool(
        submitted_run_id
        and any(str(m.get("runId") or "") == submitted_run_id for m in assistant_msgs)
    )
    has_newer_run = (
        promoted_steer_completed
        or state.run_count > baseline_run_count
        or (bool(state.latest_run_id) and state.latest_run_id != baseline_latest_run_id)
        or has_submitted_assistant
    )
    if not has_newer_run:
        return ("running", "")

    if status not in {"completed", "idle", ""} and not promoted_steer_completed:
        return ("running", "")

    if not assistant_msgs:
        return ("running", "")

    # Prefer assistant messages from collect_from_run_id (earliest coalesced turn) or submitted_run_id onward
    selected: list[str] = []
    anchor_run_id = (
        collect_from_run_id
        or (baseline_latest_run_id if promoted_steer_completed else submitted_run_id)
    )
    if anchor_run_id:
        start_idx = next(
            (i for i, m in enumerate(assistant_msgs) if str(m.get("runId") or "") == anchor_run_id),
            None,
        )
        if start_idx is not None:
            selected = [str(m.get("text") or "").strip() for m in assistant_msgs[start_idx:]]

    if not selected and submitted_run_id and submitted_run_id != anchor_run_id:
        start_idx = next(
            (i for i, m in enumerate(assistant_msgs) if str(m.get("runId") or "") == submitted_run_id),
            None,
        )
        if start_idx is not None:
            selected = [str(m.get("text") or "").strip() for m in assistant_msgs[start_idx:]]

    if not selected and state.latest_run_id:
        selected = [
            str(m.get("text") or "").strip()
            for m in assistant_msgs
            if str(m.get("runId") or "") == state.latest_run_id
        ]

    if not selected:
        selected = [str(assistant_msgs[-1].get("text") or "").strip()]

    conclusion = "\n\n---\n\n".join(s for s in selected if s).strip()
    if not conclusion:
        return ("running", "")
    return ("completed", conclusion)


def discover_t3_binary(configured: str = "") -> str:
    """Locate the official local T3 Code CLI binary."""
    if configured:
        p = Path(configured).expanduser()
        if p.exists():
            return str(p)
        found = shutil.which(configured)
        if found:
            return found
        raise T3ClientError(f"Configured t3 binary not found: {configured}")

    on_path = shutil.which("t3")
    if on_path:
        return on_path

    runtime_dir = Path.home() / ".t3" / "wsl-runtime"
    if runtime_dir.is_dir():
        candidates = [p for p in runtime_dir.glob("sha256-*/t3") if p.is_file() and os.access(p, os.X_OK)]
        if candidates:
            candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return str(candidates[0])

    raise T3ClientError(
        "Could not locate local `t3` CLI binary in PATH or ~/.t3/wsl-runtime/*/t3"
    )


class T3Client:
    """Wrapper around the official `t3 thread start` CLI for local WSL T3 Code."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def _clean_env(self) -> dict[str, str]:
        env = os.environ.copy()
        for key in (
            "T3_ACP_MCP_ENDPOINT",
            "T3_ACP_MCP_AUTHORIZATION",
            "T3_ACP_MCP_NODE",
            "T3_ACP_MCP_ENTRYPOINT",
        ):
            env.pop(key, None)
        return env

    def start_thread(
        self,
        *,
        project: str,
        title: str,
        prompt: str,
        provider: str = "",
        model: str = "",
        worktree: str = "",
        timeout: int = 45,
    ) -> T3LaunchResult:
        binary = discover_t3_binary(self.config.t3code.binary)
        cmd = [binary, "thread", "start", "--json"]
        if title.strip():
            cmd.extend(["--title", title.strip()[:80]])
        eff_provider = provider or self.config.t3code.default_provider
        eff_model = model or self.config.t3code.default_model
        if eff_provider and eff_model:
            cmd.extend(["--provider", eff_provider, "--model", eff_model])
        elif eff_model:
            cmd.extend(["--model", eff_model])
        if worktree:
            cmd.extend(["--worktree", worktree])
        cmd.extend([project, "-"])

        logger.info("Submitting task to local T3 Code: project=%s title=%s", project, title[:60])
        proc = subprocess.run(
            cmd,
            input=prompt,
            env=self._clean_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            raise T3ClientError(f"t3 thread start failed (exit {proc.returncode}): {(stderr or stdout)[:400]}")

        parsed: dict[str, Any] | None = None
        for candidate in (stdout, *reversed(stdout.splitlines())):
            s = candidate.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue

        if parsed is None:
            # Plain-text fallback: first non-empty line is thread id
            first_line = stdout.splitlines()[0].strip() if stdout else ""
            if not first_line:
                raise T3ClientError("t3 thread start returned empty output")
            return T3LaunchResult(thread_id=first_line, link="", raw={})

        thread_id = str(parsed.get("threadId") or parsed.get("id") or "")
        link = str(parsed.get("link") or parsed.get("url") or "")
        project_id = str(parsed.get("projectId") or "")
        run_id = str(parsed.get("runId") or parsed.get("latestRunId") or "")
        if not thread_id:
            raise T3ClientError(f"t3 thread start JSON missing threadId: {stdout[:300]}")
        return T3LaunchResult(
            thread_id=thread_id,
            link=link,
            project_id=project_id,
            run_id=run_id,
            reused=False,
            raw=parsed,
        )

    def send_to_thread(
        self,
        *,
        thread_id: str,
        prompt: str,
        link: str = "",
        timeout: int = 45,
    ) -> T3LaunchResult:
        """Append a follow-up message to an existing T3 Code thread."""
        binary = discover_t3_binary(self.config.t3code.binary)
        cmd = [binary, "thread", "send", "--json", thread_id, "-"]
        logger.info("Sending follow-up message to existing T3 Code thread: %s", thread_id)
        proc = subprocess.run(
            cmd,
            input=prompt,
            env=self._clean_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            raise T3ClientError(f"t3 thread send failed (exit {proc.returncode}): {(stderr or stdout)[:400]}")

        parsed: dict[str, Any] = {}
        for candidate in (stdout, *reversed(stdout.splitlines())):
            s = candidate.strip()
            if not s.startswith("{"):
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except json.JSONDecodeError:
                continue

        final_id = str(parsed.get("threadId") or parsed.get("id") or thread_id)
        final_link = str(parsed.get("link") or parsed.get("url") or link)
        return T3LaunchResult(
            thread_id=final_id,
            link=final_link,
            project_id=str(parsed.get("projectId") or ""),
            run_id=str(parsed.get("runId") or parsed.get("latestRunId") or ""),
            reused=True,
            raw=parsed,
        )

    def show_thread(
        self,
        thread_id: str,
        *,
        messages: int = 12,
        timeout: int = 15,
    ) -> T3ThreadState:
        """Inspect a T3 Code thread's live run state and latest messages via `t3 thread show --json`."""
        binary = discover_t3_binary(self.config.t3code.binary)
        cmd = [binary, "thread", "show", "--json", "--messages", str(max(1, messages)), thread_id]
        proc = subprocess.run(
            cmd,
            env=self._clean_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            raise T3ClientError(f"t3 thread show failed (exit {proc.returncode}): {(stderr or stdout)[:400]}")

        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise T3ClientError(f"Invalid JSON from t3 thread show: {stdout[:300]}") from exc

        t = parsed.get("thread") if isinstance(parsed, dict) else None
        if not isinstance(t, dict):
            raise T3ClientError(f"Unexpected payload from t3 thread show: {stdout[:300]}")

        raw_msgs = parsed.get("messages")
        msg_list = [m for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
        bg = t.get("pendingBackgroundTasks")
        return T3ThreadState(
            thread_id=str(t.get("threadId") or thread_id),
            title=str(t.get("title") or "").strip(),
            link=str(t.get("link") or "").strip(),
            status=str(t.get("status") or "").strip(),
            latest_run_id=str(t.get("latestRunId") or "").strip(),
            active_run_id=str(t.get("activeRunId") or "").strip(),
            run_count=int(t.get("runCount") or 0),
            pending_request_count=int(t.get("pendingRequestCount") or 0),
            pending_background_tasks=bg if isinstance(bg, list) else [],
            blocked_on_thread_wait=bool(t.get("blockedOnThreadWait")),
            messages=msg_list,
        )

    def list_recent_threads(
        self,
        *,
        project: str,
        app_id: str = "",
        app_name: str = "",
        limit: int = 5,
        max_age_days: int = 7,
        timeout: int = 15,
    ) -> list[dict[str, Any]]:
        """List recent non-subagent threads for one T3 project (newest first)."""
        try:
            binary = discover_t3_binary(self.config.t3code.binary)
        except T3ClientError:
            return []

        cmd = [binary, "thread", "list", "--project", project, "--json"]
        try:
            proc = subprocess.run(
                cmd,
                env=self._clean_env(),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except Exception as exc:
            logger.debug("t3 thread list failed for %s: %s", project, exc)
            return []

        if proc.returncode != 0:
            return []

        stdout = (proc.stdout or "").strip()
        try:
            items = json.loads(stdout)
        except json.JSONDecodeError:
            return []
        if not isinstance(items, list):
            return []

        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        results: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("parentThreadId"):
                continue
            updated_raw = str(item.get("updatedAt") or item.get("createdAt") or "")
            if updated_raw:
                try:
                    dt = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
                    if dt < cutoff:
                        continue
                except ValueError:
                    pass
            tid = str(item.get("threadId") or "")
            if not tid:
                continue
            results.append(
                {
                    "thread_id": tid,
                    "title": str(item.get("title") or "").strip(),
                    "link": str(item.get("link") or "").strip(),
                    "status": str(item.get("status") or ""),
                    "settled": bool(item.get("settled")),
                    "updated_at": updated_raw,
                    "app_id": app_id,
                    "app_name": app_name,
                    "t3_project": project,
                    "same_chat": False,
                }
            )
            if len(results) >= limit:
                break
        return results

    def list_recent_threads_for_owned_apps(
        self,
        *,
        per_project_limit: int = 4,
        max_total: int = 20,
        max_age_days: int = 7,
    ) -> list[dict[str, Any]]:
        if not self.config.t3code.enabled:
            return []
        apps = self.config.load_owned_apps()
        seen_projects: set[str] = set()
        combined: list[dict[str, Any]] = []
        for app in apps:
            if app.t3_project in seen_projects:
                continue
            seen_projects.add(app.t3_project)
            combined.extend(
                self.list_recent_threads(
                    project=app.t3_project,
                    app_id=app.id,
                    app_name=app.name,
                    limit=per_project_limit,
                    max_age_days=max_age_days,
                )
            )
        combined.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return combined[:max_total]
