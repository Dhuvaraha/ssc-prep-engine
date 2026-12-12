import os

PLACEHOLDER_JWT_SECRETS = frozenset({
    "",
    "change-me",
    "changeme",
    "change_me",
    "secret",
    "jwt-secret",
    "jwt_secret",
    "dev",
    "development",
    "test",
})
MIN_PRODUCTION_JWT_SECRET_LENGTH = 16


def is_production_runtime(database_url: str, environ: dict[str, str] | None = None) -> bool:
    """Production means a non-SQLite database, or a Render runtime.

    Local development and the test-suite use SQLite and never set RENDER, so
    they are unaffected.
    """
    env = os.environ if environ is None else environ
    if (env.get("RENDER") or "").strip().lower() == "true":
        return True
    return not database_url.strip().lower().startswith("sqlite")


def assert_safe_jwt_secret(
    *,
    jwt_secret: str,
    database_url: str,
    environ: dict[str, str] | None = None,
) -> None:
    """Refuse to start a production runtime that signs tokens with a known secret.

    The secret itself is never included in the error message.
    """
    if not is_production_runtime(database_url, environ):
        return
    secret = (jwt_secret or "").strip()
    if secret.lower() in PLACEHOLDER_JWT_SECRETS or len(secret) < MIN_PRODUCTION_JWT_SECRET_LENGTH:
        raise RuntimeError(
            "JWT_SECRET must be a unique random value of at least "
            f"{MIN_PRODUCTION_JWT_SECRET_LENGTH} characters in production; "
            "refusing to start with a default or placeholder secret."
        )
