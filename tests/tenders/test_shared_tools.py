import os
import subprocess
import sys
from importlib import import_module

import pytest

TOOLS = (
    "form_pagination",
    "form_reconcile",
    "image_quality",
    "material_binding",
    "scoring_source",
    "word_materials",
)


def test_standard_services_without_cablepkg():
    script = """
import sys
from importlib import import_module

sys.modules["api.services.cablepkg"] = None
sys.modules["apps.api.services.cablepkg"] = None
for name in sys.argv[1:]:
    import_module("api.services.tender_shared." + name)
for name in ("bid_table_import", "tender_comparison", "tenders.generate", "tenders.records"):
    import_module("api.services." + name)
"""
    subprocess.run(
        [sys.executable, "-B", "-c", script, *TOOLS],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        check=True,
    )


@pytest.mark.parametrize("name", TOOLS)
def test_legacy_import_shares_module(name):
    old = import_module("api.services.cablepkg." + name)
    assert old is import_module("api.services.tender_shared." + name)


def test_scoring_source_preserves_original_text_and_location():
    from api.services.tender_shared.scoring_source import source_units

    units = source_units("  技术方案得分 15 分\n")
    assert len(units) == 1
    assert units[0].offset == 2
    assert units[0].text == "技术方案得分 15 分"
    assert units[0].candidate
