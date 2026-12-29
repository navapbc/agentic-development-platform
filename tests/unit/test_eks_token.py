"""The EKS token minter: the presigned STS request, the token, and the credential sources."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.parse
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import botocore.auth
import pytest
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials as BotoCredentials
from scripts import eks_token

NOW = datetime(2026, 12, 13, 1, 0, 0, tzinfo=UTC)
CREDS = eks_token.Credentials(
    "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "session-token"
)


class _EmptyBodyQueryAuth(SigV4QueryAuth):
    def payload(self, request):
        return hashlib.sha256(b"").hexdigest()


def _botocore_signature(cluster: str, monkeypatch) -> str:
    monkeypatch.setattr(botocore.auth, "get_current_datetime", lambda: NOW)
    request = AWSRequest(
        method="GET",
        url="https://sts.us-east-1.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15",
        headers={"x-k8s-aws-id": cluster},
    )
    credentials = BotoCredentials(CREDS.access_key, CREDS.secret_key, CREDS.session_token)
    _EmptyBodyQueryAuth(credentials, "sts", "us-east-1", expires=60).add_auth(request)
    url = request.url
    assert isinstance(url, str)
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["X-Amz-Signature"][0]


def test_the_signature_matches_an_independent_sigv4_implementation(monkeypatch) -> None:
    url = eks_token.presigned_url("demo-cluster", "us-east-1", CREDS, NOW)

    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert query["X-Amz-Signature"] == [_botocore_signature("demo-cluster", monkeypatch)]


def test_the_token_carries_the_presigned_url_that_names_the_cluster() -> None:
    token = eks_token.token("demo-cluster", "us-east-1", CREDS, NOW)

    assert token.startswith("k8s-aws-v1.")
    assert "=" not in token
    encoded = token.removeprefix("k8s-aws-v1.")
    url = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parts.query)
    assert parts.netloc == "sts.us-east-1.amazonaws.com"
    assert query["Action"] == ["GetCallerIdentity"]
    assert query["X-Amz-SignedHeaders"] == ["host;x-k8s-aws-id"]
    assert query["X-Amz-Expires"] == ["60"]
    assert query["X-Amz-Security-Token"] == ["session-token"]


def test_the_exec_credential_expires_before_eks_stops_accepting_the_token() -> None:
    credential = eks_token.exec_credential("demo-cluster", "us-east-1", CREDS, NOW)

    assert credential["apiVersion"] == "client.authentication.k8s.io/v1beta1"
    assert credential["status"]["expirationTimestamp"] == "2026-12-13T01:14:00Z"


def test_static_keys_in_the_environment_are_used_first() -> None:
    environ = {
        "AWS_ACCESS_KEY_ID": "AKID",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/unused",
    }

    assert eks_token.credentials(environ) == eks_token.Credentials("AKID", "secret")


def test_container_credentials_are_read_with_the_authorization_token() -> None:
    seen = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen["path"], seen["authorization"] = self.path, self.headers["Authorization"]
            body = {"AccessKeyId": "ASIA", "SecretAccessKey": "s", "Token": "t"}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        environ = {
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": f"http://127.0.0.1:{server.server_port}/creds",
            "AWS_CONTAINER_AUTHORIZATION_TOKEN": "pod-identity-token",
        }
        found = eks_token.credentials(environ)
    finally:
        server.shutdown()
        thread.join(timeout=5)

    assert found == eks_token.Credentials("ASIA", "s", "t")
    assert seen == {"path": "/creds", "authorization": "pod-identity-token"}


@pytest.mark.parametrize(
    "environ",
    [{}, {"AWS_CONTAINER_CREDENTIALS_FULL_URI": "https://creds.example/x"}],
)
def test_missing_or_non_http_credentials_are_refused(environ) -> None:
    with pytest.raises(eks_token.TokenError):
        eks_token.credentials(environ)
