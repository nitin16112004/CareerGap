from __future__ import annotations

import json

import httpx
import pytest
from pydantic import ValidationError

from app.rag import (
    EmbeddingResponse,
    ProviderConfigurationError,
    ProviderResponseError,
    RagDocument,
    RoadmapGenerationRequest,
    RoadmapPlan,
    RoadmapTask,
    create_embedding,
    generate_roadmap,
)


def test_roadmap_task_preserves_skill_and_accepts_older_payloads() -> None:
    task = {"title": "Practice SQL", "description": "Build a small SQL exercise."}

    assert RoadmapTask.model_validate(task).skill is None
    assert RoadmapTask.model_validate({**task, "skill": "PostgreSQL"}).skill == "PostgreSQL"


def test_embedding_response_requires_configured_dimension() -> None:
    response = EmbeddingResponse(embedding=[0.0] * 1536, model="embedding-test")
    assert len(response.embedding) == 1536

    with pytest.raises(ValidationError):
        EmbeddingResponse(embedding=[0.0] * 3, model="wrong-dimension")


def test_roadmap_plan_requires_sequential_weeks() -> None:
    with pytest.raises(ValidationError):
        RoadmapPlan.model_validate({
            "title": "Backend Roadmap",
            "description": "A grounded plan.",
            "duration_weeks": 1,
            "weeks": [{
                "week_number": 2,
                "title": "Week 2",
                "description": "Invalid first week number.",
                "tasks": [{
                    "title": "Practice APIs",
                    "description": "Build a small API exercise.",
                    "resource_document_ids": ["doc-1"],
                }],
            }],
        })


def test_embedding_generation_fails_closed_without_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
    monkeypatch.setenv("EMBEDDING_MODEL", "embedding-test")
    with pytest.raises(ProviderConfigurationError):
        create_embedding("Target role: Backend Engineer")


@pytest.mark.parametrize(("base_url", "model"), [
    ("https://generativelanguage.googleapis.com/v1beta", "gemini-embedding-2"),
    ("https://generativelanguage.googleapis.com/v1beta/openai/", "models/gemini-embedding-2"),
])
def test_gemini_embedding_requests_database_dimension(
    monkeypatch: pytest.MonkeyPatch, base_url: str, model: str,
) -> None:
    monkeypatch.setenv("EMBEDDING_BASE_URL", base_url)
    monkeypatch.setenv("EMBEDDING_API_KEY", "gemini-test-key")
    monkeypatch.setenv("EMBEDDING_MODEL", model)
    text = "Target role: Backend Engineer"

    def embed(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-2:embedContent"
        assert request.headers["x-goog-api-key"] == "gemini-test-key"
        assert "authorization" not in request.headers
        assert json.loads(request.content) == {
            "content": {"parts": [{"text": text}]},
            "outputDimensionality": 1536,
        }
        return httpx.Response(200, json={"embedding": {"values": [0.25] * 1536}})

    mock_client = httpx.Client(transport=httpx.MockTransport(embed))
    monkeypatch.setattr("app.rag.httpx.Client", lambda **_: mock_client)

    result = create_embedding(text)
    assert result.embedding == [0.25] * 1536
    assert result.model == model


def test_openai_compatible_embedding_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://provider.example.test/v1/")
    monkeypatch.setenv("EMBEDDING_API_KEY", "openai-test-key")
    monkeypatch.setenv("EMBEDDING_MODEL", "embedding-test")
    text = "Target role: Backend Engineer"

    def embed(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://provider.example.test/v1/embeddings"
        assert request.headers["authorization"] == "Bearer openai-test-key"
        assert "x-goog-api-key" not in request.headers
        assert json.loads(request.content) == {"model": "embedding-test", "input": text}
        return httpx.Response(200, json={"data": [{"embedding": [0.5] * 1536}], "model": "provider-embedding"})

    mock_client = httpx.Client(transport=httpx.MockTransport(embed))
    monkeypatch.setattr("app.rag.httpx.Client", lambda **_: mock_client)

    result = create_embedding(text)
    assert result.embedding == [0.5] * 1536
    assert result.model == "provider-embedding"


@pytest.fixture
def sample_roadmap() -> tuple[RoadmapGenerationRequest, dict[str, object]]:
    request = RoadmapGenerationRequest(
        target_role="Frontend Developer",
        missing_skills=["TypeScript"],
        duration_weeks=1,
        documents=[RagDocument(id="fixture", title="Practice", category="lesson", content="Write a typed function.")],
    )
    roadmap = {
        "title": "Frontend Roadmap", "description": "Practice TypeScript.", "duration_weeks": 1,
        "weeks": [{
            "week_number": 1, "title": "Typed functions", "description": "Study function types.",
            "tasks": [{"title": "Write a typed function", "description": "Annotate parameters and return values.",
                       "resource_document_ids": ["fixture"]}],
        }],
    }
    return request, roadmap


def test_native_gemini_roadmap_preserves_structured_validation(
    monkeypatch: pytest.MonkeyPatch,
    sample_roadmap: tuple[RoadmapGenerationRequest, dict[str, object]],
) -> None:
    monkeypatch.setenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/")
    monkeypatch.setenv("LLM_API_KEY", "gemini-test-key")
    monkeypatch.setenv("LLM_MODEL", "models/gemini-3.5-flash-lite")
    request, roadmap = sample_roadmap

    def generate(http_request: httpx.Request) -> httpx.Response:
        assert http_request.url.path == "/v1beta/models/gemini-3.5-flash-lite:generateContent"
        assert http_request.headers["x-goog-api-key"] == "gemini-test-key"
        assert "authorization" not in http_request.headers
        body = json.loads(http_request.content)
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        assert "fixture" in body["systemInstruction"]["parts"][0]["text"]
        assert json.loads(body["contents"][0]["parts"][0]["text"])["target_role"] == request.target_role
        content = json.dumps(roadmap)
        return httpx.Response(200, json={
            "modelVersion": "gemini-native",
            "candidates": [{"content": {"parts": [
                {"thought": True, "text": "internal reasoning"}, {"text": content[:20]}, {"text": content[20:]},
            ]}}],
        })

    mock_client = httpx.Client(transport=httpx.MockTransport(generate))
    monkeypatch.setattr("app.rag.httpx.Client", lambda **_: mock_client)
    result = generate_roadmap(request)
    assert result.model == "gemini-native"
    assert result.roadmap.weeks[0].tasks[0].resource_document_ids == ["fixture"]


@pytest.mark.parametrize(("statuses", "fallback", "models"), [
    ((503, 200), "gemini-3.5-flash-lite", ("gemini-3.1-flash-lite", "gemini-3.1-flash-lite")),
    ((503, 503, 200), "gemini-3.5-flash-lite", ("gemini-3.1-flash-lite", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite")),
    ((503, 503, 503), None, ("gemini-3.1-flash-lite", "gemini-3.1-flash-lite", "gemini-3.1-flash-lite")),
    ((503, 503, 503), "gemini-3.5-flash-lite", ("gemini-3.1-flash-lite", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite")),
    ((400,), "gemini-3.5-flash-lite", ("gemini-3.1-flash-lite",)),
])
def test_native_gemini_roadmap_retries_503_only(
    monkeypatch: pytest.MonkeyPatch,
    sample_roadmap: tuple[RoadmapGenerationRequest, dict[str, object]],
    statuses: tuple[int, ...],
    fallback: str | None,
    models: tuple[str, ...],
) -> None:
    monkeypatch.setenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/")
    monkeypatch.setenv("LLM_API_KEY", "gemini-test-key")
    monkeypatch.setenv("LLM_MODEL", "gemini-3.1-flash-lite")
    if fallback is None:
        monkeypatch.delenv("LLM_FALLBACK_MODEL", raising=False)
    else:
        monkeypatch.setenv("LLM_FALLBACK_MODEL", fallback)
    monkeypatch.setattr("app.rag.sleep", lambda _seconds: None)
    request, roadmap = sample_roadmap
    paths: list[str] = []

    def generate(http_request: httpx.Request) -> httpx.Response:
        paths.append(http_request.url.path)
        status = statuses[len(paths) - 1]
        if status != 200:
            return httpx.Response(status, json={"error": {"status": "UNAVAILABLE" if status == 503 else "INVALID_ARGUMENT"}})
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": json.dumps(roadmap)}]}}],
        })

    client = httpx.Client
    monkeypatch.setattr("app.rag.httpx.Client", lambda **_: client(transport=httpx.MockTransport(generate)))

    if statuses[-1] == 200:
        result = generate_roadmap(request)
        assert result.model == models[-1]
        assert result.roadmap.title == roadmap["title"]
    else:
        with pytest.raises(ProviderResponseError, match=rf"^LLM provider returned HTTP {statuses[-1]}$"):
            generate_roadmap(request)

    assert paths == [f"/v1beta/models/{model}:generateContent" for model in models]


@pytest.mark.parametrize(("body", "status", "reason", "family"), [
    ({"error": {
        "status": "INVALID_ARGUMENT",
        "message": "API key not valid. private-response-content",
        "details": [{
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "reason": "API_KEY_INVALID",
            "metadata": {"credential": "private-response-content"},
        }],
    }}, "INVALID_ARGUMENT", "API_KEY_INVALID", "invalid_key"),
    ({"error": {
        "status": "FAILED_PRECONDITION",
        "message": "User location is not supported for the API use. private-response-content",
    }}, "FAILED_PRECONDITION", "unknown", "region_unsupported"),
    ({"error": {
        "message": "Please enable billing. private-response-content",
    }}, "unknown", "unknown", "billing"),
    ({"error": {
        "message": "The input exceeds the maximum number of tokens allowed. private-response-content",
    }}, "unknown", "unknown", "input_limit"),
    ({"error": {
        "status": "private-response-content",
        "message": "private-response-content",
        "details": [None, {"reason": "API_KEY_INVALID"}, {
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "reason": "private-response-content",
        }],
    }}, "unknown", "unknown", "unknown"),
    ("Malformed provider JSON: private-response-content", "unknown", "unknown", "unknown"),
])
def test_embedding_error_logs_only_safe_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    body: dict[str, object] | str,
    status: str,
    reason: str,
    family: str,
) -> None:
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://generativelanguage.googleapis.com/v1beta")
    monkeypatch.setenv("EMBEDDING_API_KEY", "test-key-must-not-be-logged")
    monkeypatch.setenv("EMBEDDING_MODEL", "gemini-embedding-001")

    def reject(_: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(400, text=body)
        return httpx.Response(400, json=body)

    mock_client = httpx.Client(transport=httpx.MockTransport(reject))
    monkeypatch.setattr("app.rag.httpx.Client", lambda **_: mock_client)

    input_text = "Private query input"
    with pytest.raises(ProviderResponseError, match=r"^Embedding provider returned HTTP 400$"):
        create_embedding(input_text)

    assert caplog.messages == [
        f"Embedding provider request failed provider=gemini http_status=400 input_chars={len(input_text)} "
        f"provider_status={status} provider_reason={reason} message_family={family}"
    ]


def test_roadmap_generation_fails_closed_without_llm_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("LLM_MODEL", "llm-test")
    request = RoadmapGenerationRequest(
        target_role="Backend Engineer",
        current_skills=["JavaScript"],
        missing_skills=["PostgreSQL"],
        documents=[RagDocument(
            id="doc-1",
            title="PostgreSQL fundamentals",
            category="database",
            content="Practice relational modelling and SQL queries.",
        )],
    )
    with pytest.raises(ProviderConfigurationError):
        generate_roadmap(request)
