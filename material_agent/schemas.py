from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=12000)


class AgentRequest(BaseModel):
    message: str = Field(min_length=1, max_length=12000)
    sessionId: str | None = Field(default=None)
    taskId: str | int | None = Field(default=None)
    history: list[ChatMessage] = Field(default_factory=list, max_length=20)

    @field_validator("sessionId", "taskId", mode="before")
    @classmethod
    def normalize_external_id(cls, value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, int):
            value = str(value)
        if not isinstance(value, str):
            raise ValueError("id must be a string or integer")
        value = value.strip()
        if not value:
            return None
        if len(value) > 128 or not all(char.isalnum() or char in "_-" for char in value):
            raise ValueError("id must contain only letters, numbers, underscore, or hyphen")
        return value


class ToolTrace(BaseModel):
    name: str
    arguments: dict[str, Any]
    ok: bool
    duration_ms: int = 0
    error_code: str | None = None


class ResponseSource(BaseModel):
    source: str
    page: int | None = None
    relevance: int = Field(default=0, ge=0, le=100)
    evidence_id: str | None = None
    document_type: str | None = None
    image: str | None = None
    pdf: str | None = None


class AgentResponse(BaseModel):
    sessionId: str
    taskId: str
    answer: str
    toolTrace: list[ToolTrace] = Field(default_factory=list)
    resultType: Literal["success", "candidate", "needs_review", "error"] = "success"
    sources: list[ResponseSource] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class AgentEvent(BaseModel):
    version: Literal["1"] = "1"
    eventId: int = Field(ge=1)
    taskId: str
    sessionId: str
    type: str
    title: str
    description: str
    timestamp: str
    data: dict[str, Any] = Field(default_factory=dict)


class MaterialReference(BaseModel):
    source: str
    relevance: int = Field(default=0, ge=0, le=100)
    image: str = ""
    pdf: str = ""
    page: int | None = None


class MaterialToolResult(BaseModel):
    ok: bool
    operation: Literal["query_material", "query_code"]
    answer: str = ""
    references: list[MaterialReference] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    raw: dict[str, Any] | None = None


class RetrievalEvidence(BaseModel):
    evidence_id: str
    source: str
    page: int | None = None
    content: str
    relevance: int = Field(default=0, ge=0, le=100)
    document_type: str | None = None
    match_method: str | None = None
    image: str | None = None
    pdf: str | None = None


class RetrievalToolResult(BaseModel):
    ok: bool
    query: str
    evidences: list[RetrievalEvidence] = Field(default_factory=list)
    sufficient: bool = False
    warnings: list[str] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
