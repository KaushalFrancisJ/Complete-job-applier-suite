"""LLM integration layer: LangChain BaseChatModel wrapping AgyBridge with optional API fallbacks."""

from src.llm.agy_chat_model import AgyBridgeChatModel, get_chat_model, invoke_structured
from src.llm.schemas import (
    FactCheckResult,
    HiringManagerAudit,
    RoleEvaluation,
    TailoredResumeContent,
)

__all__ = [
    "AgyBridgeChatModel",
    "FactCheckResult",
    "HiringManagerAudit",
    "RoleEvaluation",
    "TailoredResumeContent",
    "get_chat_model",
    "invoke_structured",
]
