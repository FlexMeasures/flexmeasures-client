"""The adapters and their test harness need no optional dependency, as the harness is loaded as a pytest plugin wherever the client is installed."""

import subprocess
import sys


def test_the_adapters_and_their_harness_import_without_the_s2_extra():
    """Without the s2 extra, importing the adapters and the harness works, so pytest starts in a project that has the client but not the extra."""
    # A None entry in sys.modules makes importing that module fail, as if it were not installed.
    code = (
        "import sys\n"
        "for name in ('pydantic', 's2python'):\n"
        "    sys.modules[name] = None\n"
        "import flexmeasures_client.adapters\n"
        "import flexmeasures_client.testing\n"
        "import flexmeasures_client.testing.plugin\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
