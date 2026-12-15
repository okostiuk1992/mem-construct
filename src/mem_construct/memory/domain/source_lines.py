"""Validate the source lines that a claim depends on."""

from typing import TypedDict

SOURCE_LINES_MAX = 5
SOURCE_PATH_MAX_CHARS = 300
SOURCE_LINE_MAX_CHARS = 300
# A shorter line, such as a closing bracket, occurs in many places and identifies nothing.
SOURCE_LINE_MIN_CHARS = 8


class SourceLine(TypedDict):
    # A path from the repository root, with forward slashes.
    path: str
    # The text of one line, without the surrounding whitespace.
    line: str


def checked_source_lines(value: object) -> list[SourceLine]:
    """Return the lines without surrounding whitespace or repeated entries."""
    if not isinstance(value, list) or len(value) > SOURCE_LINES_MAX:
        raise ValueError(f"Give a list of at most {SOURCE_LINES_MAX} source lines.")
    lines: list[SourceLine] = []
    for item in value:
        line = _checked_source_line(item)
        if line not in lines:
            lines.append(line)
    return lines


def _checked_source_line(item: object) -> SourceLine:
    if not isinstance(item, dict) or set(item) != {"path", "line"}:
        raise ValueError("Give each source line as a path and a line.")
    path, line = item["path"], item["line"]
    if not isinstance(path, str) or not isinstance(line, str):
        raise ValueError("Give each source line as a path and a line.")
    path, line = path.strip(), line.strip()
    if (
        len(path) > SOURCE_PATH_MAX_CHARS
        or not path.isprintable()
        # The editor separates the path and the line with this text.
        or ": " in path
        # An empty part is an absolute path, a doubled slash, or a folder.
        or not {"", ".", ".."}.isdisjoint(path.split("/"))
    ):
        raise ValueError("Give the path of a file from the repository root.")
    if (
        not SOURCE_LINE_MIN_CHARS <= len(line) <= SOURCE_LINE_MAX_CHARS
        or not line.replace("\t", "").isprintable()
    ):
        raise ValueError(
            f"Copy one line of {SOURCE_LINE_MIN_CHARS} to {SOURCE_LINE_MAX_CHARS} "
            "characters from the file."
        )
    return SourceLine(path=path, line=line)
