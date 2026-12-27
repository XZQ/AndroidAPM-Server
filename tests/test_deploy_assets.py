from __future__ import annotations

import base64
from pathlib import Path

import pytest
import yaml

from androidapm_server import main
from androidapm_server.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def test_compose_contains_separate_durable_runtime_components() -> None:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert {"postgres", "migrate", "gateway", "worker", "symbolizer", "alerts"} <= services.keys()
    assert services["gateway"]["read_only"] is True
    assert services["worker"]["read_only"] is True
    assert services["alerts"]["read_only"] is True
    assert services["worker"]["healthcheck"]["test"][-1].find("9101/metrics") != -1
    assert services["symbolizer"]["healthcheck"]["test"][-1].find("9102/metrics") != -1
    assert services["alerts"]["healthcheck"] == {"disable": True}
    assert services["migrate"]["healthcheck"] == {"disable": True}
    assert services["gateway"]["depends_on"]["migrate"]["condition"] == (
        "service_completed_successfully"
    )
    assert services["worker"]["command"] == ["androidapm-worker"]
    assert services["symbolizer"]["command"] == ["androidapm-symbolizer"]
    assert services["symbolizer"]["read_only"] is True
    assert "artifact-data:/var/lib/androidapm/artifacts" in services["gateway"]["volumes"]
    assert "artifact-data:/var/lib/androidapm/artifacts" in services["symbolizer"]["volumes"]


def test_compose_and_env_example_cover_every_tunable_setting() -> None:
    """Every Settings knob must be discoverable in .env.example and reachable in compose.

    Regression: APM_ALERT_HISTORY_RETENTION_DAYS existed in Settings and docs but
    was absent from the compose environment anchor, so operators could not tune
    alert retention in a Docker deployment without editing compose itself. The
    same gap later hid the OTLP timeout and worker/symbolizer retry bounds.
    """
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    environment = compose["services"]["gateway"]["environment"]
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in Settings.model_fields:
        variable = f"APM_{name.upper()}"
        assert variable in environment, f"{variable} is not forwarded to containers"
        assert f"{variable}=" in example, f"{variable} is missing from .env.example"


def test_signing_private_key_reaches_only_the_signing_service() -> None:
    """Least privilege: workers/symbolizer/alerts/migrate must never receive the Ed25519 key."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    signing = "APM_REMOTE_CONFIG_SIGNING_PRIVATE_KEY_B64"
    assert signing in services["gateway"]["environment"]
    for name in ("worker", "symbolizer", "alerts", "migrate", "postgres"):
        assert signing not in services[name].get("environment", {}), name
    # uvicorn must be told which peers may supply X-Forwarded-*; the default stays loopback.
    assert "FORWARDED_ALLOW_IPS" in services["gateway"]["environment"]


def test_container_drops_root_and_signoz_versions_are_pinned() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    versions = (ROOT / "deploy" / "signoz" / "VERSIONS.env").read_text(encoding="utf-8")
    assert "USER 10001:10001" in dockerfile
    assert "chown 10001:10001 /var/lib/androidapm/artifacts" in dockerfile
    assert "SIGNOZ_VERSION=v0.133.0" in versions
    assert "SIGNOZ_FOUNDRY_VERSION=v0.2.13" in versions


def test_web_assets_are_built_once_and_production_tls_proxy_is_explicit() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    web_index = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    favicon = (ROOT / "web" / "public" / "favicon.svg").read_text(encoding="utf-8")
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    production = yaml.safe_load((ROOT / "compose.production.yaml").read_text(encoding="utf-8"))
    caddyfile = (ROOT / "deploy" / "caddy" / "Caddyfile").read_text(encoding="utf-8")

    assert "AS web-builder" in dockerfile
    assert "pnpm install --frozen-lockfile" in dockerfile
    assert "COPY --from=web-builder /web/dist ./web/dist" in dockerfile
    assert "COPY web/public ./public" in dockerfile
    assert 'href="/favicon.svg"' in web_index
    assert favicon.startswith("<svg ")
    assert compose["services"]["gateway"]["ports"] == ["${APM_GATEWAY_BIND:-127.0.0.1}:8080:8080"]
    assert (
        production["services"]["gateway"]["environment"]["APM_WEB_SESSION_COOKIE_SECURE"] == "true"
    )
    assert production["services"]["caddy"]["ports"] == ["80:80", "443:443", "443:443/udp"]
    assert "reverse_proxy gateway:8080" in caddyfile
    assert "Strict-Transport-Security" in caddyfile


def test_public_proxy_hardens_all_responses_and_hides_upstream_server_header() -> None:
    caddyfile = (ROOT / "deploy" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    main = (ROOT / "src" / "androidapm_server" / "main.py").read_text(encoding="utf-8")

    # API and health responses must also receive baseline security headers.
    assert 'X-Content-Type-Options "nosniff"' in caddyfile
    assert 'X-Frame-Options "DENY"' in caddyfile
    assert 'Referrer-Policy "no-referrer"' in caddyfile
    assert "respond @private_paths 404" in caddyfile
    assert "/openapi.json" in caddyfile
    assert "health_uri /health/live" in caddyfile
    assert "health_fails 3" in caddyfile

    # The upstream must stop emitting its own Server header; both container and proxy
    # checks stay on process liveness, while readiness is verified at deploy time.
    assert "--no-server-header" in dockerfile
    assert "server_header=False" in main
    assert "health/live" in dockerfile


def test_github_workflows_pin_actions_to_commit_shas() -> None:
    import re

    workflows = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    assert workflows
    uses_pattern = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)")
    sha_pattern = re.compile(r"^[^@]+@[0-9a-f]{40}$")
    found = 0
    for workflow in workflows:
        for line in workflow.read_text(encoding="utf-8").splitlines():
            match = uses_pattern.match(line)
            if not match:
                continue
            found += 1
            ref = match.group(1)
            assert sha_pattern.match(ref), f"{workflow.name} has unpinned action: {ref}"
    assert found >= 4


@pytest.mark.parametrize("label", ["production", "staging", "Staging"])
def test_external_environments_hide_the_interactive_schema(monkeypatch, label) -> None:
    """Every externally reachable label keeps /docs and /openapi.json off the app itself."""
    key = base64.b64encode(b"x" * 32).decode()
    settings = Settings(
        _env_file=None,
        environment=label,
        web_session_cookie_secure=True,
        web_session_hmac_key_b64=key,
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    app = main.create_app()
    assert app.docs_url is None and app.openapi_url is None


def test_local_environment_keeps_the_interactive_schema(monkeypatch) -> None:
    monkeypatch.setattr(main, "get_settings", lambda: Settings(_env_file=None, environment="local"))
    app = main.create_app()
    assert app.docs_url == "/docs" and app.openapi_url == "/openapi.json"
