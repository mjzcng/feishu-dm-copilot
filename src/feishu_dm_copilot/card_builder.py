from __future__ import annotations

from typing import Any

from .db import DraftRecord


def _truncate(text: str, max_len: int) -> str:
    clean = (text or "").strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def _format_peer_excerpt(draft: DraftRecord, max_chars: int = 480) -> str:
    msgs = draft.source_messages
    if not msgs:
        return _truncate(draft.summary or draft.topic_summary or "（无消息正文）", max_chars)
    lines: list[str] = []
    for m in msgs[-5:]:
        ts = str(m.get("create_time") or "").strip()
        ts_short = ts[-5:] if len(ts) >= 5 else ts
        content = _truncate(str(m.get("content") or "").strip() or f"[{m.get('msg_type', 'msg')}]", 160)
        lines.append(f"- `{ts_short}` {content}" if ts_short else f"- {content}")
    return _truncate("\n".join(lines), max_chars)


def _confidence_label(confidence: str) -> tuple[str, str]:
    mapping = {
        "high": ("高置信", "blue"),
        "medium": ("中置信", "wathet"),
        "low": ("需核实", "orange"),
    }
    return mapping.get(confidence, ("待核实", "neutral"))


def _build_t3_proposal_block(draft: DraftRecord) -> dict[str, Any] | None:
    """Build the T3 Code proposal or submitted status block for pending/resolved cards."""
    t3_task = draft.t3_task
    has_t3_proposal = bool(t3_task.get("should_submit"))
    t3_submitted = draft.t3_status == "submitted" and bool(draft.t3_thread_id)
    if not (has_t3_proposal or t3_submitted):
        return None

    is_t3_continue = t3_task.get("action") == "continue" and bool(t3_task.get("target_thread_id"))
    t3_app_name = str(t3_task.get("app_name") or t3_task.get("app_id") or "负责应用")
    t3_proj = str(t3_task.get("t3_project") or "")
    t3_title = str(t3_task.get("title") or draft.topic_summary or "")
    t3_target_title = str(t3_task.get("target_thread_title") or t3_title or t3_task.get("target_thread_id") or "")
    t3_target_link = str(t3_task.get("target_thread_link") or "")
    t3_reason = str(t3_task.get("reason") or "")
    t3_prompt_preview = _truncate(str(t3_task.get("prompt") or ""), 280)

    if t3_submitted:
        t3_bg = "green-50"
        submitted_label = "已续接本地 WSL T3 会话" if is_t3_continue else "已提交到本地 WSL T3 Code"
        t3_lines = [
            f"**<font color='green'>{submitted_label}（{t3_app_name}）</font>**",
            f"会话：{_truncate(t3_target_title if is_t3_continue else t3_title, 60)}",
        ]
        if draft.t3_thread_link:
            t3_lines.append(f"[打开 T3 Code 线程处理]({draft.t3_thread_link})")
        else:
            t3_lines.append(f"<font color='grey'>Thread ID: `{draft.t3_thread_id}`</font>")
        if draft.t3_watch_state in {"watching", "waiting_notified"}:
            t3_lines.append("<font color='grey'>⏳ 正在监听 T3 分析进度，跑出结论后会自动推送正式回复卡片</font>")
        elif draft.t3_watch_state == "completed" and draft.t3_followup_draft_id:
            t3_lines.append(f"<font color='grey'>✅ 分析已完成，已自动生成结论回复草稿 #{draft.t3_followup_draft_id}</font>")
    elif is_t3_continue:
        t3_bg = "violet-50"
        thread_ref = (
            f"[{_truncate(t3_target_title, 50)}]({t3_target_link})"
            if t3_target_link.startswith(("http://", "https://"))
            else f"**{_truncate(t3_target_title, 50)}** (`{t3_task.get('target_thread_id')}`)"
        )
        t3_lines = [
            f"**<font color='violet'>检测到关联任务 · 建议续接已有 T3 会话（待你确认）</font>**",
            f"**复用会话**：{thread_ref}",
            f"**归属应用**：{t3_app_name}",
        ]
        if t3_reason:
            t3_lines.append(f"<font color='grey'>判定依据：{_truncate(t3_reason, 180)}</font>")
        if t3_prompt_preview:
            t3_lines.append(f"<font color='grey'>追加要求：{t3_prompt_preview}</font>")
        t3_lines.append("<font color='grey'>提示：如不想复用，在下方补充指令栏填「新建」再点提交即可改建新会话</font>")
    else:
        t3_bg = "violet-50"
        t3_lines = [
            f"**<font color='violet'>检测到归属任务 · 建议新建 T3 Code 会话（待你确认）</font>**",
            f"**归属应用**：{t3_app_name}（`{t3_proj}`）",
            f"**任务标题**：{_truncate(t3_title, 60)}",
        ]
        if t3_reason:
            t3_lines.append(f"<font color='grey'>判定依据：{_truncate(t3_reason, 180)}</font>")
        if t3_prompt_preview:
            t3_lines.append(f"<font color='grey'>任务说明：{t3_prompt_preview}</font>")

    return {
        "tag": "column_set",
        "flex_mode": "none",
        "margin": "0px 0px 12px 0px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "background_style": t3_bg,
                "padding": "12px",
                "vertical_spacing": "4px",
                "elements": [
                    {
                        "tag": "markdown",
                        "content": "\n".join(t3_lines),
                        "text_size": "notation",
                        "margin": "0px",
                    }
                ],
            }
        ],
    }


def build_pending_card(
    draft: DraftRecord,
    *,
    interactive_mode: str = "approval_chat",
    rewriting_instruction: str = "",
    notice_banner: str = "",
    console_url: str = "",
    t3_enabled: bool = True,
) -> dict[str, Any]:
    """Build a Feishu Card 2.0 approval card compliant with P0-P7 guidelines."""
    is_rewriting = bool(rewriting_instruction)
    is_t3_conclusion = draft.t3_task.get("source") == "t3_conclusion"
    is_urgent = draft.urgency == "high"
    if is_rewriting:
        header_template = "wathet"
        focus_bg = "blue-50"
        focus_font = "blue"
    elif is_t3_conclusion:
        header_template = "turquoise"
        focus_bg = "green-50"
        focus_font = "green"
    elif is_urgent:
        header_template = "orange"
        focus_bg = "orange-50"
        focus_font = "orange"
    else:
        header_template = "blue"
        focus_bg = "blue-50"
        focus_font = "blue"

    conf_text, conf_color = _confidence_label(draft.confidence)
    tags: list[dict[str, Any]] = []
    has_manual_reply = bool(draft.manual_reply_msg_id)
    if is_rewriting:
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "AI重写中"},
                "color": "orange",
            }
        )
    elif is_t3_conclusion:
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "T3已出结论"},
                "color": "turquoise",
            }
        )
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": conf_text},
                "color": conf_color if conf_color in ("blue", "wathet", "violet", "neutral") else "neutral",
            }
        )
    elif has_manual_reply and draft.manual_reply_is_holding:
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "已先回·待跟进"},
                "color": "orange",
            }
        )
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": conf_text},
                "color": conf_color if conf_color in ("blue", "wathet", "violet", "neutral") else "neutral",
            }
        )
    elif has_manual_reply:
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "已亲自回复"},
                "color": "neutral",
            }
        )
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": conf_text},
                "color": conf_color if conf_color in ("blue", "wathet", "violet", "neutral") else "neutral",
            }
        )
    elif is_urgent:
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "紧急"},
                "color": "red",
            }
        )
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": conf_text},
                "color": "orange" if conf_color != "blue" else "neutral",
            }
        )
    else:
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "待确认"},
                "color": "blue",
            }
        )
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": conf_text},
                "color": conf_color if conf_color in ("blue", "wathet", "violet", "neutral") else "neutral",
            }
        )

    is_group = draft.chat_type == "group"
    if is_t3_conclusion:
        scene_title = (
            f"T3结论回复 · {_truncate(draft.chat_name or draft.peer_name, 20)}"
            if is_group
            else f"T3 已出结论 · {draft.peer_name}"
        )
    else:
        scene_title = (
            f"群聊@我 · {_truncate(draft.chat_name or draft.peer_name, 22)}"
            if is_group
            else f"私聊待回复 · {draft.peer_name}"
        )
    subtitle_parts = []
    if is_group:
        subtitle_parts.append(f"提问人 {draft.peer_name}")
    subtitle_parts.extend([draft.source_last_msg_time or "刚刚", f"草稿 #{draft.id}"])
    if draft.version > 1:
        subtitle_parts.append(f"v{draft.version}")
    if draft.topic_summary:
        subtitle_parts.append(_truncate(draft.topic_summary, 28))

    elements: list[dict[str, Any]] = []

    # Block 1: Peer message summary (secondary context, grey-50)
    peer_excerpt = _format_peer_excerpt(draft)
    peer_title = f"**群内 @我 消息（{draft.peer_name}）**" if is_group else "**对方消息**"
    open_link_label = "打开原群聊定位消息" if is_group else "打开原私聊会话"
    peer_elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": peer_title, "margin": "0px"},
        {"tag": "markdown", "content": peer_excerpt, "text_size": "normal", "margin": "0px"},
    ]
    link_parts: list[str] = []
    if draft.chat_app_link:
        link_parts.append(f"[{open_link_label}]({draft.chat_app_link})")
    if console_url:
        link_parts.append(f"[打开会话控制台]({console_url})")
    if link_parts:
        peer_elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>{' ｜ '.join(link_parts)}</font>",
                "text_size": "notation",
                "margin": "0px",
            }
        )
    elements.append(
        {
            "tag": "column_set",
            "flex_mode": "none",
            "margin": "0px 0px 12px 0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "background_style": "grey-50",
                    "padding": "12px",
                    "vertical_spacing": "4px",
                    "elements": peer_elements,
                }
            ],
        }
    )

    # Block 2: Primary focal block — Suggested reply (blue-50 / orange-50)
    reply_header = (
        f"**<font color='{focus_font}'>建议回复（将以你的身份在群内引用回复）</font>**"
        if is_group
        else f"**<font color='{focus_font}'>建议回复（将以你的身份发送）</font>**"
    )
    raw_reply = (draft.draft_reply or "").strip()
    if raw_reply.lower().startswith("[reaction:") and raw_reply.endswith("]"):
        emoji_label = raw_reply[10:-1]
        reply_display = f"给对方消息贴 **「{emoji_label}」** 表情（也可在下方改成文字回复）"
    else:
        reply_display = _truncate(raw_reply, 2000) or "（AI 未生成正文，请手动编辑或重写）"
    reply_elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": reply_header,
            "margin": "0px",
        },
        {
            "tag": "markdown",
            "content": reply_display,
            "text_size": "normal",
            "margin": "0px",
        },
    ]
    if draft.missing_info:
        reply_elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='orange'>需你核实：{_truncate(draft.missing_info, 300)}</font>",
                "text_size": "notation",
                "margin": "0px",
            }
        )
    if draft.alt_reply:
        reply_elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>备选措辞：{_truncate(draft.alt_reply, 300)}</font>",
                "text_size": "notation",
                "margin": "0px",
            }
        )
    if is_t3_conclusion:
        t3_link = str(draft.t3_task.get("t3_thread_link") or "").strip()
        if t3_link.startswith(("http://", "https://")):
            reply_elements.append(
                {
                    "tag": "markdown",
                    "content": f"<font color='grey'>基于 T3 Code 分析结论生成 · [查看 T3 完整对话]({t3_link})</font>",
                    "text_size": "notation",
                    "margin": "0px",
                }
            )

    elements.append(
        {
            "tag": "column_set",
            "flex_mode": "none",
            "margin": "0px 0px 12px 0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "background_style": focus_bg,
                    "padding": "12px",
                    "vertical_spacing": "4px",
                    "elements": reply_elements,
                }
            ],
        }
    )

    # Block 3: Collapsible evidence panel (only when research evidence / summary exists)
    evidence_lines: list[str] = []
    if draft.summary:
        evidence_lines.append(f"**调研结论**：{_truncate(draft.summary, 400)}")
    for idx, ev in enumerate(draft.evidence[:6], start=1):
        src = _truncate(ev.get("source") or f"依据 {idx}", 60)
        detail = _truncate(ev.get("detail") or "", 200)
        url = (ev.get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            evidence_lines.append(f"- [{src}]({url})：{detail}")
        else:
            evidence_lines.append(f"- **{src}**：{detail}")

    if evidence_lines:
        if is_t3_conclusion:
            panel_title = (
                f"查看 T3 Code 结论要点与链接（{len(draft.evidence)} 条）"
                if draft.evidence
                else "查看 T3 Code 结论摘要"
            )
        else:
            panel_title = (
                f"查看调研依据（{len(draft.evidence)} 条）"
                if draft.evidence
                else "查看调研摘要"
            )
        elements.append(
            {
                "tag": "collapsible_panel",
                "expanded": False,
                "margin": "0px 0px 12px 0px",
                "padding": "8px 12px",
                "border": {"color": "grey", "corner_radius": "8px"},
                "header": {
                    "title": {
                        "tag": "plain_text",
                        "content": panel_title,
                    }
                },
                "elements": [
                    {
                        "tag": "markdown",
                        "content": "\n".join(evidence_lines),
                        "text_size": "notation",
                        "margin": "0px",
                    }
                ],
            }
        )

    # Block 3.5: Proposed / Submitted T3 Code task block (only when owned-app complex task detected)
    t3_task = draft.t3_task
    has_t3_proposal = bool(t3_task.get("should_submit"))
    t3_submitted = draft.t3_status == "submitted" and bool(draft.t3_thread_id)
    is_t3_continue = t3_task.get("action") == "continue" and bool(t3_task.get("target_thread_id"))
    t3_block = _build_t3_proposal_block(draft)
    if t3_block is not None:
        elements.append(t3_block)

    # Block 4: Action controls
    banner_parts: list[str] = []
    if has_manual_reply:
        t_part = f"在 {draft.manual_reply_time} " if draft.manual_reply_time else ""
        preview = _truncate(draft.manual_reply_text or "（非文本消息）", 80)
        if draft.manual_reply_is_holding:
            banner_parts.append(
                f"💡 你已{t_part}先手回复：「{preview}」（待跟进；可直接转交 T3 或补充正式回复）"
            )
        else:
            banner_parts.append(
                f"💡 你已{t_part}亲自回复：「{preview}」（仍可补充发送、AI 重写或转交 T3；无需处理可点「忽略」）"
            )
    if notice_banner:
        banner_parts.append(notice_banner)
    combined_banner = "\n".join(banner_parts)
    if combined_banner:
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "margin": "0px 0px 12px 0px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "background_style": "orange-50",
                        "padding": "10px 12px",
                        "elements": [
                            {
                                "tag": "markdown",
                                "content": f"<font color='orange'>{_truncate(combined_banner, 360)}</font>",
                                "text_size": "notation",
                                "margin": "0px",
                            }
                        ],
                    }
                ],
            }
        )

    if is_rewriting:
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "margin": "0px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "background_style": "blue-50",
                        "padding": "12px",
                        "vertical_spacing": "4px",
                        "elements": [
                            {
                                "tag": "markdown",
                                "content": (
                                    "**<font color='blue'>⏳ AI 正在按你的指令重写回复，请稍候（约 10~40 秒）…</font>**\n"
                                    f"<font color='grey'>本次重写要求：{_truncate(rewriting_instruction, 180)}</font>"
                                ),
                                "text_size": "notation",
                                "margin": "0px",
                            }
                        ],
                    }
                ],
            }
        )
    elif interactive_mode == "card_callback":
        ver = max(1, int(draft.version or 1))
        can_manual_t3 = bool(t3_enabled and not has_t3_proposal and not t3_submitted and not is_t3_conclusion)
        if has_t3_proposal and not t3_submitted:
            note_label = "补充指令（点「AI 重写」改回复；点「调整 T3」重拟 T3 任务）"
            note_placeholder = "例如：语气更委婉点 / 改到后端项目新建会话，只查日志不改代码"
        elif can_manual_t3:
            note_label = "补充指令（点「AI 重写」改回复；点「交 T3 处理」则带给 T3 Code）"
            note_placeholder = "例如：更口语一点 / 交 T3 时可写明目标项目或具体要求"
        else:
            note_label = "AI 重写指令（选填）"
            note_placeholder = "例如：再简短一点 / 语气更委婉点"

        form_elements: list[dict[str, Any]] = [
            {
                "tag": "input",
                "name": f"reply_text_v{ver}",
                "input_type": "multiline_text",
                "rows": 4,
                "max_length": 1000,
                "width": "fill",
                "default_value": (draft.draft_reply or "")[:1000],
                "label": {"tag": "plain_text", "content": "编辑后发送（不改可直接点发送）"},
                "placeholder": {"tag": "plain_text", "content": "输入最终要发送给对方的回复正文"},
            },
        ]
        if has_t3_proposal and not t3_submitted:
            form_elements.append(
                {
                    "tag": "input",
                    "name": f"t3_prompt_v{ver}",
                    "input_type": "multiline_text",
                    "rows": 3,
                    "max_length": 1000,
                    "width": "fill",
                    "default_value": str(t3_task.get("prompt") or "")[:1000],
                    "label": {"tag": "plain_text", "content": "发给 T3 Code 的任务指令（可直接编辑后再提交）"},
                    "placeholder": {"tag": "plain_text", "content": "可直接修改发给 T3 Code 的排查/开发指令"},
                }
            )
        form_elements.extend(
            [
                {
                    "tag": "input",
                    "name": f"rewrite_note_v{ver}",
                    "input_type": "text",
                    "max_length": 300,
                    "width": "fill",
                    "label": {"tag": "plain_text", "content": note_label},
                    "placeholder": {"tag": "plain_text", "content": note_placeholder},
                },
                {
                    "tag": "column_set",
                    "flex_mode": "stretch",
                    "horizontal_spacing": "8px",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "elements": [
                                {
                                    "tag": "button",
                                    "name": "btn_send",
                                    "form_action_type": "submit",
                                    "type": "primary_filled",
                                    "width": "fill",
                                    "text": {
                                        "tag": "plain_text",
                                        "content": "补充发送" if has_manual_reply else "确认发送",
                                    },
                                }
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "elements": [
                                {
                                    "tag": "button",
                                    "name": "btn_rewrite",
                                    "form_action_type": "submit",
                                    "type": "default",
                                    "width": "fill",
                                    "text": {"tag": "plain_text", "content": "AI 重写"},
                                }
                            ],
                        },
                    ],
                },
            ]
        )

        if has_t3_proposal and not t3_submitted:
            t3_only_label = "先不回，续接 T3 等结论" if is_t3_continue else "先不回，新建 T3 等结论"
            t3_both_label = "先回并续接 T3" if is_t3_continue else "先回并新建 T3"
            form_elements.extend(
                [
                    {
                        "tag": "button",
                        "name": "btn_t3_only",
                        "form_action_type": "submit",
                        "type": "primary",
                        "width": "fill",
                        "text": {"tag": "plain_text", "content": t3_only_label},
                    },
                    {
                        "tag": "column_set",
                        "flex_mode": "stretch",
                        "horizontal_spacing": "8px",
                        "columns": [
                            {
                                "tag": "column",
                                "width": "weighted",
                                "weight": 1,
                                "elements": [
                                    {
                                        "tag": "button",
                                        "name": "btn_t3_and_send",
                                        "form_action_type": "submit",
                                        "type": "default",
                                        "width": "fill",
                                        "text": {"tag": "plain_text", "content": t3_both_label},
                                    }
                                ],
                            },
                            {
                                "tag": "column",
                                "width": "weighted",
                                "weight": 1,
                                "elements": [
                                    {
                                        "tag": "button",
                                        "name": "btn_t3_adjust",
                                        "form_action_type": "submit",
                                        "type": "default",
                                        "width": "fill",
                                        "text": {"tag": "plain_text", "content": "AI 调整 T3"},
                                    }
                                ],
                            },
                        ],
                    },
                ]
            )
        elif can_manual_t3:
            form_elements.append(
                {
                    "tag": "button",
                    "name": "btn_t3_only",
                    "form_action_type": "submit",
                    "type": "primary",
                    "width": "fill",
                    "text": {"tag": "plain_text", "content": "交 T3 处理（带上指令）"},
                }
            )

        elements.append(
            {
                "tag": "form",
                "name": f"draft_form_{draft.id}_v{ver}",
                "vertical_spacing": "8px",
                "margin": "0px 0px 8px 0px",
                "elements": form_elements,
            }
        )

        footer_cols: list[dict[str, Any]] = [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [
                    {
                        "tag": "button",
                        "type": "default",
                        "size": "small",
                        "width": "fill",
                        "text": {"tag": "plain_text", "content": "贴 OK"},
                        "behaviors": [
                            {
                                "type": "callback",
                                "value": {"action": "react", "emoji": "OK", "draft_id": draft.id},
                            }
                        ],
                    }
                ],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [
                    {
                        "tag": "button",
                        "type": "default",
                        "size": "small",
                        "width": "fill",
                        "text": {"tag": "plain_text", "content": "贴 Get"},
                        "behaviors": [
                            {
                                "type": "callback",
                                "value": {"action": "react", "emoji": "Get", "draft_id": draft.id},
                            }
                        ],
                    }
                ],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [
                    {
                        "tag": "button",
                        "type": "default",
                        "size": "small",
                        "width": "fill",
                        "text": {"tag": "plain_text", "content": "忽略"},
                        "behaviors": [
                            {
                                "type": "callback",
                                "value": {"action": "ignore", "draft_id": draft.id},
                            }
                        ],
                    }
                ],
            },
        ]
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "stretch",
                "horizontal_spacing": "8px",
                "margin": "0px",
                "columns": footer_cols,
            }
        )
    else:
        # approval_chat mode: zero-webhook reaction + quote-reply workflow
        elements.append(
            {
                "tag": "markdown",
                "text_size": "notation",
                "margin": "0px",
                "content": (
                    "<font color='grey'>"
                    f"快捷审批（草稿 #{draft.id}）：给本卡片点 👍/✅ 表情直接发送 ｜ 点 ❌ 忽略 ｜ "
                    "引用本消息回复「发」「改：新内容」「重写：补充要求」或「忽略」"
                    "</font>"
                ),
            }
        )

    if is_t3_conclusion:
        summary_prefix = (
            f"[T3已出结论·群] {draft.chat_name or draft.peer_name}"
            if is_group
            else f"[T3已出结论] {draft.peer_name}"
        )
    else:
        summary_prefix = f"[群聊@我] {draft.chat_name or draft.peer_name}" if is_group else f"[私聊待回复] {draft.peer_name}"
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {
                "content": f"{summary_prefix}：{_truncate(draft.topic_summary or draft.draft_reply, 40)}"
            },
        },
        "header": {
            "title": {"tag": "plain_text", "content": scene_title},
            "subtitle": {"tag": "plain_text", "content": " · ".join(subtitle_parts)},
            "template": header_template,
            "icon": {"tag": "standard_icon", "token": "myai_colorful"},
            "text_tag_list": tags,
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 20px 12px",
            "vertical_spacing": "4px",
            "elements": elements,
        },
    }


def build_resolved_card(
    draft: DraftRecord,
    *,
    status: str,
    note: str = "",
    interactive_mode: str = "approval_chat",
    console_url: str = "",
) -> dict[str, Any]:
    """Build an updated Card 2.0 reflecting final state (sent / ignored / conflict / superseded).

    If the draft has an unsubmitted T3 Code follow-up proposal and was sent (or user replied manually / hit retryable error),
    retain the T3 Code proposal block and submission button so the user can still kick off deep analysis.
    """
    status_meta = {
        "sent": ("已以你的身份发送", "green", "green-50", "green", "已发送"),
        "ignored": ("已忽略该私聊草稿", "grey", "grey-50", "grey", "已忽略"),
        "superseded": ("已被更新消息替代", "grey", "grey-50", "grey", "已过期"),
        "conflict_aborted": ("检测到已手动回复，中止代发", "orange", "orange-50", "orange", "已中止"),
        "error": ("发送失败，请重试或手动处理", "red", "red-50", "red", "异常"),
    }
    title_prefix, template, bg_color, font_color, tag_label = status_meta.get(
        status, ("已处理", "grey", "grey-50", "grey", "已处理")
    )

    t3_task = draft.t3_task
    has_t3_proposal = bool(t3_task.get("should_submit"))
    t3_submitted = draft.t3_status == "submitted" and bool(draft.t3_thread_id)
    t3_watching = status == "sent" and t3_submitted and draft.t3_watch_state in {"watching", "waiting_notified"}
    t3_done_followup = (
        status == "sent"
        and t3_submitted
        and draft.t3_watch_state == "completed"
        and int(draft.t3_followup_draft_id or 0) > 0
    )
    keep_t3_followup = (
        status in {"sent", "conflict_aborted", "error"}
        and has_t3_proposal
        and not t3_submitted
    )
    is_t3_continue = t3_task.get("action") == "continue" and bool(t3_task.get("target_thread_id"))

    if t3_watching:
        title_prefix = "已先回复 · 等待 T3 结论"
        template = "wathet"
        tag_label = "已先回复"

    target_label = f"{draft.chat_name}（{draft.peer_name}）" if draft.chat_type == "group" and draft.chat_name else draft.peer_name
    open_label = "打开原群聊会话" if draft.chat_type == "group" else "打开原私聊会话"
    body_text = draft.sent_reply_text or draft.draft_reply
    detail_heading = "已先发送过渡回复" if t3_watching else title_prefix
    detail_lines = [f"**<font color='{font_color}'>{detail_heading}</font>**"]
    if status == "sent" and body_text:
        detail_lines.append(_truncate(body_text, 1500))
    if note:
        detail_lines.append(f"<font color='grey'>{_truncate(note, 400)}</font>")
    if t3_submitted and not t3_watching:
        if draft.t3_thread_link:
            detail_lines.append(f"T3 Code 任务：[打开 T3 线程]({draft.t3_thread_link})")
        else:
            detail_lines.append(f"<font color='grey'>已提交 T3 Code 线程：`{draft.t3_thread_id}`</font>")
    if t3_done_followup:
        detail_lines.append(
            f"<font color='green'>✅ T3 分析已完成，已自动推送结论回复草稿 #{draft.t3_followup_draft_id}</font>"
        )
    resolved_links: list[str] = []
    if draft.chat_app_link:
        resolved_links.append(f"[{open_label}]({draft.chat_app_link})")
    if console_url:
        resolved_links.append(f"[打开会话控制台]({console_url})")
    if resolved_links:
        detail_lines.append(f"<font color='grey'>{' ｜ '.join(resolved_links)}</font>")

    tags: list[dict[str, Any]] = [
        {
            "tag": "text_tag",
            "text": {"tag": "plain_text", "content": tag_label},
            "color": "blue" if t3_watching else (template if template != "grey" else "neutral"),
        }
    ]
    if t3_watching:
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "T3分析中"},
                "color": "violet",
            }
        )
    elif keep_t3_followup:
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "待提交T3"},
                "color": "violet",
            }
        )
    elif t3_done_followup:
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "T3已出结论"},
                "color": "turquoise",
            }
        )

    has_bottom_block = keep_t3_followup or t3_watching
    elements: list[dict[str, Any]] = [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "margin": "0px 0px 12px 0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "background_style": "grey-50",
                    "padding": "12px",
                    "vertical_spacing": "4px",
                    "elements": [
                        {"tag": "markdown", "content": "**对方消息**", "margin": "0px"},
                        {
                            "tag": "markdown",
                            "content": _format_peer_excerpt(draft, max_chars=240),
                            "text_size": "notation",
                            "margin": "0px",
                        },
                    ],
                }
            ],
        },
        {
            "tag": "column_set",
            "flex_mode": "none",
            "margin": "0px 0px 12px 0px" if has_bottom_block else "0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "background_style": bg_color,
                    "padding": "12px",
                    "vertical_spacing": "4px",
                    "elements": [
                        {
                            "tag": "markdown",
                            "content": "\n".join(detail_lines),
                            "text_size": "normal",
                            "margin": "0px",
                        }
                    ],
                }
            ],
        },
    ]

    if t3_watching:
        wait_lines = [
            "**<font color='violet'>⏳ 正在等待本地 T3 Code 分析结论</font>**",
            "<font color='grey'>分析完成后会自动总结结论，并推送新的「T3 已出结论」正式回复卡片给你确认。</font>",
        ]
        if draft.t3_thread_link:
            wait_lines.append(f"[打开 T3 Code 线程查看进度]({draft.t3_thread_link})")
        else:
            wait_lines.append(f"<font color='grey'>Thread ID: `{draft.t3_thread_id}`</font>")
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "margin": "0px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "background_style": "violet-50",
                        "padding": "12px",
                        "vertical_spacing": "4px",
                        "elements": [
                            {
                                "tag": "markdown",
                                "content": "\n".join(wait_lines),
                                "text_size": "notation",
                                "margin": "0px",
                            }
                        ],
                    }
                ],
            }
        )

    if keep_t3_followup:
        t3_block = _build_t3_proposal_block(draft)
        if t3_block is not None:
            elements.append(t3_block)

        if interactive_mode == "card_callback":
            ver = max(1, int(draft.version or 1))
            t3_btn_label = "确认续接该 T3 会话" if is_t3_continue else "确认新建 T3 会话"
            note_placeholder = (
                "可选：补充排查方向，或填「新建」改建新会话"
                if is_t3_continue
                else "可选：给 T3 Code 追加要求，例如：用 worktree 开新分支排查"
            )
            elements.append(
                {
                    "tag": "form",
                    "name": f"t3_followup_form_{draft.id}_v{ver}",
                    "vertical_spacing": "8px",
                    "margin": "0px",
                    "elements": [
                        {
                            "tag": "input",
                            "name": f"t3_prompt_v{ver}",
                            "input_type": "multiline_text",
                            "rows": 3,
                            "max_length": 1000,
                            "width": "fill",
                            "default_value": str(t3_task.get("prompt") or "")[:1000],
                            "label": {"tag": "plain_text", "content": "发给 T3 Code 的任务指令（可直接编辑修改）"},
                            "placeholder": {"tag": "plain_text", "content": "可直接修改发给 T3 Code 的任务说明"},
                        },
                        {
                            "tag": "input",
                            "name": "rewrite_note",
                            "input_type": "text",
                            "max_length": 300,
                            "width": "fill",
                            "label": {"tag": "plain_text", "content": "额外补充要求（可选）"},
                            "placeholder": {"tag": "plain_text", "content": note_placeholder},
                        },
                        {
                            "tag": "button",
                            "name": "btn_t3_only",
                            "form_action_type": "submit",
                            "type": "primary_filled",
                            "width": "fill",
                            "text": {"tag": "plain_text", "content": t3_btn_label},
                        },
                    ],
                }
            )
        else:
            elements.append(
                {
                    "tag": "markdown",
                    "text_size": "notation",
                    "margin": "0px",
                    "content": (
                        f"<font color='grey'>后续分析：可运行 `feishu-dm-copilot t3-submit {draft.id}` "
                        "将该任务提交给本地 T3 Code</font>"
                    ),
                }
            )

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": f"[{tag_label}] {target_label} · 草稿 #{draft.id}"},
        },
        "header": {
            "title": {"tag": "plain_text", "content": f"{title_prefix} · {_truncate(target_label, 24)}"},
            "subtitle": {
                "tag": "plain_text",
                "content": f"草稿 #{draft.id} · 原消息时间 {draft.source_last_msg_time or '-'}",
            },
            "template": template,
            "icon": {"tag": "standard_icon", "token": "approval_colorful"},
            "text_tag_list": tags,
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 20px 12px",
            "vertical_spacing": "4px",
            "elements": elements,
        },
    }


def build_console_entry_card(console_url: str) -> dict[str, Any]:
    """Build a permanent pinned entry card with a big one-tap jump button to the Web Console."""
    url = console_url.strip()
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": "[置顶入口] 打开飞书智能回复 · 会话控制台"},
        },
        "header": {
            "title": {"tag": "plain_text", "content": "会话控制台 · 快捷入口"},
            "subtitle": {"tag": "plain_text", "content": "按人 / 群聚合管理自动回复、T3 Code 进度与团队知识库"},
            "template": "blue",
            "icon": {"tag": "standard_icon", "token": "myai_colorful"},
            "text_tag_list": [
                {
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": "常驻置顶"},
                    "color": "blue",
                }
            ],
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 16px 12px",
            "vertical_spacing": "8px",
            "elements": [
                {
                    "tag": "markdown",
                    "content": (
                        "点击下方按钮进入**会话维度控制台**（电脑和手机连 Tailscale 均可直接打开）：\n"
                        "- 按人 / 群收拢多轮消息与草稿，不再翻卡片\n"
                        "- 实时查看 T3 Code 分析进度与最终结论\n"
                        "- 直接搜索团队知识库文档并一键插入回复\n"
                        f"<font color='grey'>地址：`{url}`</font>"
                    ),
                    "text_size": "notation",
                    "margin": "0px",
                },
                {
                    "tag": "button",
                    "type": "primary_filled",
                    "size": "medium",
                    "width": "fill",
                    "text": {"tag": "plain_text", "content": "打开会话控制台"},
                    "behaviors": [
                        {
                            "type": "open_url",
                            "default_url": url,
                            "pc_url": url,
                            "ios_url": url,
                            "android_url": url,
                        }
                    ],
                },
            ],
        },
    }


def build_markdown_fallback(draft: DraftRecord) -> str:
    """Plain markdown representation when notify_as_bot is disabled."""
    lines = [
        f"**【私聊待回复 #{draft.id}】{draft.peer_name}**（{draft.source_last_msg_time}）",
        "",
        "**对方消息：**",
        _format_peer_excerpt(draft, max_chars=400),
        "",
        "**建议回复（将以你的身份发送）：**",
        draft.draft_reply,
    ]
    if draft.missing_info:
        lines.extend(["", f"**需你核实：** {draft.missing_info}"])
    if draft.evidence:
        lines.append("")
        lines.append("**调研依据：**")
        for ev in draft.evidence[:5]:
            url = (ev.get("url") or "").strip()
            src = ev.get("source") or "来源"
            detail = ev.get("detail") or ""
            lines.append(f"- [{src}]({url})：{detail}" if url.startswith(("http://", "https://")) else f"- {src}：{detail}")
    if draft.chat_app_link:
        lines.extend(["", f"[打开原私聊会话]({draft.chat_app_link})"])
    lines.extend(
        [
            "",
            f"快捷操作：点 👍/✅ 表情直接发送 ｜ 点 ❌ 忽略 ｜ 引用回复本消息输入「发」「改：新内容」「重写：要求」或「忽略」",
        ]
    )
    return "\n".join(lines)
