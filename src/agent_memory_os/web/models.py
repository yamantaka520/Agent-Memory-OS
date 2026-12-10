"""Request/response models and shared state for the Web API."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ..client import MemoryClient
from ..schema import (
    MemoryRecord,
    PUBLIC_MEMORY_SCOPES,
    PUBLIC_MEMORY_TYPES,
    SearchResult,
    VALID_LINK_RELATIONS,
)


@dataclass
class WebContext:
    """Shared per-app dependencies passed to every Web router."""

    client: MemoryClient
    lock: threading.Lock
    home: str | Path | None
    sync_secret: bytes | None
    api_token: str | None = None
    ro_token: str | None = None
    sync_token: str | None = None


class AddMemoryRequest(BaseModel):
    content: str = Field(min_length=1)
    owner: str = "default"
    scope: str = "user"
    type: str = "note"
    summary: str | None = None
    tags: list[str] = Field(default_factory=list)
    visibility: list[str] = Field(default_factory=list)
    source: dict[str, Any] = Field(default_factory=dict)
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    expires_at: str | None = None
    decay_policy: str = "exponential"
    pinned: bool = False
    auto_link: bool = False

    @field_validator("scope")
    @classmethod
    def _valid_scope(cls, value: str) -> str:
        if value not in PUBLIC_MEMORY_SCOPES:
            raise ValueError(f"scope must be one of {sorted(PUBLIC_MEMORY_SCOPES)}")
        return value

    @field_validator("type")
    @classmethod
    def _valid_type(cls, value: str) -> str:
        if value not in PUBLIC_MEMORY_TYPES:
            raise ValueError(f"type must be one of {sorted(PUBLIC_MEMORY_TYPES)}")
        return value

    @field_validator("expires_at")
    @classmethod
    def _valid_expires_at(cls, value: str | None) -> str | None:
        # Expiry gates compare this lexicographically against ISO-8601 UTC
        # "now"; a non-ISO value would silently make the memory permanently
        # expired (or never-expiring) with no error anywhere.
        if value is None:
            return value
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("expires_at must be an ISO-8601 timestamp") from exc
        return value


class UpdateMemoryRequest(BaseModel):
    content: str | None = Field(default=None, min_length=1)
    summary: str | None = None
    scope: str | None = None
    type: str | None = None
    tags: list[str] | None = None
    visibility: list[str] | None = None
    source: dict[str, Any] | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    importance: float | None = Field(default=None, ge=0.0, le=1.0)
    expires_at: str | None = None
    pinned: bool | None = None
    decay_policy: str | None = None

    @field_validator("scope")
    @classmethod
    def _valid_scope(cls, value: str | None) -> str | None:
        if value is not None and value not in PUBLIC_MEMORY_SCOPES:
            raise ValueError(f"scope must be one of {sorted(PUBLIC_MEMORY_SCOPES)}")
        return value

    @field_validator("type")
    @classmethod
    def _valid_type(cls, value: str | None) -> str | None:
        if value is not None and value not in PUBLIC_MEMORY_TYPES:
            raise ValueError(f"type must be one of {sorted(PUBLIC_MEMORY_TYPES)}")
        return value

    @field_validator("expires_at")
    @classmethod
    def _valid_expires_at(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("expires_at must be an ISO-8601 timestamp") from exc
        return value


class LinkRequest(BaseModel):
    src_id: str = Field(min_length=1)
    dst_id: str = Field(min_length=1)
    relation: str = "related_to"
    weight: float = Field(default=0.5, ge=0.0, le=1.0)

    @field_validator("relation")
    @classmethod
    def _valid_relation(cls, value: str) -> str:
        if value not in VALID_LINK_RELATIONS:
            raise ValueError(f"relation must be one of {sorted(VALID_LINK_RELATIONS)}")
        return value


class AgentRequest(BaseModel):
    id: str = Field(min_length=1)
    display_name: str = ""
    kind: str = "custom"
    # None = leave team membership alone (managed in the Teams tab); a list
    # reconciles it. So editing an agent's name never wipes its memberships.
    teams: list[str] | None = None
    notes: str = ""


class TeamRequest(BaseModel):
    id: str = Field(min_length=1)
    name: str = ""


class TeamRenameRequest(BaseModel):
    new_id: str = Field(min_length=1)
    # None keeps the current display name (or follows the id if it mirrored it);
    # a string sets it explicitly.
    name: str | None = None


class ProjectRequest(BaseModel):
    id: str = Field(min_length=1)
    team_id: str = Field(min_length=1)
    name: str = ""


class MemberRequest(BaseModel):
    agent_id: str = Field(min_length=1)
    # `actor` is accepted for backward compatibility but IGNORED for audit
    # attribution: under the single shared token the server cannot authenticate
    # a per-user identity, so a client-supplied actor would be forgeable. Web
    # membership changes are recorded with the fixed channel actor "web".
    actor: str = "local"


class PeerRequest(BaseModel):
    url: str = Field(min_length=8)
    token: str | None = None
    policy: str = "shared"
    name: str = ""


class PairingRedeemRequest(BaseModel):
    code: str = Field(min_length=12)
    envelope: str = Field(min_length=8)


class NodeUpdateRequest(BaseModel):
    node_name: str = Field(min_length=1, max_length=80)


class AgentRenameRequest(BaseModel):
    old_id: str = Field(min_length=1)
    new_id: str = Field(min_length=1)


class OwnerReassignRequest(BaseModel):
    old_owner: str = Field(min_length=1)
    new_owner: str = Field(min_length=1)
    register_target: bool = True


class FleetTriggerRequest(BaseModel):
    action: str = Field(pattern="^(sync|update)$")
    url: str = ""


class ShareRequest(BaseModel):
    actor: str = Field(min_length=1)
    to_agent: str | None = None
    to_team: str | None = None
    to_project: str | None = None
    deidentify: bool = False


class RecallFeedbackRequest(BaseModel):
    memory_ids: list[str] = Field(min_length=1)
    helpful: bool = True
    create_colinks: bool = False
    requester_agent_id: str | None = None
    requester_team_id: str | None = None


def _record_payload(record: MemoryRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "content": record.content,
        "owner": record.owner,
        "scope": record.scope,
        "type": record.type,
        "summary": record.summary,
        "tags": record.tags,
        "visibility": record.visibility,
        "source": record.source,
        "confidence": record.confidence,
        "importance": record.importance,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "expires_at": record.expires_at,
        "decay_policy": record.decay_policy,
        "pinned": record.pinned,
        "access_count": record.access_count,
    }


def _search_result_payload(result: SearchResult) -> dict[str, Any]:
    return _record_payload(result.record) | {
        "score": result.score,
        "reason": result.reason,
    }

