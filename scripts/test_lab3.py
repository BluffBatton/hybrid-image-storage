"""Run the complete Lab 3 regression against the dedicated Compose test services."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from backend.db import assert_test_database_url
from scripts.lab3_artifacts import verify_files
from ml.config import DEFAULT_ARTIFACTS_DIR, REPO_ROOT


def main() -> int:
    import os
    assert_test_database_url(os.environ.get("TEST_DATABASE_URL", ""))
    verify_files(DEFAULT_ARTIFACTS_DIR)
    for args in (["-B", "generate_data.py", "--check"], ["-m", "pip", "check"]):
        result = subprocess.run([sys.executable, *args], cwd=REPO_ROOT, check=False)
        if result.returncode:
            return result.returncode

    with TemporaryDirectory() as temp:
        report = Path(temp) / "pytest.xml"
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-ra", "--tb=short", f"--junitxml={report}"],
            cwd=REPO_ROOT, check=False,
        )
        if result.returncode:
            return result.returncode
        suites = ElementTree.parse(report).findall("testsuite")
        if not suites or sum(int(suite.attrib["tests"]) for suite in suites) == 0:
            print("No Python tests ran.", file=sys.stderr)
            return 1
        if any(int(suite.attrib["skipped"]) for suite in suites):
            print("The full regression requires zero skipped tests.", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
