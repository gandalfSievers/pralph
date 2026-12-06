from __future__ import annotations

import json
import re
from typing import Any, Callable, Sequence

from pralph.models import Story


def extract_json_from_text(text: str) -> Any | None:
    """Multi-strategy JSON extraction from text.

    Tries: direct parse → outer markdown fence unwrap → ```json``` blocks → first balanced {}.
    """
    text = text.strip()

    # Strategy 1: direct parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Strategy 1b: outer markdown fence unwrap.
    # Trust the OUTERMOST ``` pair (first ``` to last ```) and walk to the
    # first `{` or `[` inside. This sidesteps the non-greedy regex failing
    # when the JSON's string values contain nested ```lang code fences
    # (common in compound capture `content` fields).
    first_fence = text.find("```")
    if first_fence >= 0:
        end_fence = text.rfind("```")
        if end_fence > first_fence:
            inner = text[first_fence + 3 : end_fence]
            # Drop optional language tag on the first line (e.g. "json\n").
            nl = inner.find("\n")
            if nl >= 0 and inner[:nl].strip().lower() in ("", "json"):
                inner = inner[nl + 1 :]
            brace = inner.find("{")
            bracket = inner.find("[")
            starts = [p for p in (brace, bracket) if p >= 0]
            if starts:
                start = min(starts)
                try:
                    obj, _ = json.JSONDecoder().raw_decode(inner[start:])
                    return obj
                except json.JSONDecodeError:
                    pass

    # Strategy 2: ```json ... ``` fenced blocks
    pattern = r"```(?:json)?\s*\n?(.*?)```"
    matches = re.findall(pattern, text, re.DOTALL)
    for match in matches:
        try:
            return json.loads(match.strip())
        except json.JSONDecodeError:
            continue

    # Strategy 3: first balanced {}
    start = text.find("{")
    if start >= 0:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except json.JSONDecodeError:
                        break

    # Strategy 4: first balanced []
    start = text.find("[")
    if start >= 0:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "[":
                depth += 1
            elif text[i] == "]":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except json.JSONDecodeError:
                        break

    return None


def find_last_json_object(text: str, accept: Callable[[dict], bool]) -> dict | None:
    """The last JSON object in ``text`` that ``accept`` takes, searching backwards.

    A session's structured answer is the last thing of its kind in what it
    wrote, whatever comes before it (prose, code blocks, a quoted example of
    the format) and whatever comes after it. So every ``{`` is tried, from
    the end of the text to its start. Code fences are not relied on: the
    answer is found inside one, without one, and when its own strings contain
    fences. Of two objects that fit, one inside the other, the outer one is
    the answer.
    """
    decoder = json.JSONDecoder()
    found: tuple[int, dict] | None = None  # where the object ends, and the object
    pos = len(text)
    while True:
        pos = text.rfind("{", 0, pos)
        if pos < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, pos)
        except (json.JSONDecodeError, RecursionError):
            continue
        if not isinstance(obj, dict) or not accept(obj):
            continue
        if found is not None and end < found[0]:
            break  # an earlier object of its own: what was found is the last one
        found = (end, obj)  # the first find, or the object around it
    return found[1] if found is not None else None


def find_answer(text: str, earlier: Sequence[str], accept: Callable[[dict], bool]) -> dict | None:
    """A session's structured answer: the last JSON object that ``accept`` takes.

    ``text`` is the session's final message and ``earlier`` its messages in
    order (the final one may be among them). Normally the answer is in the
    final message. But a session can go on after it has answered — a
    background task finishes late and it replies to that notification — and
    then the final message is a remark and the answer is in a message before
    it. So the messages are searched backwards as well.
    """
    for message in (text, *reversed(earlier)):
        data = find_last_json_object(message or "", accept)
        if data is not None:
            return data
    return None


def extract_xml_tag(text: str, tag: str) -> str | None:
    """Extract content between <tag>...</tag>."""
    pattern = rf"<{tag}>(.*?)</{tag}>"
    match = re.search(pattern, text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return None


def detect_completion_signal(text: str) -> bool:
    """Check for [GENERATION_COMPLETE] signal.

    Only matches if the signal appears on its own line (not inside an
    explanation like "is NOT emitted").
    """
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "[GENERATION_COMPLETE]":
            return True
    return False


def detect_loop_complete(text: str) -> bool:
    """Check for [LOOP_COMPLETE] signal.

    Only matches if the signal appears on its own line.
    """
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "[LOOP_COMPLETE]":
            return True
    return False


def detect_ideation_complete(text: str) -> bool:
    """Check for [IDEATION_COMPLETE] signal.

    Only matches if the signal appears on its own line.
    """
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "[IDEATION_COMPLETE]":
            return True
    return False


def parse_plan_output(text: str) -> dict[str, str]:
    """Parse plan phase output — extract changes_summary."""
    summary = extract_xml_tag(text, "changes_summary") or ""
    return {"changes_summary": summary, "raw": text}


def parse_stories_output(text: str) -> tuple[list[Story], bool]:
    """Parse stories phase output.

    Returns (stories, is_complete).
    """
    is_complete = detect_completion_signal(text)

    data = extract_json_from_text(text)
    if data is None:
        return [], is_complete

    stories_data: list[dict] = []

    if isinstance(data, dict):
        stories_data = data.get("stories", [])
        # Also check for additional_stories (research mode)
        stories_data.extend(data.get("additional_stories", []))
    elif isinstance(data, list):
        stories_data = data

    stories: list[Story] = []
    for sd in stories_data:
        if not isinstance(sd, dict):
            continue
        if not sd.get("id"):
            continue
        try:
            story = Story(
                id=sd["id"],
                title=sd.get("title", ""),
                content=sd.get("content", ""),
                acceptance_criteria=sd.get("acceptance_criteria", []),
                priority=sd.get("priority", 3),
                category=sd.get("category", ""),
                complexity=sd.get("complexity", "medium"),
                dependencies=sd.get("dependencies", []),
                source=sd.get("source", "extract"),
                metadata={k: v for k, v in sd.items() if k not in {
                    "id", "title", "content", "acceptance_criteria",
                    "priority", "category", "complexity", "dependencies",
                    "source", "status",
                }},
            )
            stories.append(story)
        except (KeyError, TypeError):
            continue

    return stories, is_complete


def parse_implement_output(text: str, earlier: Sequence[str] = ()) -> dict[str, Any]:
    """Parse implementation phase output — extract status JSON.

    ``earlier``: the session's messages, see find_answer(). A status JSON
    anywhere in the session counts for more than the loose markers below.
    """
    data = find_answer(text, earlier, lambda d: "status" in d)
    if data is not None:
        return data

    # Fallback: look for STATUS: markers
    status_match = re.search(r"STATUS:\s*(\w+)", text, re.IGNORECASE)
    if status_match:
        return {"status": status_match.group(1).lower(), "summary": text[:200]}

    # Check for completed_stories (phase1 output)
    data = extract_json_from_text(text)
    if isinstance(data, dict) and "completed_stories" in data:
        return {"status": "implemented", **data}

    return {"status": "error", "reason": "Could not parse implementation output"}


def parse_compound_output(text: str, earlier: Sequence[str] = ()) -> dict[str, Any]:
    """Parse compound capture output — extract captured, reason, solutions.

    ``earlier``: the session's messages, see find_answer().

    Returns dict with:
      - captured (bool)
      - reason (str)
      - solutions (list of dicts)
    """
    data = find_answer(text, earlier, lambda d: "captured" in d)
    if data is not None:
        return {
            "captured": bool(data["captured"]),
            "reason": data.get("reason", ""),
            "solutions": data.get("solutions", []),
        }

    # Could not parse — default to no capture
    return {
        "captured": False,
        "reason": "Could not parse compound output",
        "solutions": [],
    }


def parse_review_output(text: str, earlier: Sequence[str] = ()) -> dict[str, Any]:
    """Parse review output — extract approved, feedback, issues.

    ``earlier``: the session's messages, see find_answer(). A verdict JSON
    anywhere in the session counts for more than the loose marker below.

    Returns dict with:
      - approved (bool)
      - feedback (str)
      - issues (list of dicts with severity/description)
    """
    data = find_answer(text, earlier, lambda d: "approved" in d)
    if data is not None:
        return {
            "approved": bool(data["approved"]),
            "feedback": data.get("feedback", ""),
            "issues": data.get("issues", []),
        }

    # Fallback: look for APPROVED: true/false markers
    approved_match = re.search(r"APPROVED:\s*(true|false)", text, re.IGNORECASE)
    if approved_match:
        approved = approved_match.group(1).lower() == "true"
        return {
            "approved": approved,
            "feedback": text[:500],
            "issues": [],
        }

    # Could not parse — reject to avoid silently passing unreviewed code
    return {
        "approved": False,
        "feedback": "Review output could not be parsed — rejecting for re-review",
        "issues": [],
    }
