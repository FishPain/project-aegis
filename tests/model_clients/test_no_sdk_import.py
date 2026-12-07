"""The base import must pull in no optional provider SDK.

Choosing the SAP client should be what pulls gen_ai_hub, so a plain install that never
touches it stays free of the dependency. This asserts the packaging guarantee holds.
"""

from __future__ import annotations

import subprocess
import sys


def test_importing_model_clients_does_not_import_gen_ai_hub():
    # Run in a fresh interpreter so the assertion reflects a clean import, not whatever
    # the current test session happened to import earlier.
    code = "import aegis.model_clients, sys; assert 'gen_ai_hub' not in sys.modules"
    completed = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
