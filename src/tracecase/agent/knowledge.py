"""Local-first QA Knowledge & Evidence Retrieval with provenance, ambiguity detection, and secret redaction."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

KnowledgeSourceType = Literal[
    "testcase",
    "route",
    "exploration_graph",
    "dom_evidence",
    "requirement",
    "execution_history",
    "known_failure",
    "healing_decision",
    "api_definition",
    "db_assertion",
    "test_data",
]

EmbeddingFn = Callable[[str], list[float]]

_SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)\s*[:=]\s*['\"]?([^\s'\",;}]+)"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
]


def redact_secrets(text: str) -> tuple[str, int]:
    """Redact passwords, API keys, and bearer tokens before injecting context into a model."""
    if not text:
        return "", 0
    redacted = text
    count = 0
    for pattern in _SECRET_PATTERNS:
        if pattern.groups == 2:
            def _replace_kv(match: re.Match[str]) -> str:
                nonlocal count
                count += 1
                return f"{match.group(1)}=[REDACTED]"
            redacted = pattern.sub(_replace_kv, redacted)
        else:
            redacted, n = pattern.subn("[REDACTED]", redacted)
            count += n
    return redacted, count


def _tokenize(text: str) -> set[str]:
    return {
        tok
        for tok in re.split(r"[^a-zA-Z0-9]+", (text or "").lower())
        if len(tok) > 1
    }


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=False))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class KnowledgeItem(BaseModel):
    """Single retrieved evidence/knowledge record with explicit provenance."""

    id: str
    source_type: KnowledgeSourceType
    project_id: str = "default_project"
    environment: str = "default"
    title: str
    content: str
    provenance: str
    score: float = 0.0
    match_reason: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeBundle(BaseModel):
    """Result of a scoped, explainable QA knowledge retrieval query."""

    query: str
    project_id: str
    environment: str
    items: list[KnowledgeItem] = Field(default_factory=list)
    total_candidates: int = 0
    ambiguous_matches: bool = False
    ambiguity_note: str = ""
    redacted_count: int = 0

    def to_prompt_context(self, max_items: int = 10) -> str:
        """Render concise, provenance-cited context for local QA agent prompts."""
        if not self.items:
            return "No matching grounded QA evidence found."
        lines: list[str] = []
        if self.ambiguous_matches and self.ambiguity_note:
            lines.append(f"[AMBIGUITY] {self.ambiguity_note}")
        for item in self.items[:max_items]:
            lines.append(
                f"- [{item.source_type}] {item.title} (score={item.score:.3f}, "
                f"source={item.provenance}): {item.content[:400]}"
            )
        return "\n".join(lines)


class LocalQAKnowledgeRetriever:
    """Unified, local-only retriever over corpus FTS5, Studio history, and registered QA evidence."""

    def __init__(
        self,
        *,
        corpus_db: Path | str | None = None,
        studio_db: Path | str | None = None,
        embedding_fn: EmbeddingFn | None = None,
    ) -> None:
        self.corpus_db = Path(corpus_db) if corpus_db else None
        self.studio_db = Path(studio_db) if studio_db else None
        self.embedding_fn = embedding_fn
        self._items: list[KnowledgeItem] = []

    def add_item(self, item: KnowledgeItem) -> None:
        self._items.append(item)

    def add_items(self, items: list[KnowledgeItem]) -> None:
        self._items.extend(items)

    def ingest_evidence_catalog(
        self,
        catalog: Any,
        *,
        project_id: str = "default_project",
        environment: str = "default",
    ) -> int:
        """Ingest observed DOM/route evidence from an ``EvidenceCatalog`` instance."""
        records = getattr(catalog, "_records_by_id", {}).values()
        added = 0
        for rec in records:
            desc_parts = [
                f"route={rec.route}",
                f"tag={rec.element_tag}",
            ]
            if rec.selector:
                desc_parts.append(f"selector={rec.selector}")
            if rec.observed_text:
                desc_parts.append(f"text={rec.observed_text}")
            if rec.accessible_name:
                desc_parts.append(f"a11y={rec.accessible_name}")
            self.add_item(
                KnowledgeItem(
                    id=f"ev_{rec.evidence_id}",
                    source_type="dom_evidence",
                    project_id=project_id,
                    environment=environment,
                    title=f"{rec.element_tag} on {rec.route}",
                    content="; ".join(desc_parts),
                    provenance=f"exploration:{rec.page_id}:{rec.evidence_id}",
                    metadata={"route": rec.route, "selector": rec.selector},
                )
            )
            added += 1
        return added

    def _load_corpus_candidates(
        self,
        query: str,
        *,
        project_id: str,
        environment: str,
        limit: int,
    ) -> list[KnowledgeItem]:
        if not self.corpus_db or not self.corpus_db.exists():
            return []
        try:
            from tracecase.index.search import search_testcases

            hits = search_testcases(
                query,
                db_path=self.corpus_db,
                limit=limit,
                project_id=project_id,
                environment=environment,
            )
        except Exception:
            return []
        items: list[KnowledgeItem] = []
        for hit in hits:
            items.append(
                KnowledgeItem(
                    id=f"tc_{hit['id']}",
                    source_type="testcase",
                    project_id=str(hit.get("project_id") or "default_project"),
                    environment=str(hit.get("environment") or "default"),
                    title=str(hit.get("name") or hit["id"]),
                    content=f"start_url={hit.get('start_url', '')} snippet={hit.get('snippet', '')}",
                    provenance=f"corpus_db:{hit.get('file_path') or hit['id']}",
                    score=float(hit.get("score") or 0.0),
                    match_reason="FTS5 BM25 corpus match",
                    metadata={"start_url": hit.get("start_url")},
                )
            )
        return items

    def _load_execution_history_candidates(
        self,
        query: str,
        *,
        project_id: str,
        environment: str,
        limit: int,
    ) -> list[KnowledgeItem]:
        if not self.studio_db or not self.studio_db.exists():
            return []
        try:
            from tracecase.ui.db import get_connection

            conn = get_connection(self.studio_db)
            try:
                rows = conn.execute(
                    """
                    SELECT id, project_id, environment, testcase_id, testcase_name, status, error_message, started_at
                    FROM execution_runs
                    WHERE project_id = ? AND environment = ?
                    ORDER BY started_at DESC
                    LIMIT 50
                    """,
                    (project_id, environment),
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            return []

        q_tokens = _tokenize(query)
        out: list[KnowledgeItem] = []
        for row in rows:
            d = dict(row)
            blob = f"{d.get('testcase_name', '')} {d.get('status', '')} {d.get('error_message', '')}"
            overlap = len(q_tokens & _tokenize(blob))
            if q_tokens and overlap == 0:
                continue
            stype: KnowledgeSourceType = (
                "known_failure" if str(d.get("status")) == "failed" else "execution_history"
            )
            out.append(
                KnowledgeItem(
                    id=f"run_{d['id']}",
                    source_type=stype,
                    project_id=str(d.get("project_id") or "default_project"),
                    environment=str(d.get("environment") or "default"),
                    title=f"{d.get('testcase_name', d['testcase_id'])} ({d.get('status')})",
                    content=blob.strip(),
                    provenance=f"studio_db:execution_runs:{d['id']}",
                    score=round(overlap / max(1, len(q_tokens)), 3),
                    match_reason="Execution history token match",
                    metadata={"status": d.get("status"), "testcase_id": d.get("testcase_id")},
                )
            )
            if len(out) >= limit:
                break
        return out

    def retrieve(
        self,
        query: str,
        *,
        project_id: str = "default_project",
        environment: str = "default",
        source_types: set[KnowledgeSourceType] | None = None,
        limit: int = 10,
    ) -> KnowledgeBundle:
        """Retrieve ranked, scoped, secret-redacted QA knowledge with provenance."""
        q_tokens = _tokenize(query)
        q_vec = self.embedding_fn(query) if self.embedding_fn else None

        candidates: list[KnowledgeItem] = []
        # 1. Registered in-memory items (strictly filtered by project & environment)
        for item in self._items:
            if item.project_id != project_id or item.environment != environment:
                continue
            if source_types is not None and item.source_type not in source_types:
                continue
            text = f"{item.title} {item.content}"
            tok_overlap = len(q_tokens & _tokenize(text))
            lex_score = tok_overlap / max(1, len(q_tokens)) if q_tokens else 0.5
            emb_score = (
                _cosine_similarity(q_vec, self.embedding_fn(text))
                if (q_vec is not None and self.embedding_fn is not None)
                else 0.0
            )
            final_score = round((0.6 * lex_score + 0.4 * emb_score) if q_vec is not None else lex_score, 3)
            if final_score <= 0.0 and q_tokens:
                continue
            reason = (
                "hybrid lexical + local embedding match"
                if q_vec is not None
                else f"lexical overlap ({tok_overlap}/{max(1, len(q_tokens))} terms)"
            )
            candidates.append(item.model_copy(update={"score": final_score, "match_reason": reason}))

        # 2. Existing FTS5 corpus DB
        if source_types is None or "testcase" in source_types:
            candidates.extend(
                self._load_corpus_candidates(
                    query, project_id=project_id, environment=environment, limit=limit
                )
            )

        # 3. Studio execution history & known failures
        if source_types is None or bool({"execution_history", "known_failure"} & source_types):
            candidates.extend(
                self._load_execution_history_candidates(
                    query, project_id=project_id, environment=environment, limit=limit
                )
            )

        # Final strict project & environment isolation barrier across all sources
        candidates = [
            c for c in candidates if c.project_id == project_id and c.environment == environment
        ]
        candidates.sort(key=lambda i: i.score, reverse=True)
        selected = candidates[:limit]

        # Redact secrets from every returned item before model injection
        redacted_total = 0
        sanitized_items: list[KnowledgeItem] = []
        for item in selected:
            clean_title, c1 = redact_secrets(item.title)
            clean_content, c2 = redact_secrets(item.content)
            redacted_total += c1 + c2
            sanitized_items.append(
                item.model_copy(update={"title": clean_title, "content": clean_content})
            )

        # Detect close-score ambiguity between top-2 items of the same source_type
        ambiguous = False
        ambiguity_note = ""
        if len(sanitized_items) >= 2:
            top, runner_up = sanitized_items[0], sanitized_items[1]
            if (
                top.source_type == runner_up.source_type
                and top.id != runner_up.id
                and abs(top.score - runner_up.score) <= 0.05
                and top.score > 0.0
            ):
                ambiguous = True
                ambiguity_note = (
                    f"Close matches for '{query}': '{top.title}' ({top.score:.3f}) vs "
                    f"'{runner_up.title}' ({runner_up.score:.3f}); confirm target before acting."
                )

        return KnowledgeBundle(
            query=query,
            project_id=project_id,
            environment=environment,
            items=sanitized_items,
            total_candidates=len(candidates),
            ambiguous_matches=ambiguous,
            ambiguity_note=ambiguity_note,
            redacted_count=redacted_total,
        )
