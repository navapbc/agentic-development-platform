"""Mint an EKS bearer token from the caller's AWS credentials, with the standard library only.

An EKS token is a presigned STS GetCallerIdentity URL that names the cluster in the signed
x-k8s-aws-id header, base64url-encoded without padding behind the k8s-aws-v1. prefix. The API
server calls that URL, and STS answers with the identity the credentials belong to, so the token
asserts nothing the credentials do not already prove. A signing fault yields a token STS refuses.

Run as a kubectl exec credential plugin, it prints an ExecCredential for the cluster.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import sys
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

BEARER_PREFIX = "k8s-aws-v1."
CLUSTER_HEADER = "x-k8s-aws-id"
PRESIGN_SECONDS = 60
# EKS accepts a token for 15 minutes after its signing time, so the client renews a minute early.
TOKEN_LIFETIME = timedelta(minutes=14)
CONTAINER_CREDENTIALS_HOST = "http://169.254.170.2"
CREDENTIALS_TIMEOUT_SECONDS = 5.0
# STS signs a query-authenticated GET over the hash of its empty body and refuses UNSIGNED-PAYLOAD.
_EMPTY_PAYLOAD_SHA256 = hashlib.sha256(b"").hexdigest()


class TokenError(RuntimeError):
    """The credentials the token is signed with could not be read."""


@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str
    session_token: str = ""


def _container_credentials(environ: Mapping[str, str]) -> Credentials | None:
    relative = environ.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "")
    full = environ.get("AWS_CONTAINER_CREDENTIALS_FULL_URI", "")
    if not relative and not full:
        return None
    url = urllib.parse.urlsplit(f"{CONTAINER_CREDENTIALS_HOST}{relative}" if relative else full)
    if url.scheme != "http" or not url.hostname:
        raise TokenError(f"the container credentials endpoint {url.geturl()} is not an http URL")
    token_file = environ.get("AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE", "")
    authorization = (
        Path(token_file).read_text(encoding="utf-8").strip()
        if token_file
        else environ.get("AWS_CONTAINER_AUTHORIZATION_TOKEN", "")
    )
    headers = {"Authorization": authorization} if authorization else {}
    path = url.path + (f"?{url.query}" if url.query else "")
    connection = http.client.HTTPConnection(
        url.hostname, url.port or 80, timeout=CREDENTIALS_TIMEOUT_SECONDS
    )
    try:
        connection.request("GET", path or "/", headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise TokenError(f"the container credentials endpoint answered {response.status}")
        body = json.loads(response.read())
    except (OSError, ValueError) as exc:
        raise TokenError(f"the container credentials endpoint did not answer: {exc}") from exc
    finally:
        connection.close()
    return Credentials(body["AccessKeyId"], body["SecretAccessKey"], body.get("Token", ""))


def credentials(environ: Mapping[str, str] = os.environ) -> Credentials:
    """Return the environment's static keys, or the ECS or Pod Identity container credentials."""
    if environ.get("AWS_ACCESS_KEY_ID") and environ.get("AWS_SECRET_ACCESS_KEY"):
        return Credentials(
            environ["AWS_ACCESS_KEY_ID"],
            environ["AWS_SECRET_ACCESS_KEY"],
            environ.get("AWS_SESSION_TOKEN", ""),
        )
    found = _container_credentials(environ)
    if found is None:
        raise TokenError(
            "no AWS credentials: set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, or run where "
            "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI or AWS_CONTAINER_CREDENTIALS_FULL_URI is set"
        )
    return found


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def presigned_url(cluster: str, region: str, creds: Credentials, now: datetime) -> str:
    """Return the SigV4 query-signed STS GetCallerIdentity URL that names the cluster."""
    host = f"sts.{region}.amazonaws.com"
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    scope = f"{day}/{region}/sts/aws4_request"
    query = {
        "Action": "GetCallerIdentity",
        "Version": "2011-06-15",
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{creds.access_key}/{scope}",
        "X-Amz-Date": stamp,
        "X-Amz-Expires": str(PRESIGN_SECONDS),
        "X-Amz-SignedHeaders": f"host;{CLUSTER_HEADER}",
    }
    if creds.session_token:
        query["X-Amz-Security-Token"] = creds.session_token
    canonical_query = "&".join(
        f"{urllib.parse.quote(key, safe='-_.~')}={urllib.parse.quote(value, safe='-_.~')}"
        for key, value in sorted(query.items())
    )
    canonical_request = "\n".join(
        [
            "GET",
            "/",
            canonical_query,
            f"host:{host}\n{CLUSTER_HEADER}:{cluster}\n",
            f"host;{CLUSTER_HEADER}",
            _EMPTY_PAYLOAD_SHA256,
        ]
    )
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            stamp,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    key = _hmac(f"AWS4{creds.secret_key}".encode(), day)
    for part in (region, "sts", "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"https://{host}/?{canonical_query}&X-Amz-Signature={signature}"


def token(cluster: str, region: str, creds: Credentials, now: datetime) -> str:
    url = presigned_url(cluster, region, creds, now)
    return BEARER_PREFIX + base64.urlsafe_b64encode(url.encode("utf-8")).decode().rstrip("=")


def exec_credential(cluster: str, region: str, creds: Credentials, now: datetime) -> dict:
    """Return the client.authentication.k8s.io/v1beta1 ExecCredential kubectl reads."""
    expires = (now + TOKEN_LIFETIME).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "kind": "ExecCredential",
        "apiVersion": "client.authentication.k8s.io/v1beta1",
        "spec": {},
        "status": {
            "expirationTimestamp": expires,
            "token": token(cluster, region, creds, now),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--cluster", required=True, help="The EKS cluster name.")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", ""))
    args = parser.parse_args(argv)
    if not args.region:
        parser.error("name the cluster's --region, or set AWS_REGION")
    try:
        creds = credentials()
    except TokenError as exc:
        print(f"[eks-token] {exc}", file=sys.stderr)
        return 1
    credential = exec_credential(args.cluster, args.region, creds, datetime.now(UTC))
    print(json.dumps(credential))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
