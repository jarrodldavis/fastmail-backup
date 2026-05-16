from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

CORE_CAPABILITY = "urn:ietf:params:jmap:core"
MAIL_CAPABILITY = "urn:ietf:params:jmap:mail"
SESSION_URL = "https://api.fastmail.com/jmap/session"


class JmapError(RuntimeError):
    """Raised when Fastmail returns an invalid or failing JMAP response."""


@dataclass(frozen=True)
class JmapSession:
    raw: dict[str, Any]
    api_url: str
    download_url: str
    username: str
    account_id: str


class FastmailJmapClient:
    def __init__(
        self,
        token: str,
        session_url: str = SESSION_URL,
        timeout: float = 60.0,
        max_retries: int = 3,
        http_client: httpx.Client | None = None,
        blob_clients: int = 1,
        blob_http_clients: list[httpx.Client] | None = None,
        http2: bool = True,
    ) -> None:
        self.token = token
        self.session_url = session_url
        self.timeout = timeout
        self.max_retries = max_retries
        self.http2 = http2
        self.http = http_client or httpx.Client(timeout=timeout, http2=http2)
        self._owned_http_clients: list[httpx.Client] = [] if http_client is not None else [self.http]
        if blob_http_clients is not None:
            self._blob_http_clients = blob_http_clients
        elif blob_clients <= 1:
            self._blob_http_clients = [self.http]
        else:
            self._blob_http_clients = [httpx.Client(timeout=timeout, http2=http2) for _ in range(blob_clients)]
            self._owned_http_clients.extend(self._blob_http_clients)
        self.blob_clients = len(self._blob_http_clients)
        self._blob_client_index = 0
        self._blob_client_lock = threading.Lock()
        self._session: JmapSession | None = None

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }

    def get_session(self) -> JmapSession:
        if self._session is not None:
            return self._session

        response = self._request_with_retries("GET", self.session_url, headers=self.headers)
        data = response.json()
        account_id = data.get("primaryAccounts", {}).get(MAIL_CAPABILITY)
        if not account_id:
            account_id = self._find_mail_account(data)
        if not account_id:
            raise JmapError("No JMAP mail account is available for this token.")

        self._session = JmapSession(
            raw=data,
            api_url=data["apiUrl"],
            download_url=data["downloadUrl"],
            username=data.get("username", ""),
            account_id=account_id,
        )
        return self._session

    def call(self, method: str, arguments: dict[str, Any], method_call_id: str = "0") -> dict[str, Any]:
        """Run one JMAP method call and return its response arguments."""
        responses = self.call_many([[method, arguments, method_call_id]])
        name, result = responses[method_call_id]
        if name != method:
            raise JmapError(f"Unexpected JMAP response {name!r} for {method!r}.")
        return result

    def call_many(
        self,
        method_calls: list[list[Any]],
        using: list[str] | None = None,
    ) -> dict[str, tuple[str, dict[str, Any]]]:
        """Run multiple JMAP calls.

        Each method call has a client-supplied method_call_id. The server echoes
        that id in methodResponses so callers can match responses to requests.
        """
        session = self.get_session()
        payload = {
            "using": using or [CORE_CAPABILITY, MAIL_CAPABILITY],
            "methodCalls": method_calls,
        }
        response = self._request_with_retries(
            "POST",
            session.api_url,
            headers={**self.headers, "Content-Type": "application/json"},
            json=payload,
        )
        data = response.json()
        method_responses = data.get("methodResponses") or []
        if not method_responses:
            raise JmapError("No JMAP responses returned.")

        responses: dict[str, tuple[str, dict[str, Any]]] = {}
        for name, result, returned_method_call_id in method_responses:
            if name == "error":
                raise JmapError(f"{returned_method_call_id} failed: {result}")
            responses[returned_method_call_id] = (name, result)
        return responses

    def download_blob(self, blob_id: str, media_type: str, name: str) -> bytes:
        session = self.get_session()
        url = expand_download_url(
            session.download_url,
            {
                "accountId": session.account_id,
                "blobId": blob_id,
                "type": media_type,
                "name": name,
            },
        )
        response = self._request_with_retries(
            "GET",
            url,
            http_client=self._next_blob_http_client(),
            headers=self.headers,
        )
        return response.content

    def close(self) -> None:
        for client in self._owned_http_clients:
            client.close()

    def __enter__(self) -> FastmailJmapClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        del exc_type, exc, traceback
        self.close()

    def _next_blob_http_client(self) -> httpx.Client:
        if len(self._blob_http_clients) == 1:
            return self._blob_http_clients[0]
        with self._blob_client_lock:
            client = self._blob_http_clients[self._blob_client_index]
            self._blob_client_index = (self._blob_client_index + 1) % len(self._blob_http_clients)
            return client

    def _request_with_retries(
        self,
        method: str,
        url: str,
        http_client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        client = http_client or self.http
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = client.request(method, url, **kwargs)
                if response.status_code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                    time.sleep(self._retry_delay(response, attempt))
                    continue
                response.raise_for_status()
                return response
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                time.sleep(2**attempt)
        raise JmapError(f"HTTP request failed: {last_error}") from last_error

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return float(retry_after)
            except ValueError:
                pass
        return float(2**attempt)

    def _find_mail_account(self, data: dict[str, Any]) -> str | None:
        for account_id, account in (data.get("accounts") or {}).items():
            if MAIL_CAPABILITY in (account.get("accountCapabilities") or {}):
                return account_id
        return None


def expand_download_url(template: str, values: dict[str, str]) -> str:
    quoted = {key: quote(value, safe="") for key, value in values.items()}
    # Fastmail/JMAP templates are URI Template level 1. This covers the simple
    # "{name}" variable form used by the session downloadUrl.
    for key, value in quoted.items():
        template = template.replace("{" + key + "}", value)
    return template
