"""Run the same lab tests before and after the results() refactoring."""

import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main():
    repo = Path(__file__).resolve().parent
    revisions = (
        ("До рефакторинга", "9a29ca1"),
        ("После рефакторинга", "cac1321"),
    )
    failed = False

    with TemporaryDirectory(prefix="finance-lab-") as directory:
        lab = Path(directory)
        shutil.copyfile(repo / "test_lab_results.py", lab / "test_lab_results.py")

        for label, revision in revisions:
            print(f"\n{label} ({revision})", flush=True)
            source = subprocess.check_output(
                ["git", "show", f"{revision}:investments.py"], cwd=repo,
            )
            (lab / "investments.py").write_bytes(source)
            run = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "-v", "test_lab_results"],
                cwd=lab,
            )
            if run.returncode:
                failed = True

    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
