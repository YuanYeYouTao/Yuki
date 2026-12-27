"""Exercise the tag workflow's bundle command without publishing anything.

Failure cases before implementation:
* A supplied revision different from the checkout labels unrelated release bytes.
* Metadata drifts from the single Alembic head, Client/Plugin API, Bot protocol
  bounds or separately shipped Connector version and protocol.
* Installers and archives differ from the manifest, or SHA256SUMS omits the manifest.
* A packaging tool reads the operator's live settings or needs a running Bot.

Reproduce with pytest tests/integration/test_release_manifest_e2e.py. The JSON
under test-results/release-manifest/ can also be used by a Desktop client.
"""

import hashlib
import json
import runpy
import subprocess
import sys
from pathlib import Path

from yuki import __version__
from yuki.client_api.version import CLIENT_API_REVISION
from yuki.external_agents.service import CONNECTOR_PROTOCOL, MIN_CONNECTOR_PROTOCOL
from yuki.persistence.schema_guard import canonical_schema_revision
from yuki_plugin_sdk.api import PLUGIN_API_VERSION


def test_release_manifest_round_trip(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    command = [
        sys.executable,
        "-m",
        "scripts.build_release_bundle",
        "--version",
        __version__,
        "--output-dir",
        str(tmp_path),
        "--revision",
    ]
    assert subprocess.run([*command, "0" * len(revision)], cwd=root, check=False).returncode
    assert not (tmp_path / "yuki-release.json").exists()
    subprocess.run([*command, revision], cwd=root, check=True)
    metadata = tmp_path / "yuki-release.json"
    info = json.loads(metadata.read_bytes())
    assert info["revision"] == revision
    assert info["version"] == __version__
    assert info["schema"] == canonical_schema_revision(root)
    assert info["apiRevision"] == CLIENT_API_REVISION
    assert info["pluginApi"] == PLUGIN_API_VERSION
    assert info["minConnectorProtocol"] == MIN_CONNECTOR_PROTOCOL
    assert info["connectorProtocol"] == CONNECTOR_PROTOCOL
    connector = runpy.run_path(
        str(root / "packages/yuki-agent-connector/src/yuki_agent_connector/__init__.py")
    )
    assert info["connectorVersion"] == connector["__version__"]
    assert info["packagedConnectorProtocol"] == connector["PROTOCOL_VERSION"]

    assets = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in tmp_path.iterdir()
        if path.name != "SHA256SUMS"
    }
    sums = (tmp_path / "SHA256SUMS").read_text().splitlines()
    assert {f"{digest}  {name}" for name, digest in assets.items()} == set(sums)
    assert {f"yuki-{__version__}-deploy.tar.gz", "install.sh", "install.ps1"} <= assets.keys()
    del assets[metadata.name]
    assert info["sha256"] == assets
    evidence = root / "test-results/release-manifest"
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / metadata.name).write_bytes(metadata.read_bytes())
    (evidence / "SHA256SUMS").write_bytes((tmp_path / "SHA256SUMS").read_bytes())
