"""The intended production configuration must keep registration closed."""
from pathlib import Path

RENDER_YAML = Path(__file__).resolve().parents[2] / "render.yaml"


def _service_blocks():
    text = RENDER_YAML.read_text(encoding="utf-8")
    blocks = {}
    for chunk in text.split("\n  - type:")[1:]:
        name = next(line.split("name:")[1].strip() for line in chunk.splitlines() if "name:" in line)
        blocks[name] = chunk
    return blocks


def _env(block, key):
    lines = block.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == f"- key: {key}":
            fields = []
            for follow in lines[index + 1:]:
                if follow.strip().startswith("- key:"):
                    break
                fields.append(follow.strip())
            return fields
    return None


def test_api_service_keeps_registration_disabled():
    api = _service_blocks()["ssc-prep-engine-api"]
    assert _env(api, "REGISTRATION_ENABLED") == ['value: "false"']


def test_web_service_keeps_registration_ui_disabled():
    web = _service_blocks()["ssc-prep-engine-web"]
    assert _env(web, "VITE_REGISTRATION_ENABLED") == ['value: "false"']


def test_jwt_secret_is_generated_by_the_platform_not_committed():
    api = _service_blocks()["ssc-prep-engine-api"]
    assert _env(api, "JWT_SECRET") == ["generateValue: true"]


def test_startup_content_jobs_stay_disabled_in_production():
    api = _service_blocks()["ssc-prep-engine-api"]
    for key in (
        "CONTENT_AUDIT_ON_STARTUP",
        "APPLY_CONTENT_REPAIR_ON_STARTUP",
        "RUN_LEARNER_CANARY_ON_STARTUP",
        "RUN_LAUNCH_AUDIT_ON_STARTUP",
    ):
        assert _env(api, key) == ['value: "false"'], key


def test_blueprint_does_not_trust_arbitrary_forwarded_headers():
    """Uvicorn would hand the app a client-forged address as the peer if
    forwarded-allow-ips were "*"; the login throttle's IP identity relies on
    that never being configured (see login_throttle.resolve_client_ip)."""
    text = RENDER_YAML.read_text(encoding="utf-8").lower()
    assert "forwarded-allow-ips" not in text
    assert "forwarded_allow_ips" not in text
    assert "trusted_proxy_hops" not in text   # stays at the safe default (0) until verified
