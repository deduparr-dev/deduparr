"""An npm package runs no code of its own while it is installed"""

from pathlib import Path

import pytest

REPOSITORY = Path(__file__).parents[2]


@pytest.mark.parametrize("folder", [".", "frontend"])
def test_npm_is_told_not_to_run_install_scripts(folder: str) -> None:
    npmrc = (REPOSITORY / folder / ".npmrc").read_text()

    assert "ignore-scripts=true" in npmrc.splitlines()


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "frontend/Dockerfile.dev"])
def test_an_image_installs_packages_with_that_setting(dockerfile: str) -> None:
    """The file comes with package.json, into the folder that npm runs in"""
    lines = (REPOSITORY / dockerfile).read_text().splitlines()
    copy = next(line for line in lines if line.startswith("COPY ") and ".json" in line)

    assert ".npmrc" in copy
