def visible_answer(events, start=""):
    """The client's rule (plugin turn.ts): keep answer[:at], append text; at None appends."""
    answer = start
    for e in events:
        if e.type == "text_delta":
            answer = (answer if e.at is None else answer[:e.at]) + e.text
    return answer
