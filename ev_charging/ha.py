"""Kleine client voor de Home Assistant REST API (zonder extra dependencies)."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class HAError(Exception):
    def __init__(self, status: int | None, message: str):
        super().__init__(f"HA {status}: {message}")
        self.status = status


class HAClient:
    def __init__(self, url: str, token: str, timeout: float = 15):
        if not token:
            raise ValueError("HA_TOKEN ontbreekt")
        self.url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self.timeout = timeout

    def _request(self, method: str, path: str, body: Any = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=self._headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise HAError(e.code, e.read().decode(errors="replace")[:300]) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise HAError(None, str(e)) from None

    def call_service(self, domain: str, service: str, data: dict, return_response: bool = False) -> Any:
        path = f"/api/services/{domain}/{service}" + ("?return_response" if return_response else "")
        result = self._request("POST", path, data)
        if return_response and isinstance(result, dict):
            return result.get("service_response", result)
        return result

    def config_entry_id(self, domain: str) -> str | None:
        entries = self._request("GET", f"/api/config/config_entries/entry?domain={domain}")
        return entries[0]["entry_id"] if entries else None
