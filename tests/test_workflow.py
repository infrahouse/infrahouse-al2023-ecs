"""
Tests for .github/workflows/packer.yml: nothing it does puts an AWS identifier in the public job log.

They read the file as text: the log shows a step's commands as they are written here, and its environment.
"""

import os
import re
from typing import List

WORKFLOW = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".github", "workflows", "packer.yml"
)
COMMANDS = ["retention", "detect", "build", "gate", "publish", "cleanup"]


def _workflow() -> str:
    """The workflow without its comments, and with each command on one line."""
    with open(WORKFLOW, encoding="utf-8") as source:
        lines = [line for line in source.read().splitlines() if not line.lstrip().startswith("#")]
    return re.sub(r"\\\n\s*", "", "\n".join(lines))


def _pipeline_commands() -> List[str]:
    return [line.strip() for line in _workflow().splitlines() if "packer-build.py" in line]


def test_every_command_goes_through_the_filter() -> None:
    """Every call of packer-build.py, with its stderr, and there is one for each of its commands."""
    commands = _pipeline_commands()
    assert [re.search(r"packer-build\.py (\w+)", command).group(1) for command in commands] == COMMANDS
    for command in commands:
        assert command.endswith(" 2>&1 | python -m al2023_ecs.redact"), command


def test_steps_fail_with_the_command_before_the_filter() -> None:
    """`shell: bash` makes GitHub run the steps with pipefail; its default shell doesn't have it."""
    assert re.search(r"^    defaults:\n      run:\n        shell: bash$", _workflow(), re.MULTILINE)
    assert _workflow().count("shell:") == 1


def test_image_id_is_in_no_environment_and_no_command() -> None:
    """The log shows a step's environment and its expanded commands: of an image's ID, only whether there is one."""
    assert re.findall(r"\$\{\{[^}]*image_id[^}]*\}\}", _workflow()) == ["${{ inputs.image_id != '' }}"]
