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
