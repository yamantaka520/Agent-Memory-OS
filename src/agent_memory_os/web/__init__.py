"""Modular FastAPI routers, models, and middleware for AgentMemoryOS Web UI."""

from .auth import install_middlewares
from .federation import build_federation_router
from .memories import build_memories_router
from .models import (
    AddMemoryRequest,
    AgentRenameRequest,
    AgentRequest,
    FleetTriggerRequest,
    LinkRequest,
    MemberRequest,
    NodeUpdateRequest,
    OwnerReassignRequest,
    PairingRedeemRequest,
    PeerRequest,
    ProjectRequest,
    RecallFeedbackRequest,
    ShareRequest,
    TeamRenameRequest,
    TeamRequest,
    UpdateMemoryRequest,
    WebContext,
    _record_payload,
    _search_result_payload,
)
from .ops import build_ops_router
from .org import build_org_router

__all__ = [
    "AddMemoryRequest",
    "AgentRenameRequest",
    "AgentRequest",
    "FleetTriggerRequest",
    "LinkRequest",
    "MemberRequest",
    "NodeUpdateRequest",
    "OwnerReassignRequest",
    "PairingRedeemRequest",
    "PeerRequest",
    "ProjectRequest",
    "RecallFeedbackRequest",
    "ShareRequest",
    "TeamRenameRequest",
    "TeamRequest",
    "UpdateMemoryRequest",
    "WebContext",
    "_record_payload",
    "_search_result_payload",
    "build_federation_router",
    "build_memories_router",
    "build_ops_router",
    "build_org_router",
    "install_middlewares",
]
