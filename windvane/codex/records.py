"""Project a Codex rollout into the conversation and tools windvane can use."""


from windvane.privacy import redact


def _text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(b["text"] for b in content
                     if isinstance(b, dict) and b.get("type") in ("text", "Text", "input_text", "output_text")
                     and isinstance(b.get("text"), str)).strip()


def _message(kind: str, payload: dict, item: dict) -> tuple:
    """Prefer completed user items over the synthetic user messages in the same turn."""
    name = payload.get("type")
    if kind == "event_msg":
        if name == "item_completed":
            if item.get("type") == "UserMessage":
                return "user", _text(item.get("content")), 3
            if item.get("type") == "AgentMessage" and item.get("phase") == "final_answer":
                return "assistant", _text(item.get("content")), 3
        elif name == "user_message":
            return "user", _text(payload.get("message")), 2
        elif name == "task_complete":
            return "assistant", _text(payload.get("last_agent_message")), 2
    if kind == "response_item" and name == "message":
        role = payload.get("role")
        if role == "user":
            return role, _text(payload.get("content")), 1
        if role == "assistant" and payload.get("phase") in ("final_answer", None):
            return role, _text(payload.get("content")), 1
    return "", "", 0


def conversation(rows: list[dict]) -> list[dict]:
    """Emit one copy of user text, final replies, usage and context boundaries."""
    current = ""
    messages = {}
    markers = []
    compacted = False
    pending_usage = None
    for pos, row in enumerate(rows):
        kind = row.get("type")
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        item = payload.get("item")
        item = item if isinstance(item, dict) else {}
        turn = payload.get("turn_id")
        if isinstance(turn, str) and turn:
            current = turn
        count = kind == "event_msg" and payload.get("type") == "token_count"
        if kind == "token_usage_record" or count:
            info = payload.get("info") if count else payload
            if not isinstance(info, dict):
                continue
            amounts = info.get("last_token_usage" if count else "usage")
            if not isinstance(amounts, dict):
                continue
            usage = {k: v for k, v in amounts.items() if type(v) is int and v >= 0 and k in (
                "input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens", "total_tokens")}
            if not usage:
                continue
            if count and pending_usage and pending_usage["turn"] == current and pending_usage["usage"] == usage:
                record = pending_usage
            else:
                record = {"kind": "usage", "pos": pos, "turn": current, "usage": usage}
                markers.append(record)
            window = info.get("model_context_window")
            if type(window) is int and window > 0:
                record["window"] = window
            pending_usage = None if count else record
            continue
        if kind == "compacted" or (kind == "event_msg" and item.get("type") == "ContextCompaction"):
            # The replacement history contains old messages and calls. Never
            # recurse into it or count the summary as the user's next request.
            if not compacted:
                markers.append({"kind": "compact", "pos": pos, "turn": current})
            compacted = True
            continue
        role, text, rank = _message(kind, payload, item)
        if not text or (role == "user" and text.startswith(("<", "# AGENTS.md instructions", "[Request interrupted"))):
            continue
        compacted = False
        key = current, role
        previous = messages.get(key)
        if not previous or rank > previous[0]:
            messages[key] = rank, {}
        if rank == messages[key][0]:
            record = {"kind": role, "text": redact(text), "pos": pos, "turn": current}
            messages[key][1].setdefault(text, record)
    for _, group in messages.values():
        markers.extend(group.values())
    return sorted(markers, key=lambda r: r["pos"])
