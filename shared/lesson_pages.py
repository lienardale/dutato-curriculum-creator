"""
One page per (topic, chunk_index): the rule of the database, checked on the files.

PURE DATA — no AI calls, no I/O. DuTaTo's migration 100 makes ``(topic_id, chunk_index)``
unique in ``content_chunks``, so a second page at an index stops an upload after it began
writing. ``validate.py`` (families ``chunks`` and ``exercises``) and the gate of ``upload.py``
both run ``duplicate_index_findings`` before anything is written.

"One lesson" means one topic as the uploader finds it: by title, not by path. The lookup
lives here and ``upload.py`` uses it too, so the check and the insert cannot disagree.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar

from contracts import EXERCISE_CHUNK_OFFSET, Finding

T = TypeVar("T")


def lookup_title(by_title: Mapping[str, T], title: str | None) -> T | None:
    """Exact then case-insensitive lookup in a map keyed by topic title."""
    if not title:
        return None
    if title in by_title:
        return by_title[title]
    lower = title.lower()
    for key, value in by_title.items():
        if key.lower() == lower:
            return value
    return None


def resolve_topic(by_title: Mapping[str, T], topic_path: Iterable[str] | None) -> T | None:
    """The topic a page or an exercise entry belongs to: the last title of its path that is known."""
    for title in reversed(list(topic_path or [])):
        found = lookup_title(by_title, title)
        if found:
            return found
    return None


def stored_topics(topics: list[dict]) -> dict[str, tuple]:
    """title -> the topic its pages are stored under, for every title of structure.json.

    Mirrors ``upload.insert_topics``: of two topics with one title the last one gets the
    pages of both. The value is the key ``--update`` finds an existing topic by (lower-cased
    title, depth, lower-cased parent title), so two siblings whose titles differ only in
    case are one topic too."""
    out: dict[str, tuple] = {}

    def walk(nodes: list[dict], parent: str | None) -> None:
        for node in nodes:
            title = node.get("title")
            if title:
                out[title] = (title.lower(), node.get("depth", 0), parent.lower() if parent else None)
            walk(node.get("children") or [], title)

    walk(topics, None)
    return out


@dataclass
class LessonPages:
    """The pages that are stored under one topic: chunk_index -> [(where it is written, topic path)]."""

    pages: dict[Any, list[tuple[str, str]]] = field(default_factory=dict)

    def location(self, indices: Iterable[Any]) -> list[str]:
        """The distinct topic paths of the pages at ``indices``, in file order."""
        return list(dict.fromkeys(path for index in indices for _, path in self.pages[index]))


def pages_by_lesson(topics: list[dict], chunks: list[dict], exercises: Iterable[dict] = ()) -> list[LessonPages]:
    """Group the pages of chunks.json and the exercises of exercises.json by lesson.

    Rows the uploader never stores (no content, no topic_path) do not count. A path that
    matches no topic is a lesson of its own: the unknown topic is another finding."""
    by_title = stored_topics(topics)
    lessons: dict[tuple, LessonPages] = {}

    def add(topic_path: list[str], index: Any, source: str) -> None:
        key = resolve_topic(by_title, topic_path) or ("unknown", *topic_path)
        lessons.setdefault(key, LessonPages()).pages.setdefault(index, []).append((source, " > ".join(topic_path)))

    for i, chunk in enumerate(chunks):
        if chunk.get("topic_path") and (chunk.get("content") or "").strip():
            add(chunk["topic_path"], chunk.get("chunk_index", 0), f"chunks.json[{i}]")
    for i, entry in enumerate(exercises):
        for j, exercise in enumerate(entry.get("exercises") or []):
            if entry.get("topic_path") and exercise.get("problem_statement"):
                add(entry["topic_path"], EXERCISE_CHUNK_OFFSET + j, f"exercises.json[{i}] exercises[{j}]")
    return list(lessons.values())


def duplicate_index_findings(
    topics: list[dict], chunks: list[dict], exercises: Iterable[dict] = (),
) -> list[Finding]:
    """One error per lesson that has two pages at one chunk_index.

    ``chunks.duplicate_index`` when a page of chunks.json is involved, and
    ``exercises.duplicate_index`` when only exercises.json entries are."""
    findings: list[Finding] = []
    for lesson in pages_by_lesson(topics, chunks, exercises):
        repeated = {index: pages for index, pages in lesson.pages.items() if len(pages) > 1}
        only_exercises = [i for i, pages in repeated.items() if all(src.startswith("exercises.json") for src, _ in pages)]
        with_pages = [i for i in repeated if i not in only_exercises]
        for check_id, indices, fix in (
            ("chunks.duplicate_index", with_pages, "give each page its own index"),
            ("exercises.duplicate_index", only_exercises,
             f"every entry is numbered from {EXERCISE_CHUNK_OFFSET}, so put a lesson's exercises in one entry"),
        ):
            if not indices:
                continue
            used = ", ".join(f"index {i} ({', '.join(src for src, _ in repeated[i])})" for i in indices)
            message = f"More than one page at chunk_index: {used}. The database takes one page per index of a lesson: {fix}."
            paths = lesson.location(indices)
            if len(paths) > 1:
                message += (
                    f" These topics are one lesson to the uploader, which finds a topic by its title: {'; '.join(paths)}. "
                    "Renaming one of them also solves it."
                )
            findings.append(Finding(check_id, "error", paths[0], message))
    return findings
