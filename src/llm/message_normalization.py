"""Prepare text messages for providers without mutating the prompt."""


def normalize_messages(messages):
    """Group system prompts, merge adjacent roles and supply a leading user if needed.

    Historical fragments are already dated before this merge. Do not infer
    timestamps from text, or attach them to new turns and tool continuations.
    """
    systems, conversation = [], []
    for message in messages:
        current = dict(message)
        if current["role"] == "system":
            systems.append(current)
        elif conversation and current["role"] == conversation[-1]["role"]:
            previous = conversation[-1]
            previous["content"] = (previous["content"] or "") + "\n\n" + (current["content"] or "")
        else:
            conversation.append(current)
    if conversation and conversation[0]["role"] != "user":
        conversation.insert(0, {"role": "user", "content": "（对话开始）"})
    return systems + conversation
