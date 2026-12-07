"""A dependency-free OpenAI-compatible chat client (httpx), for providers such as Gemini.

    client = ChatClient("https://generativelanguage.googleapis.com/v1beta/openai", api_key)
    client.chat.completions.create(model="gemini-3.5-flash-lite", messages=[...], tools=[...])  # -> dict

It has the same call shape as `openai.OpenAI`, so `veil.wrap_openai_compatible` wraps either one.
"""
from __future__ import annotations

import os
import time

import httpx

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"


class ChatAPIError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class _Completions:
    def __init__(self, c: "ChatClient"):
        self.c = c

    def create(self, **kw) -> dict:
        c = self.c
        for attempt in range(c.max_retries + 1):
            r = c._http.post(f"{c.base_url}/chat/completions", json=kw,
                             headers={"Authorization": f"Bearer {c.api_key}"})
            if r.status_code in (429, 500, 502, 503) and attempt < c.max_retries:
                wait = r.headers.get("retry-after")
                time.sleep(min(float(wait) if wait and wait.replace(".", "", 1).isdigit() else 2 * (attempt + 1), 20))
                continue
            if r.status_code >= 400:
                try:
                    body = r.json()
                    err = body[0] if isinstance(body, list) else body
                    msg = (err.get("error") or {}).get("message") or r.text
                except ValueError:
                    msg = r.text
                raise ChatAPIError(r.status_code, msg[:400])
            return r.json()
        raise ChatAPIError(429, "rate limited")  # pragma: no cover


class _Chat:
    def __init__(self, c):
        self.completions = _Completions(c)


class ChatClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 120, max_retries: int = 2):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.max_retries = max_retries
        self._http = httpx.Client(timeout=timeout)
        self.chat = _Chat(self)


def gemini_api_key() -> str | None:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")


def gemini_client(api_key: str | None = None) -> ChatClient:
    key = api_key or gemini_api_key()
    if not key:
        raise RuntimeError("Set GEMINI_API_KEY (free key: https://aistudio.google.com/apikey)")
    return ChatClient(os.environ.get("VEIL_GEMINI_BASE_URL", GEMINI_BASE_URL), key)
