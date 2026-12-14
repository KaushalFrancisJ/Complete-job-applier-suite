"""LangChain BaseChatModel wrapper around Antigravity CLI (`agy -p`) with optional fallbacks."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any, List, Optional, Type, TypeVar

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import BaseModel, Field

T = TypeVar("T", bound=BaseModel)


def _resolve_agy_binary() -> str:
    """Locate the `agy` CLI executable on PATH or standard Windows install paths."""
    found = shutil.which("agy")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(local_app, "agy", "bin", "agy.exe"),
        os.path.join(local_app, "Programs", "agy", "agy.exe"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return "agy"


def _messages_to_prompt(messages: List[BaseMessage]) -> str:
    """Flatten LangChain chat messages into a single prompt for `agy -p`."""
    parts: List[str] = []
    for msg in messages:
        content = msg.content if isinstance(msg.content, str) else json.dumps(msg.content)
        if isinstance(msg, SystemMessage):
            parts.append(f"[SYSTEM]\n{content}")
        elif isinstance(msg, HumanMessage):
            parts.append(f"[USER]\n{content}")
        elif isinstance(msg, AIMessage):
            parts.append(f"[ASSISTANT]\n{content}")
        else:
            parts.append(content)
    return "\n\n".join(parts)


def extract_json_block(text: str) -> Optional[dict[str, Any]]:
    """Extract the first valid JSON object from an LLM response."""
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates = [fenced.group(1)] if fenced else []
    brace_match = re.search(r"\{.*\}", text, re.DOTALL)
    if brace_match:
        candidates.append(brace_match.group(0))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


class AgyBridgeChatModel(BaseChatModel):
    """LangChain BaseChatModel backed by `agy -p <prompt> --effort <effort>`."""

    effort: str = Field(default="low")
    timeout_seconds: int = Field(default=60)
    agy_binary: str = Field(default_factory=_resolve_agy_binary)

    @property
    def _llm_type(self) -> str:
        return "agy-bridge"

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        prompt = _messages_to_prompt(messages)
        timeout = int(kwargs.get("timeout_seconds", self.timeout_seconds))
        effort = str(kwargs.get("effort", self.effort))
        cmd = [self.agy_binary, "-p", prompt, "--effort", effort]

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
            output = (proc.stdout or "").strip()
            if proc.returncode != 0 and not output:
                err = (proc.stderr or f"exit code {proc.returncode}").strip()
                raise RuntimeError(f"agy CLI failed: {err}")
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"agy CLI timed out after {timeout}s") from exc

        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=output))])


def get_chat_model(config: Optional[dict[str, Any]] = None) -> BaseChatModel:
    """Build primary ChatModel (AgyBridge) or configured fallback."""
    llm_cfg = (config or {}).get("llm", {})
    primary = llm_cfg.get("primary", "agy")
    timeout = int(llm_cfg.get("agy_timeout_seconds", 60))
    effort = str(llm_cfg.get("agy_effort", "low"))

    if primary == "agy":
        return AgyBridgeChatModel(effort=effort, timeout_seconds=timeout)

    if primary == "groq" and os.environ.get("GROQ_API_KEY"):
        from langchain_groq import ChatGroq  # type: ignore

        return ChatGroq(model=llm_cfg.get("fallback_model") or "llama-3.3-70b-versatile")

    if primary == "gemini" and os.environ.get("GEMINI_API_KEY"):
        from langchain_google_genai import ChatGoogleGenerativeAI  # type: ignore

        return ChatGoogleGenerativeAI(
            model=llm_cfg.get("fallback_model") or "gemini-2.5-flash"
        )

    return AgyBridgeChatModel(effort=effort, timeout_seconds=timeout)


def _get_fallback_model(config: Optional[dict[str, Any]] = None) -> Optional[BaseChatModel]:
    """Return optional fallback ChatModel if configured and API key is available."""
    llm_cfg = (config or {}).get("llm", {})
    provider = llm_cfg.get("fallback_provider", "none")
    model_name = llm_cfg.get("fallback_model", "")
    if provider == "groq" and os.environ.get("GROQ_API_KEY"):
        from langchain_groq import ChatGroq  # type: ignore

        return ChatGroq(model=model_name or "llama-3.3-70b-versatile")
    if provider == "gemini" and os.environ.get("GEMINI_API_KEY"):
        from langchain_google_genai import ChatGoogleGenerativeAI  # type: ignore

        return ChatGoogleGenerativeAI(model=model_name or "gemini-2.5-flash")
    return None


def invoke_structured(
    model: BaseChatModel,
    schema: Type[T],
    system_prompt: str,
    user_prompt: str,
    config: Optional[dict[str, Any]] = None,
) -> T:
    """Invoke a ChatModel and parse its JSON response into a Pydantic model, with fallback."""
    schema_hint = json.dumps(schema.model_json_schema(), indent=2)
    full_user = (
        f"{user_prompt}\n\n"
        f"Respond ONLY with a valid JSON object matching this schema (no markdown commentary):\n"
        f"```json\n{schema_hint}\n```"
    )
    messages: List[BaseMessage] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=full_user),
    ]

    last_err: Optional[Exception] = None
    candidates: List[BaseChatModel] = [model]
    fallback = _get_fallback_model(config)
    if fallback is not None:
        candidates.append(fallback)

    for candidate in candidates:
        try:
            response = candidate.invoke(messages)
            raw_text = response.content if isinstance(response.content, str) else str(response.content)
            parsed = extract_json_block(raw_text)
            if parsed is None:
                raise ValueError(f"Could not extract JSON from response: {raw_text[:200]}")
            return schema.model_validate(parsed)
        except Exception as exc:
            last_err = exc
            continue

    raise RuntimeError(f"Structured LLM invocation failed: {last_err}")
