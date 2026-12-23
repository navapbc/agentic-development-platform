"""Write a platform directory's settings files from the composition root's eks output and the
tenant registry.

`inv tenant-config-validate` and `inv tenant-config-publish` with --platform-dir validate a bundle
under that directory's platform.env and tenants/<tenant>.env. This writes both from the settings
the deployment gives its workers, the platform environment with the image settings from the eks
output and each tenant's settings from its record in the tenant registry the eks output names, so
validation on a workstation checks the images and the ticket backend the deployment runs rather
than the workstation's own. The output holds no secret, since a tenant setting may not name one.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scripts.tenant_registry import TenantRecord

LOG = "[tenant-config-env]"
PLATFORM_ENV_NAME = "platform.env"
HEADER = "# Written by inv tenant-config-env from the composition root's eks output."


class OutputUnavailableError(RuntimeError):
    """The composition root has no eks output to read the settings from."""


def env_line(name: str, value: str) -> str:
    """One dotenv line, single-quoted so a JSON value keeps its double quotes."""
    if "'" not in value and "\n" not in value:
        return f"{name}='{value}'"
    return f"{name}={json.dumps(value)}"


def settings_files(
    eks: Mapping[str, Any], records: Iterable[TenantRecord] = ()
) -> dict[str, dict[str, str]]:
    """Return each settings file's values, by its path under the platform directory."""
    platform = {
        **(eks.get("platform_environment") or {}),
        **{name: value for name, value in (eks.get("image_settings") or {}).items() if value},
    }
    files = {PLATFORM_ENV_NAME: {name: str(value) for name, value in platform.items()}}
    for record in records:
        files[f"tenants/{record.name}.env"] = {
            name: str(value) for name, value in record.settings.items()
        }
    return files


def write(platform_dir: Path, files: Mapping[str, Mapping[str, str]]) -> list[Path]:
    written = []
    for relative, values in files.items():
        path = platform_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [HEADER, *(env_line(name, values[name]) for name in sorted(values))]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    import os

    from scripts.temporal_certs import terraform_output

    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("--platform-dir", required=True, help="Platform config directory.")
    args = parser.parse_args(argv)
    eks = json.loads(terraform_output("eks", dict(os.environ), OutputUnavailableError) or "null")
    if not eks:
        print(f"{LOG} the composition root has no eks output, so there are no settings to write")
        return 1
    records = []
    if bucket := eks.get("tenant_config_bucket") or "":
        from scripts.tenant_registry import RegistryStore

        records = RegistryStore.connect(bucket, eks["region"]).live_records()
    for path in write(Path(args.platform_dir), settings_files(eks, records)):
        print(f"{LOG} wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
