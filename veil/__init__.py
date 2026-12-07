"""Veil — ask AI about your data without showing it a single customer."""
from .entities import Entity, LeakError, RedactionResult, RehydrationResult, TOKEN_TYPES
from .session import Session
from .policy import Policy, PolicyError, load_policy
from .vault import Vault
from .adapters.anthropic import wrap_anthropic, VeilAnthropic
from .adapters.openai_compat import wrap_openai_compatible
from .adapters.http_chat import ChatClient, gemini_client

__version__ = "0.1.0"
__all__ = [
    "Session", "Vault", "Entity", "LeakError", "RedactionResult", "RehydrationResult", "TOKEN_TYPES",
    "wrap_anthropic", "VeilAnthropic", "wrap_openai_compatible", "ChatClient", "gemini_client", "Policy", "PolicyError", "load_policy",
]
