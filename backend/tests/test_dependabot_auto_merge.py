"""The Dependabot auto-merge, whose App merges into develop without a review"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parents[2] / ".github/workflows/dependabot-auto-merge.yml"


@pytest.mark.parametrize(
    "author, merged", [("app/dependabot", True), ("somebody", False)]
)
def test_only_a_pull_request_of_dependabot_is_merged(tmp_path, author, merged):
    """The commands the job runs, with a gh that knows who opened the pull request"""
    gh = tmp_path / "gh"
    gh.write_text(f"""#!/bin/sh
echo "$*" >> "{tmp_path}/calls"
case "$*" in "pr view 7 --repo owner/name "*) echo {author} ;; esac
""")
    gh.chmod(0o755)
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["merge"]["steps"]
    commands = "\n".join(step["run"] for step in steps if "run" in step)

    subprocess.run(
        ["bash", "-e", "-c", commands],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PR": "7",
            "REPO": "owner/name",
            "HEAD_SHA": "abc",
        },
    )

    merge = "pr merge 7 --repo owner/name --squash --admin --match-head-commit abc"
    assert (merge in (tmp_path / "calls").read_text().splitlines()) is merged
