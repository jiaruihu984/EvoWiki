"""Recognize obvious character-drawn boxes, leaving tables, formulas and real code alone."""

import re


def closes_fence(line: str, marker: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= len(marker) and not stripped.strip(marker[0])


def has_character_diagram(text: str) -> bool:
    lines = []
    fenced = ""
    diagram_fence = False
    for line in text.splitlines():
        if match := re.match(r"^\s*(```+|~~~+)\s*(\S*)", line):
            if fenced:
                if not closes_fence(line, fenced):
                    continue
                fenced = ""
                diagram_fence = False
            else:
                fenced = match[1]
                diagram_fence = match[2].lower() in {"", "text", "plain", "plaintext", "ascii"}
            continue
        if not fenced or diagram_fence:
            lines.append(line)
    visible = "\n".join(lines)
    if len(re.findall(r"[┌┐└┘╔╗╚╝]", visible)) >= 2:
        return True
    borders = sum(bool(re.search(r"\+[-=]{3,}\+", line)) for line in lines)
    return borders >= 2 and any(re.match(r"^\s*\|.*\|\s*$", line) for line in lines)
