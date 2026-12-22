"""Minimal client for Ollama (https://ollama.com), which runs open models locally."""
from __future__ import annotations

import ipaddress
import json
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

DEFAULT_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen3.5:4b"


class OllamaError(RuntimeError):
    """The model could not be used."""


class OllamaClient:
    def __init__(self, url: str = DEFAULT_URL, model: str = DEFAULT_MODEL) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"Invalid Ollama address '{url}' (expected http://HOST:PORT).")
        self.url = url.rstrip("/")
        self.host = parts.hostname
        self.model = model

    @property
    def is_local(self) -> bool:
        """Whether the design stays on this computer. Ollama runs ``cloud`` models remotely."""
        if "cloud" in self.model.rpartition(":")[2]:
            return False
        if self.host == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False

    def ask(self, system: str, prompt: str, schema: dict[str, Any], timeout: float
            ) -> dict[str, Any]:
        """The model's answer as a JSON object that follows ``schema``."""
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system}, {"role": "user", "content": prompt},
            ],
            "stream": False,
            "think": False,
            "format": schema,
            # The default context is too short on small machines and cuts the prompt silently.
            "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 800},
        }
        request = urllib.request.Request(
            f"{self.url}/api/chat", json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
        # A local model must not be reached through a proxy, which would see the RTL.
        proxies = urllib.request.ProxyHandler({} if self.is_local else None)
        try:
            with urllib.request.build_opener(proxies).open(request, timeout=timeout) as reply:
                answer = json.loads(json.load(reply)["message"]["content"])
        except urllib.error.HTTPError as exc:
            hint = f"; run: ollama pull {self.model}" if exc.code == 404 else ""
            raise OllamaError(f"Ollama answered {exc.code} for model {self.model}{hint}") from None
        except TimeoutError:
            raise OllamaError(f"model {self.model} did not answer in time") from None
        except (urllib.error.URLError, ConnectionError) as exc:
            if isinstance(getattr(exc, "reason", None), TimeoutError):
                raise OllamaError(f"model {self.model} did not answer in time") from None
            raise OllamaError(
                f"no Ollama at {self.url}; install it from https://ollama.com and run: "
                f"ollama pull {self.model}"
            ) from None
        except (ValueError, KeyError, TypeError):
            raise OllamaError(f"model {self.model} gave no usable answer") from None
        if not isinstance(answer, dict):
            raise OllamaError(f"model {self.model} gave no usable answer")
        return answer
