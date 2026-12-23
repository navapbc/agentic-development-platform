"""Fixtures shared by the unit tests."""

from __future__ import annotations

import pytest


@pytest.fixture
def allow_any_image(monkeypatch):
    """Admit every image a pull pod names, for tests of what the pod does after admission."""
    from services.integration.image_policy import ImagePolicy
    from services.orchestration.gates import image_admission

    async def admit_images(images):
        return image_admission.Admission(images=(), policy=ImagePolicy(), tenant="")

    monkeypatch.setattr(image_admission, "admit_images", admit_images)
    monkeypatch.setattr(image_admission, "pod_service_account", lambda: "")


@pytest.fixture(autouse=True)
def _state_outside_home(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture(autouse=True)
def _no_local_service_trust(monkeypatch):
    """Keep the local CA settings inv exports for host commands out of the settings under test."""
    from scripts.local_tls import HOST_SETTINGS

    for name in HOST_SETTINGS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _sandbox_ca_outside_process_trust(monkeypatch):
    """Keep each test's sandbox CA out of the test process's SSL_CERT_FILE and the next test."""
    from openhands.runtime import sandbox_tls

    monkeypatch.setattr(sandbox_tls, "_trust", lambda ca_pem: None)
    monkeypatch.setattr(sandbox_tls, "_authorities", {})
