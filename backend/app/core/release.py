import os
import re

_SAFE_RELEASE = re.compile(r"^[0-9A-Za-z._-]{1,64}$")


def current_release_id(environ: dict[str, str] | None = None) -> str:
    """Identify the deployed build without any secret or private content.

    RELEASE_SHA wins when an operator sets it; otherwise the platform commit
    variable (Render sets RENDER_GIT_COMMIT) is used. Anything that is not a
    short, plain token is reported as "unknown" so the header can never carry
    arbitrary text.
    """
    env = os.environ if environ is None else environ
    for name in ("RELEASE_SHA", "RENDER_GIT_COMMIT"):
        value = (env.get(name) or "").strip()
        if value and _SAFE_RELEASE.match(value):
            return value
    return "unknown"
