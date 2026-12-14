"""Shared source coordinates for parsers and cited excerpts."""


def normalize_newlines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def physical_lines(text):
    """Split CR/LF terminators without treating Unicode text as new lines."""
    normalized = normalize_newlines(text)
    if not normalized:
        return []
    lines = normalized.split("\n")
    if normalized.endswith("\n"):
        lines.pop()
    return lines
