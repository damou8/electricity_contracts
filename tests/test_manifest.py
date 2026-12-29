"""Tests of the manifest."""

import json
from pathlib import Path

ROOT = Path(__file__).parent.parent
MANIFEST = ROOT / "custom_components" / "electricity_contracts" / "manifest.json"


def test_requirements_are_the_ones_dependabot_reads() -> None:
    lines = (ROOT / "requirements.txt").read_text().splitlines()
    assert [line for line in lines if not line.startswith("#")] == json.loads(
        MANIFEST.read_text()
    )["requirements"]
