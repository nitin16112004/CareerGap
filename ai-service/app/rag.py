from __future__ import annotations

import json
import logging
import os
from time import monotonic, sleep
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator


DEFAULT_OPENAI_COMPATIBLE_BASE_URL = "https://api.openai.com/v1"
GEMINI_DEVELOPER_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
EXPECTED_EMBEDDING_DIMENSION = int(os.getenv("RAG_EMBEDDING_DIMENSION", "1536"))
logger = logging.getLogger(__name__)

GEMINI_ERROR_STATUSES = frozenset({
    "INVALID_ARGUMENT", "FAILED_PRECONDITION", "UNAUTHENTICATED", "PERMISSION_DENIED",
    "NOT_FOUND", "RESOURCE_EXHAUSTED", "DEADLINE_EXCEEDED", "INTERNAL", "UNAVAILABLE",
})
GEMINI_ERROR_REASONS = frozenset({
    "API_KEY_INVALID", "API_KEY_EXPIRED", "API_KEY_SERVICE_BLOCKED", "API_KEY_IP_ADDRESS_BLOCKED",
    "API_KEY_HTTP_REFERRER_BLOCKED", "CREDENTIALS_MISSING", "SERVICE_DISABLED",
    "CONSUMER_INVALID", "BILLING_DISABLED", "BILLING_NOT_ACTIVE", "RATE_LIMIT_EXCEEDED",
    "QUOTA_EXCEEDED", "LOCATION_POLICY_VIOLATED",
})
GEMINI_ERROR_MESSAGE_FAMILIES = {
    "region_unsupported": ("user location is not supported", "your region is not supported"),
    "invalid_key": ("api key not valid", "invalid api key", "api key is invalid", "api key has expired", "api key was reported as leaked"),
    "billing": ("failed precondition: billing", "billing is not enabled", "enable billing", "billing account is disabled", "insufficient credits"),
    "input_limit": ("maximum number of tokens allowed", "input text is too long", "input is too long", "input token limit", "maximum sequence length"),
}


class ProviderConfigurationError(RuntimeError):
    pass


class ProviderResponseError(RuntimeError):
    pass


class ProviderTimeoutError(ProviderResponseError):
    pass


class EmbeddingRequest(BaseModel):
    input: str = Field(min_length=3, max_length=12000)


class EmbeddingResponse(BaseModel):
    embedding: list[float]
    model: str

    @field_validator("embedding")
    @classmethod
    def validate_embedding_dimension(cls, value: list[float]) -> list[float]:
        if len(value) != EXPECTED_EMBEDDING_DIMENSION:
            raise ValueError(
                f"Embedding provider returned {len(value)} dimensions; expected {EXPECTED_EMBEDDING_DIMENSION}."
            )
        return value


class RagDocument(BaseModel):
    id: str
    title: str
    category: str
    content: str = Field(min_length=1, max_length=30000)
    source_url: str | None = None
    similarity: float | None = None


class RoadmapGenerationRequest(BaseModel):
    target_role: str = Field(min_length=1, max_length=200)
    current_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(min_length=1)
    recommended_skills: list[str] = Field(default_factory=list)
    career_goal: str | None = Field(default=None, max_length=2000)
    duration_weeks: int | None = Field(default=None, ge=1, le=24)
    documents: list[RagDocument] = Field(min_length=1, max_length=12)


class RoadmapTask(BaseModel):
    title: str = Field(min_length=3, max_length=220)
    description: str = Field(min_length=3, max_length=2000)
    skill: str | None = Field(default=None, max_length=200)
    resource_document_ids: list[str] = Field(default_factory=list, max_length=5)


class RoadmapWeek(BaseModel):
    week_number: int = Field(ge=1, le=24)
    title: str = Field(min_length=3, max_length=220)
    description: str = Field(min_length=3, max_length=2000)
    tasks: list[RoadmapTask] = Field(min_length=1, max_length=10)


class RoadmapPlan(BaseModel):
    title: str = Field(min_length=3, max_length=220)
    description: str = Field(min_length=3, max_length=4000)
    duration_weeks: int = Field(ge=1, le=24)
    weeks: list[RoadmapWeek] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def validate_week_structure(self) -> "RoadmapPlan":
        if self.duration_weeks != len(self.weeks):
            raise ValueError("duration_weeks must equal the number of generated weeks")
        expected = list(range(1, len(self.weeks) + 1))
        actual = [week.week_number for week in self.weeks]
        if actual != expected:
            raise ValueError("Roadmap weeks must be sequential and start at week 1")
        return self


class RoadmapGenerationResponse(BaseModel):
    roadmap: RoadmapPlan
    model: str


def rag_provider_status() -> dict[str, bool]:
    return {
        "embedding_configured": all(os.getenv(name, "").strip() for name in ("EMBEDDING_API_KEY", "EMBEDDING_MODEL")),
        "llm_configured": all(os.getenv(name, "").strip() for name in ("LLM_API_KEY", "LLM_MODEL")),
    }


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ProviderConfigurationError(f"{name} is required for RAG generation")
    return value


def _provider_base_url(name: str) -> str:
    return os.getenv(name, DEFAULT_OPENAI_COMPATIBLE_BASE_URL).strip().rstrip("/")


def _provider_timeout() -> float:
    raw = os.getenv("AI_PROVIDER_TIMEOUT_SECONDS", "45")
    try:
        return max(5.0, min(float(raw), 120.0))
    except ValueError:
        return 45.0


def _gemini_error_summary(response: httpx.Response) -> tuple[str, str, str]:
    # Provider errors can echo inputs and credentials. Return only fixed labels.
    try:
        payload = response.json()
    except (ValueError, RecursionError):
        return "unknown", "unknown", "unknown"

    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return "unknown", "unknown", "unknown"

    status = error.get("status")
    provider_status = status if isinstance(status, str) and status in GEMINI_ERROR_STATUSES else "unknown"
    provider_reason = "unknown"
    details = error.get("details")
    if isinstance(details, list):
        for detail in details:
            if not isinstance(detail, dict) or detail.get("@type") != "type.googleapis.com/google.rpc.ErrorInfo":
                continue
            reason = detail.get("reason")
            if isinstance(reason, str) and reason in GEMINI_ERROR_REASONS:
                provider_reason = reason
                break

    message = error.get("message")
    normalized = message.lower() if isinstance(message, str) else ""
    message_family = next((
        family for family, phrases in GEMINI_ERROR_MESSAGE_FAMILIES.items()
        if any(phrase in normalized for phrase in phrases)
    ), "unknown")
    return provider_status, provider_reason, message_family


def create_embedding(text: str) -> EmbeddingResponse:
    api_key = _required_env("EMBEDDING_API_KEY")
    model = _required_env("EMBEDDING_MODEL")
    base_url = _provider_base_url("EMBEDDING_BASE_URL")
    is_gemini = base_url in (GEMINI_DEVELOPER_API_BASE_URL, f"{GEMINI_DEVELOPER_API_BASE_URL}/openai")

    if is_gemini:
        model_id = quote(model.removeprefix("models/"), safe="")
        endpoint = f"{GEMINI_DEVELOPER_API_BASE_URL}/models/{model_id}:embedContent"
        headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
        request_body = {
            "content": {"parts": [{"text": text}]},
            "outputDimensionality": EXPECTED_EMBEDDING_DIMENSION,
        }
    else:
        endpoint = f"{base_url}/embeddings"
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        request_body = {"model": model, "input": text}

    with httpx.Client(timeout=_provider_timeout()) as client:
        response = client.post(endpoint, headers=headers, json=request_body)

    if response.status_code >= 400:
        provider_status, provider_reason, message_family = (
            _gemini_error_summary(response) if is_gemini else ("unknown", "unknown", "unknown")
        )
        logger.warning(
            "Embedding provider request failed provider=%s http_status=%d input_chars=%d "
            "provider_status=%s provider_reason=%s message_family=%s",
            "gemini" if is_gemini else "openai-compatible",
            response.status_code,
            len(text),
            provider_status,
            provider_reason,
            message_family,
        )
        raise ProviderResponseError(f"Embedding provider returned HTTP {response.status_code}")

    try:
        payload = response.json()
        if is_gemini:
            vector = payload["embedding"]["values"]
            response_model = model
        else:
            vector = payload["data"][0]["embedding"]
            response_model = str(payload.get("model") or model)
    except (ValueError, KeyError, IndexError, TypeError) as error:
        raise ProviderResponseError("Embedding provider returned an invalid response") from error

    return EmbeddingResponse(embedding=vector, model=response_model)


def _roadmap_system_prompt(document_ids: set[str]) -> str:
    allowed_ids = ", ".join(sorted(document_ids))
    return (
        "You are CareerGuid AI's roadmap planner. Build a realistic, week-wise learning roadmap using only "
        "the supplied user facts and retrieved knowledge-base context. Do not invent employers, certifications, "
        "achievements, salaries, or external facts. Every resource_document_id must be one of these provided IDs: "
        f"{allowed_ids}. Return JSON only, with keys title, description, duration_weeks, weeks. Each week must have "
        "week_number, title, description, tasks. Each task must have title, description, resource_document_ids, "
        "and skill. For a task focused on one skill, copy the exact skill name from missing_skills or "
        "recommended_skills. For a broader task such as a review or project, set skill to null. "
        "Weeks must be sequential from 1 and duration_weeks must equal the number of weeks."
    )


def _roadmap_user_prompt(request: RoadmapGenerationRequest) -> str:
    context = [
        {
            "id": document.id,
            "title": document.title,
            "category": document.category,
            "content": document.content,
            "similarity": document.similarity,
        }
        for document in request.documents
    ]
    payload: dict[str, Any] = {
        "target_role": request.target_role,
        "current_skills": request.current_skills,
        "missing_skills": request.missing_skills,
        "recommended_skills": request.recommended_skills,
        "career_goal": request.career_goal,
        "requested_duration_weeks": request.duration_weeks,
        "retrieved_context": context,
    }
    return json.dumps(payload, ensure_ascii=False)


def generate_roadmap(request: RoadmapGenerationRequest) -> RoadmapGenerationResponse:
    api_key = _required_env("LLM_API_KEY")
    model = _required_env("LLM_MODEL")
    base_url = _provider_base_url("LLM_BASE_URL")
    document_ids = {document.id for document in request.documents}
    system_prompt = _roadmap_system_prompt(document_ids)
    user_prompt = _roadmap_user_prompt(request)
    native_gemini = base_url == GEMINI_DEVELOPER_API_BASE_URL

    if native_gemini:
        headers = {"x-goog-api-key": api_key}
        request_body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
    else:
        endpoint = f"{base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}"}
        request_body = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
        }

    timeout = _provider_timeout()
    try:
        with httpx.Client(timeout=timeout) as client:
            if native_gemini:
                deadline = monotonic() + timeout
                fallback_model = os.getenv("LLM_FALLBACK_MODEL", "").strip() or model
                attempts = ((0, model), (1, model), (2, fallback_model))
                for attempt, (delay, attempt_model) in enumerate(attempts, start=1):
                    if delay:
                        if deadline - monotonic() < delay + 1:
                            break
                        sleep(delay)
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise ProviderTimeoutError("AI roadmap provider timed out. Please try again.")
                    model = attempt_model
                    model_id = quote(model.removeprefix("models/"), safe="")
                    endpoint = f"{base_url}/models/{model_id}:generateContent"
                    response = client.post(endpoint, headers=headers, json=request_body, timeout=remaining)
                    if response.status_code != 503:
                        break
                    logger.info("Gemini roadmap provider unavailable attempt=%d", attempt)
            else:
                response = client.post(endpoint, headers=headers, json=request_body)
    except httpx.TimeoutException as error:
        raise ProviderTimeoutError("AI roadmap provider timed out. Please try again.") from error
    except httpx.RequestError as error:
        raise ProviderResponseError("AI roadmap provider could not be reached. Please try again.") from error

    if response.status_code >= 400:
        if native_gemini:
            status, reason, family = _gemini_error_summary(response)
            logger.warning(
                "Gemini roadmap request failed http_status=%d provider_status=%s provider_reason=%s message_family=%s",
                response.status_code, status, reason, family,
            )
        raise ProviderResponseError(f"LLM provider returned HTTP {response.status_code}")

    try:
        payload = response.json()
        if native_gemini:
            parts = payload["candidates"][0]["content"]["parts"]
            content = "".join(part["text"] for part in parts if "text" in part and not part.get("thought"))
            response_model = str(payload.get("modelVersion") or model)
        else:
            content = payload["choices"][0]["message"]["content"]
            response_model = str(payload.get("model") or model)
        parsed = json.loads(content)
    except (ValueError, KeyError, IndexError, TypeError, json.JSONDecodeError) as error:
        raise ProviderResponseError("LLM provider returned invalid roadmap JSON") from error

    roadmap = RoadmapPlan.model_validate(parsed)
    invalid_ids = {
        document_id
        for week in roadmap.weeks
        for task in week.tasks
        for document_id in task.resource_document_ids
        if document_id not in document_ids
    }
    if invalid_ids:
        raise ProviderResponseError("LLM roadmap referenced knowledge documents that were not retrieved")

    return RoadmapGenerationResponse(roadmap=roadmap, model=response_model)
