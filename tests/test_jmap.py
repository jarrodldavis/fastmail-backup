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

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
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


def test_blob_clients_defaults_to_primary_http_client() -> None:
    seen_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/session"):
            return session_response()
        return httpx.Response(200, content=b"raw")

    client = FastmailJmapClient(
        token="secret",
        session_url="https://api.example.invalid/jmap/session",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert client.blob_clients == 1
    assert client.download_blob("blob", "message/rfc822", "a.eml") == b"raw"
    assert seen_paths == ["/jmap/session", "/acc1/blob/a.eml"]


def test_blob_client_pool_routes_downloads_across_clients() -> None:
    seen_blob_clients = []

    def primary_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session"):
            return session_response()
        return httpx.Response(
            200,
            json={"methodResponses": [["Mailbox/get", {"list": []}, "mailboxes"]]},
        )

    def blob_handler(name: str):
        def handler(request: httpx.Request) -> httpx.Response:
            seen_blob_clients.append(name)
            return httpx.Response(200, content=name.encode())

        return handler

    client = FastmailJmapClient(
        token="secret",
        session_url="https://api.example.invalid/jmap/session",
        http_client=httpx.Client(transport=httpx.MockTransport(primary_handler)),
        blob_http_clients=[
            httpx.Client(transport=httpx.MockTransport(blob_handler("blob-a"))),
            httpx.Client(transport=httpx.MockTransport(blob_handler("blob-b"))),
        ],
    )

    bodies = [client.download_blob(f"b{index}", "message/rfc822", "a.eml") for index in range(4)]

    assert client.blob_clients == 2
    assert seen_blob_clients == ["blob-a", "blob-b", "blob-a", "blob-b"]
    assert sorted(bodies) == [b"blob-a", b"blob-a", b"blob-b", b"blob-b"]

    result = client.call("Mailbox/get", {"accountId": "acc1", "ids": None}, "mailboxes")
    assert result == {"list": []}
    assert seen_blob_clients == ["blob-a", "blob-b", "blob-a", "blob-b"]


def test_close_closes_owned_blob_clients() -> None:
    client = FastmailJmapClient(token="secret", blob_clients=2)
    owned_clients = list(client._owned_http_clients)

    client.close()

    assert len(owned_clients) == 3
    assert all(http_client.is_closed for http_client in owned_clients)


def test_client_records_http2_setting() -> None:
    client = FastmailJmapClient(token="secret", http2=False)

    try:
        assert client.http2 is False
    finally:
        client.close()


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
