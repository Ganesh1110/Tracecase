"""Tests for Phase 5: Local QA Knowledge & Evidence Retrieval."""

from __future__ import annotations

from tracecase.agent.knowledge import (
    KnowledgeItem,
    LocalQAKnowledgeRetriever,
    redact_secrets,
)


def test_secret_redaction_strips_credentials() -> None:
    raw = "password=supersecret api_key: sk-1234567890abcdefghij Bearer eyJhbGciOiJIUzI1NiJ9.abc"
    cleaned, count = redact_secrets(raw)
    assert count >= 3
    assert "supersecret" not in cleaned
    assert "sk-1234567890abcdefghij" not in cleaned
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "[REDACTED]" in cleaned


def test_project_and_environment_isolation_with_provenance() -> None:
    retriever = LocalQAKnowledgeRetriever()
    retriever.add_items(
        [
            KnowledgeItem(
                id="req_1",
                source_type="requirement",
                project_id="proj_a",
                environment="staging",
                title="User registration flow",
                content="Verify signup password=topsecret and duplicate email rejection.",
                provenance="requirements/signup.md#L10",
            ),
            KnowledgeItem(
                id="req_other_proj",
                source_type="requirement",
                project_id="proj_b",
                environment="staging",
                title="User registration flow other",
                content="Must never leak across projects.",
                provenance="requirements/other.md",
            ),
            KnowledgeItem(
                id="req_other_env",
                source_type="requirement",
                project_id="proj_a",
                environment="prod",
                title="User registration prod",
                content="Must never leak across environments.",
                provenance="requirements/prod.md",
            ),
        ]
    )

    bundle = retriever.retrieve(
        "user registration duplicate email",
        project_id="proj_a",
        environment="staging",
    )
    assert len(bundle.items) == 1
    assert bundle.items[0].id == "req_1"
    assert bundle.items[0].provenance == "requirements/signup.md#L10"
    assert bundle.redacted_count >= 1
    assert "topsecret" not in bundle.items[0].content

    prompt_ctx = bundle.to_prompt_context()
    assert "requirements/signup.md#L10" in prompt_ctx
    assert "[requirement]" in prompt_ctx


def test_ambiguity_detection_and_optional_local_embeddings() -> None:
    def _fake_embed(text: str) -> list[float]:
        lower = text.lower()
        return [
            1.0 if "login" in lower else 0.0,
            1.0 if "admin" in lower else 0.0,
            1.0 if "button" in lower else 0.0,
        ]

    retriever = LocalQAKnowledgeRetriever(embedding_fn=_fake_embed)
    retriever.add_items(
        [
            KnowledgeItem(
                id="dom_1",
                source_type="dom_evidence",
                title="Login button A",
                content="selector=#login-primary login button",
                provenance="exploration:p1:e1",
            ),
            KnowledgeItem(
                id="dom_2",
                source_type="dom_evidence",
                title="Login button B",
                content="selector=#login-secondary login button",
                provenance="exploration:p2:e2",
            ),
        ]
    )

    bundle = retriever.retrieve("login button")
    assert len(bundle.items) == 2
    assert bundle.ambiguous_matches is True
    assert "Close matches" in bundle.ambiguity_note
    assert "hybrid lexical + local embedding" in bundle.items[0].match_reason
