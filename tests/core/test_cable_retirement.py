import os
import subprocess
import sys


def test_app_starts_without_cable_services_and_keeps_standard_routes():
    script = """
import sys
from starlette.routing import Match

sys.modules["api.services.cablepkg"] = None
sys.modules["apps.api.services.cablepkg"] = None
from api.app import app, get_settings

prefix = get_settings().api_prefix
paths = app.openapi()["paths"]
assert not any("/cablepkg/" in path for path in paths)

def matches(method, path):
    scope = {"type": "http", "method": method, "path": prefix + path}
    return any(route.matches(scope)[0] == Match.FULL for route in app.routes)

for suffix in ("structured/dry-run", "structured/apply", "score-check"):
    assert not matches("POST", "/cablepkg/" + suffix), suffix

for action in ("preflight", "drafts", "generate"):
    base = "/bid-gen/tasks/{task_id}/fusion/" + action
    assert "post" in paths[prefix + base]
    assert matches("POST", base.format(task_id="123"))
assert "get" in paths[prefix + "/tender-package/{key}/wizard"]
assert matches("GET", "/tender-package/123/wizard")
"""
    subprocess.run(
        [sys.executable, "-B", "-c", script],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        check=True,
    )
