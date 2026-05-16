import httpx

from fastmail_backup.jmap import FastmailJmapClient, expand_download_url


def test_expand_download_url_quotes_values() -> None:
    url = expand_download_url(
        "https://example.invalid/{accountId}/{blobId}/{name}?type={type}",
        {
            "accountId": "acc 1",
            "blobId": "blob/1",
            "name": "hello world.eml",
            "type": "message/rfc822",
        },
    )
    assert url == "https://example.invalid/acc%201/blob%2F1/hello%20world.eml?type=message%2Frfc822"


def test_client_auth_headers_and_method_call() -> None:
    seen_auth = []
    seen_accept = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        seen_accept.append(request.headers.get("Accept"))
        if request.url.path.endswith("/session"):
            return httpx.Response(
                200,
                json={
                    "apiUrl": "https://api.example.invalid/jmap/api",
                    "downloadUrl": "https://download.example.invalid/{accountId}/{blobId}/{name}?type={type}",
                    "username": "user@example.com",
                    "primaryAccounts": {"urn:ietf:params:jmap:mail": "acc1"},
                    "accounts": {},
                },
            )
        return httpx.Response(
            200,
            json={
                "methodResponses": [
                    [
                        "Mailbox/get",
                        {"list": [{"id": "inbox", "name": "Inbox"}]},
                        "mailboxes",
                    ]
                ]
            },
        )

    client = FastmailJmapClient(
        token="secret",
        session_url="https://api.example.invalid/jmap/session",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    result = client.call("Mailbox/get", {"accountId": "acc1", "ids": None}, "mailboxes")
    assert result["list"][0]["id"] == "inbox"
    assert seen_auth == ["Bearer secret", "Bearer secret"]
    assert seen_accept == ["application/json", "application/json"]


def test_call_many_matches_responses_by_method_call_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session"):
            return httpx.Response(
                200,
                json={
                    "apiUrl": "https://api.example.invalid/jmap/api",
                    "downloadUrl": "https://download.example.invalid/{accountId}/{blobId}/{name}?type={type}",
                    "username": "user@example.com",
                    "primaryAccounts": {"urn:ietf:params:jmap:mail": "acc1"},
                    "accounts": {},
                },
            )
        return httpx.Response(
            200,
            json={
                "methodResponses": [
                    ["Email/get", {"list": [{"id": "a"}]}, "emails"],
                    ["Email/query", {"ids": ["a"]}, "query"],
                ]
            },
        )

    client = FastmailJmapClient(
        token="secret",
        session_url="https://api.example.invalid/jmap/session",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    responses = client.call_many(
        [
            ["Email/query", {"accountId": "acc1"}, "query"],
            ["Email/get", {"accountId": "acc1", "#ids": {"resultOf": "query", "name": "Email/query", "path": "/ids"}}, "emails"],
        ]
    )

    assert responses["query"] == ("Email/query", {"ids": ["a"]})
    assert responses["emails"] == ("Email/get", {"list": [{"id": "a"}]})


def test_download_blob_uses_primary_http_client() -> None:
    seen_paths = []
    seen_accept = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        seen_accept.append(request.headers.get("Accept"))
        if request.url.path.endswith("/session"):
            return session_response()
        return httpx.Response(200, content=b"raw")

    client = FastmailJmapClient(
        token="secret",
        session_url="https://api.example.invalid/jmap/session",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert client.download_blob("blob", "message/rfc822", "a.eml") == b"raw"
    assert seen_paths == ["/jmap/session", "/acc1/blob/a.eml"]
    assert seen_accept == ["application/json", "message/rfc822"]


def test_close_closes_owned_http_client() -> None:
    client = FastmailJmapClient(token="secret")
    owned_clients = list(client._owned_http_clients)

    client.close()

    assert len(owned_clients) == 1
    assert all(http_client.is_closed for http_client in owned_clients)


def session_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "apiUrl": "https://api.example.invalid/jmap/api",
            "downloadUrl": "https://download.example.invalid/{accountId}/{blobId}/{name}?type={type}",
            "username": "user@example.com",
            "primaryAccounts": {"urn:ietf:params:jmap:mail": "acc1"},
            "accounts": {},
        },
    )
