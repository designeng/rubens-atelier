"""Knowledge connector: the project's documents, for employees to search and read.

HARNESS_KNOWLEDGE_DIR holds one directory per project, named by its slug, with .md and .txt files
(product docs, price lists, answers to common questions). An employee sees only its project's.
"""

import asyncio
import re
from pathlib import Path
from typing import Any

from pydantic import DirectoryPath
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import Connector, Reading, Scope, Source, Tool, ToolError

SUFFIXES = {".md", ".txt"}
MAX_HITS = 10
SNIPPET = 300
PAGE = 12_000  # characters of a document per call
MAX_FILE_BYTES = 2_000_000  # larger files are left out of the search


class KnowledgeSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HARNESS_KNOWLEDGE_", env_file=".env", extra="ignore", env_ignore_empty=True
    )

    dir: DirectoryPath


class Knowledge(Connector):
    name = "knowledge"
    secret_env = ()

    def __init__(self, config: KnowledgeSettings):
        self.root = config.dir.resolve()
        self.tools = (
            Tool(
                name="search",
                description=(
                    "Search the project's documents. Returns the documents that contain the most of the "
                    "query's words, best first, each with a matching line. An empty query lists all documents."
                ),
                input_schema=_object({"query": {"type": "string", "description": "A few key words"}}, ["query"]),
                run=self.search,
                effect="read",
            ),
            Tool(
                name="read",
                description="Read a document by the path `search` returned. A long one comes in parts.",
                input_schema=_object(
                    {
                        "path": {"type": "string"},
                        "offset": {"type": "integer", "minimum": 0, "description": "Character to start from"},
                    },
                    ["path"],
                ),
                run=self.read,
                effect="read",
            ),
        )

    async def search(self, scope: Scope, args: dict[str, Any]) -> str:
        words = set(re.findall(r"\w+", str(args.get("query") or "").lower()))
        found = await asyncio.to_thread(self._search, scope, words)
        if found is None:
            return Reading("Nothing found. Try other words, or an empty query to list all documents.")
        return Reading(found, Source(f"search: {args.get('query') or '*'}", outside=False))

    async def read(self, scope: Scope, args: dict[str, Any]) -> str:
        path, offset = str(args.get("path") or ""), args.get("offset") or 0
        if not isinstance(offset, int) or offset < 0:
            raise ToolError("offset must be a number of characters, 0 or more")
        # Looked up among the documents rather than opened: `..`, absolute paths and links lead nowhere.
        file = (await asyncio.to_thread(self._documents, scope)).get(path)
        if file is None:
            raise ToolError(f"no document {path[:200]!r}: use a path that search returned")
        text = await asyncio.to_thread(file.read_text, errors="replace")
        part = text[offset : offset + PAGE]
        if offset + PAGE < len(text):
            part += f"\n\n[{len(text) - offset - PAGE} more characters: read on with offset={offset + PAGE}]"
        return Reading(part or "(nothing here)", Source(path, outside=False, ref=path))

    def _documents(self, scope: Scope) -> dict[str, Path]:
        base = self.root / scope.project
        return {
            str(f.relative_to(base)): f
            for f in sorted(base.rglob("*"))
            if f.suffix.lower() in SUFFIXES and f.is_file() and f.resolve().is_relative_to(base)
        }

    def _search(self, scope: Scope, words: set[str]) -> str | None:
        documents = self._documents(scope)
        if not documents:
            return "This project has no documents."
        if not words:
            return "\n".join(documents)
        hits = []
        for path, file in documents.items():
            if file.stat().st_size > MAX_FILE_BYTES:
                continue
            text = file.read_text(errors="replace")
            haystack = f"{path}\n{text}".lower()
            if found := sum(w in haystack for w in words):
                line = max(text.splitlines() or [""], key=lambda ln: sum(w in ln.lower() for w in words))
                hits.append((-found, path, line.strip()[:SNIPPET]))
        if not hits:
            return None
        return "\n".join(f"{path}: {line}" for _, path, line in sorted(hits)[:MAX_HITS])


def _object(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def create() -> Knowledge:
    return Knowledge(KnowledgeSettings())  # type: ignore[call-arg]
