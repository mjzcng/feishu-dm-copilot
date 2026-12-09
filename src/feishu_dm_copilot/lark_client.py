from __future__ import annotations

from datetime import datetime
import json
import logging
import os
from pathlib import Path
import subprocess
import time
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppConfig

logger = logging.getLogger(__name__)

_NON_RETRYABLE_TOKENS = (
    "missing_scope",
    "permission denied",
    "unauthorized",
    "invalid access token",
    "token_expired",
    "not logged in",
    "no valid",
)


class LarkCLIError(RuntimeError):
    def __init__(self, message: str, payload: dict[str, Any] | None = None, returncode: int = 1) -> None:
        super().__init__(message)
        self.payload = payload or {}
        self.returncode = returncode


def parse_lark_time(raw: Any, tz: ZoneInfo) -> datetime | None:
    """Parse timestamps returned by lark-cli (formatted strings, ISO8601, or epoch s/ms)."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=tz)

    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        val = float(text)
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=tz)

    try:
        dt = datetime.fromisoformat(text)
        return dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)
    except ValueError:
        pass

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    return None


def _looks_like_markdown(text: str) -> bool:
    """Use --markdown only when reply intentionally contains markdown structures."""
    markers = ("```", "**", "\n- ", "\n1. ", "](")
    return any(m in text for m in markers)


class LarkClient:
    def __init__(self, config: AppConfig, binary: str = "lark-cli") -> None:
        self.config = config
        self.binary = binary

    def _base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
        env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
        return env

    def _profile_for(self, identity: str) -> str:
        if identity == "bot":
            return self.config.lark.effective_bot_profile
        return self.config.lark.user_profile

    def _run_json(
        self,
        args: list[str],
        *,
        identity: str | None = None,
        cwd: Path | None = None,
        timeout: int = 60,
        retries: int = 0,
    ) -> dict[str, Any]:
        cmd = [self.binary]
        if identity:
            profile = self._profile_for(identity)
            if profile:
                cmd.extend(["--profile", profile])
        cmd.extend(args)
        if identity and "--as" not in args:
            cmd.extend(["--as", identity])

        attempts = max(1, int(retries) + 1)
        last_err: LarkCLIError | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._run_json_once(cmd, cwd=cwd, timeout=timeout)
            except LarkCLIError as exc:
                last_err = exc
                low_msg = str(exc).lower()
                if attempt >= attempts or any(tok in low_msg for tok in _NON_RETRYABLE_TOKENS):
                    raise
                delay = 1.5 * attempt
                logger.warning(
                    "lark-cli transient error on attempt %d/%d (%s); retrying in %.1fs",
                    attempt,
                    attempts,
                    str(exc)[:180],
                    delay,
                )
                time.sleep(delay)
        assert last_err is not None
        raise last_err

    def _run_json_once(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        timeout: int = 60,
    ) -> dict[str, Any]:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd) if cwd else None,
                env=self._base_env(),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise LarkCLIError(f"lark-cli timed out after {timeout}s: {' '.join(cmd[:5])}", returncode=124) from exc
        except OSError as exc:
            raise LarkCLIError(f"lark-cli failed to execute: {exc}", returncode=127) from exc

        raw_out = (proc.stdout or "").strip()
        raw_err = (proc.stderr or "").strip()
        parsed: dict[str, Any] | None = None
        for candidate in (raw_out, raw_err):
            if not candidate:
                continue
            try:
                obj = json.loads(candidate)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except json.JSONDecodeError:
                # Try last JSON object if stderr/stdout had leading warning lines
                idx = candidate.find("{")
                if idx != -1:
                    try:
                        obj = json.loads(candidate[idx:])
                        if isinstance(obj, dict):
                            parsed = obj
                            break
                    except json.JSONDecodeError:
                        pass

        if proc.returncode != 0:
            err_msg = ""
            if parsed and isinstance(parsed.get("error"), dict):
                err_msg = parsed["error"].get("message") or json.dumps(parsed["error"], ensure_ascii=False)
            else:
                err_msg = raw_err or raw_out or f"lark-cli exited with code {proc.returncode}"
            raise LarkCLIError(err_msg, payload=parsed, returncode=proc.returncode)

        if parsed is None:
            raise LarkCLIError(f"Non-JSON response from lark-cli: {raw_out[:300]}", returncode=proc.returncode)

        # lark-cli auth status returns raw status object without `ok` envelope;
        # all service/shortcut calls return `ok: true/false`.
        if "ok" in parsed and not parsed.get("ok"):
            err = parsed.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise LarkCLIError(msg or "lark-cli returned ok=false", payload=parsed, returncode=proc.returncode)

        return parsed

    def auth_status(self) -> dict[str, Any]:
        cmd = ["auth", "status", "--json"]
        profile = self.config.lark.user_profile
        if profile:
            cmd = ["--profile", profile, *cmd]
        return self._run_json(cmd, identity=None, timeout=20, retries=1)

    def list_p2p_chats(self, *, exclude_muted: bool = True, page_size: int = 50) -> list[dict[str, Any]]:
        args = [
            "im",
            "+chat-list",
            "--types",
            "p2p",
            "--sort",
            "active_time",
            "--page-size",
            str(min(max(page_size, 1), 100)),
            "--format",
            "json",
        ]
        if exclude_muted:
            args.append("--exclude-muted")
        res = self._run_json(args, identity="user", timeout=45, retries=2)
        return list((res.get("data") or {}).get("chats") or [])

    def list_group_chats(self, *, exclude_muted: bool = True, page_size: int = 100) -> list[dict[str, Any]]:
        args = [
            "im",
            "+chat-list",
            "--types",
            "group",
            "--sort",
            "active_time",
            "--page-size",
            str(min(max(page_size, 1), 100)),
            "--format",
            "json",
        ]
        if exclude_muted:
            args.append("--exclude-muted")
        res = self._run_json(args, identity="user", timeout=45, retries=2)
        return list((res.get("data") or {}).get("chats") or [])

    def search_p2p_messages(
        self,
        *,
        start_iso: str,
        end_iso: str | None = None,
        page_limit: int = 5,
    ) -> list[dict[str, Any]]:
        args = [
            "im",
            "+messages-search",
            "--query",
            "",
            "--chat-type",
            "p2p",
            "--exclude-sender-type",
            "bot",
            "--start",
            start_iso,
            "--page-size",
            "50",
            "--page-limit",
            str(page_limit),
            "--no-reactions",
            "--format",
            "json",
        ]
        if end_iso:
            args.extend(["--end", end_iso])
        res = self._run_json(args, identity="user", timeout=60, retries=2)
        return list((res.get("data") or {}).get("messages") or [])

    def search_group_at_me_messages(
        self,
        *,
        start_iso: str,
        end_iso: str | None = None,
        page_limit: int = 5,
    ) -> list[dict[str, Any]]:
        args = [
            "im",
            "+messages-search",
            "--query",
            "",
            "--chat-type",
            "group",
            "--is-at-me",
            "--exclude-sender-type",
            "bot",
            "--start",
            start_iso,
            "--page-size",
            "50",
            "--page-limit",
            str(page_limit),
            "--no-reactions",
            "--format",
            "json",
        ]
        if end_iso:
            args.extend(["--end", end_iso])
        res = self._run_json(args, identity="user", timeout=60, retries=2)
        return list((res.get("data") or {}).get("messages") or [])

    def list_chat_messages(
        self,
        chat_id: str,
        *,
        page_size: int = 15,
        order: str = "desc",
        include_reactions: bool = False,
        download_resources: bool = False,
        cwd: Path | None = None,
    ) -> list[dict[str, Any]]:
        args = [
            "im",
            "+chat-messages-list",
            "--chat-id",
            chat_id,
            "--order",
            order,
            "--page-size",
            str(min(max(page_size, 1), 50)),
            "--format",
            "json",
        ]
        if not include_reactions:
            args.append("--no-reactions")
        if download_resources:
            args.append("--download-resources")
            if cwd is not None:
                cwd.mkdir(parents=True, exist_ok=True)
        res = self._run_json(args, identity="user", cwd=cwd, timeout=60, retries=2)
        return list((res.get("data") or {}).get("messages") or [])

    def send_reply_as_user(
        self,
        *,
        chat_id: str,
        text: str,
        reply_to_message_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        use_md = _looks_like_markdown(text)
        content_flag = "--markdown" if use_md else "--text"
        if reply_to_message_id:
            args = [
                "im",
                "+messages-reply",
                "--message-id",
                reply_to_message_id,
                content_flag,
                text,
            ]
        else:
            args = [
                "im",
                "+messages-send",
                "--chat-id",
                chat_id,
                content_flag,
                text,
            ]
        if idempotency_key:
            args.extend(["--idempotency-key", idempotency_key[:50]])
        res = self._run_json(args, identity="user", timeout=30)
        return dict(res.get("data") or {})

    def add_reaction_as_user(self, *, message_id: str, emoji_type: str) -> dict[str, Any]:
        """Add an emoji reaction (e.g. OK, Get) onto a message as the authorized user."""
        args = [
            "im",
            "reactions",
            "create",
            "--params",
            json.dumps({"message_id": message_id}),
            "--data",
            json.dumps({"reaction_type": {"emoji_type": emoji_type}}),
        ]
        res = self._run_json(args, identity="user", timeout=30)
        return dict(res.get("data") or {})

    def send_card(
        self,
        card: dict[str, Any],
        *,
        chat_id: str | None = None,
        user_id: str | None = None,
        as_bot: bool = True,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if bool(chat_id) == bool(user_id):
            raise ValueError("Provide exactly one of chat_id or user_id")
        args = ["im", "+messages-send"]
        if chat_id:
            args.extend(["--chat-id", chat_id])
        else:
            args.extend(["--user-id", user_id or ""])
        args.extend(
            [
                "--msg-type",
                "interactive",
                "--content",
                json.dumps(card, ensure_ascii=False, separators=(",", ":")),
            ]
        )
        if idempotency_key:
            args.extend(["--idempotency-key", idempotency_key[:50]])
        identity = "bot" if as_bot else "user"
        res = self._run_json(args, identity=identity, timeout=30)
        return dict(res.get("data") or {})

    def send_markdown(
        self,
        markdown: str,
        *,
        chat_id: str | None = None,
        user_id: str | None = None,
        as_bot: bool = True,
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any]:
        if reply_to_message_id:
            args = [
                "im",
                "+messages-reply",
                "--message-id",
                reply_to_message_id,
                "--markdown",
                markdown,
            ]
        else:
            if bool(chat_id) == bool(user_id):
                raise ValueError("Provide exactly one of chat_id or user_id")
            args = ["im", "+messages-send"]
            if chat_id:
                args.extend(["--chat-id", chat_id])
            else:
                args.extend(["--user-id", user_id or ""])
            args.extend(["--markdown", markdown])
        identity = "bot" if as_bot else "user"
        res = self._run_json(args, identity=identity, timeout=30)
        return dict(res.get("data") or {})

    def patch_card_message(self, message_id: str, card: dict[str, Any], *, as_bot: bool = True) -> None:
        card_str = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
        args = [
            "im",
            "messages",
            "patch",
            "--params",
            json.dumps({"message_id": message_id}),
            "--data",
            json.dumps({"content": card_str}, ensure_ascii=False),
        ]
        self._run_json(args, identity="bot" if as_bot else "user", timeout=30)

    def update_card_by_token(self, token: str, card: dict[str, Any]) -> None:
        args = [
            "api",
            "POST",
            "/open-apis/interactive/v1/card/update",
            "--data",
            json.dumps({"token": token, "card": card}, ensure_ascii=False, separators=(",", ":")),
        ]
        self._run_json(args, identity="bot", timeout=30)

    def create_approval_group(self, name: str, user_open_id: str) -> dict[str, Any]:
        """Create a private group containing only the user (and the bot as creator)."""
        args = [
            "im",
            "+chat-create",
            "--name",
            name,
            "--description",
            "Feishu DM Copilot 私聊回复审批台（仅本人可见）",
            "--chat-mode",
            "group",
            "--user-ids",
            user_open_id,
            "--format",
            "json",
        ]
        res = self._run_json(args, identity="bot", timeout=30)
        return dict(res.get("data") or {})

    def build_event_consume_cmd(self, event_key: str) -> list[str]:
        cmd = [self.binary]
        profile = self._profile_for("bot")
        if profile:
            cmd.extend(["--profile", profile])
        cmd.extend(["event", "consume", event_key, "--as", "bot"])
        return cmd

    def search_docs(
        self,
        *,
        query: str = "",
        creator_ids: list[str] | None = None,
        doc_types: list[str] | None = None,
        page_size: int = 20,
        page_token: str = "",
    ) -> dict[str, Any]:
        """Search Feishu docs/wiki via `lark-cli docs +search --as user`."""
        args = [
            "docs",
            "+search",
            "--query",
            query,
            "--page-size",
            str(min(max(page_size, 1), 20)),
            "--format",
            "json",
        ]
        filt: dict[str, Any] = {}
        if creator_ids:
            filt["creator_ids"] = list(creator_ids)
        if doc_types:
            filt["doc_types"] = list(doc_types)
        if filt:
            args.extend(["--filter", json.dumps(filt, ensure_ascii=False, separators=(",", ":"))])
        if page_token:
            args.extend(["--page-token", page_token])
        res = self._run_json(args, identity="user", timeout=45, retries=2)
        return dict(res.get("data") or {})

    def fetch_doc_markdown(self, doc_url_or_token: str, *, timeout: int = 45) -> str:
        """Fetch Feishu doc content as clean markdown via `lark-cli docs +fetch`."""
        args = [
            "docs",
            "+fetch",
            "--doc",
            doc_url_or_token,
            "--doc-format",
            "markdown",
            "--format",
            "json",
        ]
        res = self._run_json(args, identity="user", timeout=timeout, retries=1)
        data = res.get("data") or {}
        doc = data.get("document") if isinstance(data, dict) else {}
        if isinstance(doc, dict):
            return str(doc.get("content") or doc.get("markdown") or "").strip()
        return str(data.get("markdown") or data.get("content") or "").strip()

    def list_wiki_nodes(
        self,
        space_id: str,
        *,
        parent_node_token: str = "",
        page_token: str = "",
    ) -> dict[str, Any]:
        """List wiki nodes in a space (optionally under a parent node)."""
        args = [
            "wiki",
            "+node-list",
            "--space-id",
            space_id,
            "--format",
            "json",
        ]
        if parent_node_token:
            args.extend(["--parent-node-token", parent_node_token])
        if page_token:
            args.extend(["--page-token", page_token])
        res = self._run_json(args, identity="user", timeout=45, retries=2)
        return dict(res.get("data") or {})
