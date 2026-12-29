"""A tenant process exports its spans only to the collector, with its telemetry token."""

from __future__ import annotations

import datetime
import threading
from collections.abc import Iterator
from concurrent import futures
from pathlib import Path
from typing import cast

import grpc
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from observability import (
    configure_tracing,
    force_flush,
    get_tracer,
    record_generation,
    reset_for_testing,
    stage_span,
    telemetry,
)
from opentelemetry.exporter.otlp.proto.http import trace_exporter as http_trace_exporter
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2, trace_service_pb2_grpc
from opentelemetry.sdk.trace.export import SpanExportResult


def _localhost_certificate(directory: Path) -> tuple[Path, bytes, bytes]:
    key = ec.generate_private_key(ec.SECP384R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = certificate.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = directory / "collector-ca.pem"
    path.write_bytes(pem)
    return path, pem, key_pem


class _Collector(trace_service_pb2_grpc.TraceServiceServicer):
    def __init__(self) -> None:
        self.received: list[tuple[str, list[str]]] = []
        self._lock = threading.Lock()

    def Export(self, request, context):  # noqa: N802 - the generated servicer's method name
        metadata = dict(context.invocation_metadata())
        names = [
            span.name
            for resource in request.resource_spans
            for scope in resource.scope_spans
            for span in scope.spans
        ]
        with self._lock:
            self.received.append((metadata.get("authorization", ""), names))
        return trace_service_pb2.ExportTraceServiceResponse()


@pytest.fixture()
def collector(tmp_path: Path) -> Iterator[tuple[_Collector, str, Path]]:
    ca, certificate, key = _localhost_certificate(tmp_path)
    servicer = _Collector()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    trace_service_pb2_grpc.add_TraceServiceServicer_to_server(servicer, server)
    port = server.add_secure_port("localhost:0", grpc.ssl_server_credentials([(key, certificate)]))
    server.start()
    yield servicer, f"https://localhost:{port}", ca
    server.stop(None)


class _RecordingHttpExporter:
    constructed = 0

    def __init__(self, *args: object, **kwargs: object) -> None:
        type(self).constructed += 1

    def export(self, spans: object) -> SpanExportResult:
        return SpanExportResult.SUCCESS

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True

    def shutdown(self) -> None:
        return None


@pytest.fixture()
def tenant_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, collector: tuple[_Collector, str, Path]
) -> Iterator[tuple[_Collector, Path]]:
    servicer, endpoint, ca = collector
    token = tmp_path / "telemetry-token"
    token.write_text("token-1\n")
    environment = {
        "TENANT": "beta",
        "LANGFUSE_HOST": "http://langfuse-web:3000",
        "LANGFUSE_PUBLIC_KEY": "pk-lf-platform",
        "LANGFUSE_SECRET_KEY": "sk-lf-platform",
        "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint,
        "OTEL_EXPORTER_OTLP_CERTIFICATE": str(ca),
        "TELEMETRY_TOKEN_FILE": str(token),
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("OTEL_TRACES_EXPORTER", raising=False)
    _RecordingHttpExporter.constructed = 0
    monkeypatch.setattr(http_trace_exporter, "OTLPSpanExporter", _RecordingHttpExporter)
    reset_for_testing()
    assert configure_tracing("activity-worker") is True
    yield servicer, token
    assert telemetry._provider is not None
    telemetry._provider.shutdown()
    reset_for_testing()


def _generation(name: str) -> None:
    with stage_span(name, stage="implementation") as span:
        record_generation(span, request_model="claude", input_tokens=1, output_tokens=1)
    force_flush()


def test_a_tenant_process_exports_spans_only_to_the_collector_with_its_token(
    tenant_process: tuple[_Collector, Path],
) -> None:
    servicer, _ = tenant_process

    _generation("implement")

    assert servicer.received == [("Bearer token-1", ["implement"])]
    assert _RecordingHttpExporter.constructed == 0


def test_each_export_presents_the_token_the_kubelet_last_wrote(
    tenant_process: tuple[_Collector, Path],
) -> None:
    servicer, token = tenant_process

    _generation("first")
    token.write_text("token-2\n")
    with get_tracer().start_as_current_span("second"):
        pass
    force_flush()

    assert [authorization for authorization, _ in servicer.received] == [
        "Bearer token-1",
        "Bearer token-2",
    ]


class _Sts:
    def __init__(self) -> None:
        self.requests: list[dict[str, object]] = []

    def get_web_identity_token(self, **request: object) -> dict[str, str]:
        self.requests.append(request)
        return {"WebIdentityToken": f"web-{len(self.requests)}"}


@pytest.fixture()
def ecs_process(
    monkeypatch: pytest.MonkeyPatch, collector: tuple[_Collector, str, Path]
) -> Iterator[tuple[_Collector, _Sts]]:
    import boto3
    from services import temporal_client

    servicer, endpoint, ca = collector
    sts = _Sts()
    monkeypatch.setattr(boto3, "client", lambda service, **_: sts if service == "sts" else None)
    # A lifetime of zero replaces the token at every export, as each one would be past expiry.
    monkeypatch.setattr(temporal_client, "WEB_IDENTITY_LIFETIME_SECONDS", 0)
    for name in ("TENANT", "TELEMETRY_TOKEN_FILE", "LANGFUSE_HOST", "OTEL_TRACES_EXPORTER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", str(ca))
    monkeypatch.setenv("TELEMETRY_WEB_IDENTITY_AUDIENCE", "telemetry")
    reset_for_testing()
    assert configure_tracing("workflow-worker") is True
    yield servicer, sts
    assert telemetry._provider is not None
    telemetry._provider.shutdown()
    reset_for_testing()


def test_an_ecs_task_presents_a_web_identity_token_for_the_telemetry_audience(
    ecs_process: tuple[_Collector, _Sts],
) -> None:
    servicer, sts = ecs_process

    _generation("first")
    _generation("second")

    assert [authorization for authorization, _ in servicer.received] == [
        "Bearer web-1",
        "Bearer web-2",
    ]
    assert {tuple(cast(list[str], request["Audience"])) for request in sts.requests} == {
        ("telemetry",)
    }
