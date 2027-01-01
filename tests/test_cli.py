"""
Tests for packer-build.py: which network `build` gives the build, from its options or from the SSM parameter.

The script's name isn't a module name, so it's loaded from its path, as `python packer-build.py` would.
"""

import importlib.util
import json
import os
from types import ModuleType
from typing import Any, Dict, List, NoReturn, Optional

import pytest
from click.testing import CliRunner

SUBNET = "subnet-0a0a0a0a0a0a0a0a0"
PROFILE = "infrahouse-al2023-ecs-build"
IMAGE_ID = "ami-0123456789abcdef0"
ARGS = {
    "subnet_id": "subnet-0b0b0b0b0b0b0b0b0",
    "security_group_id": "sg-0123456789abcdef0",
    "ssh_keypair_name": "infrahouse-al2023-ecs-key",
    "ssh_private_key": "not-a-real-key",
    "iam_instance_profile": "profile-from-args",
}


class FakeSSM:  # pylint: disable=too-few-public-methods
    """SSM client that holds the build's arguments."""

    def get_parameter(  # pylint: disable=invalid-name
        self, Name: str, WithDecryption: bool = False
    ) -> Dict[str, Dict[str, str]]:
        """Return the arguments, which are a SecureString."""
        assert WithDecryption
        return {"Parameter": {"Name": Name, "Value": json.dumps(ARGS)}}


class FakeBuild:  # pylint: disable=too-few-public-methods
    """Stands in for ImageBuild: records the Packer variables of the network it was given."""

    variables: List[Dict[str, str]] = []

    def __init__(self, **options: Any) -> None:
        self._network = options["network"]

    def run(self) -> str:
        """Record the network; an image comes out."""
        with self._network.packer_variables() as variables:
            self.variables.append(variables)
        return IMAGE_ID


@pytest.fixture(name="script")
def fixture_script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """packer-build.py, with no way to AWS: its clients are fakes, and so is the build."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packer-build.py")
    spec = importlib.util.spec_from_file_location("packer_build", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    FakeBuild.variables = []
    monkeypatch.setattr(script, "ImageBuild", FakeBuild)

    def client(service: str, region_name: str) -> Optional[FakeSSM]:  # pylint: disable=unused-argument
        return FakeSSM() if service == "ssm" else None

    monkeypatch.setattr(script.boto3, "client", client)
    return script


def test_build_takes_the_profile_from_the_parameter(script: ModuleType) -> None:
    """The workflow's build: everything, the instance profile too, comes from args."""
    result = CliRunner().invoke(script.cli, ["build"])
    assert result.exit_code == 0, result.output
    (variables,) = FakeBuild.variables
    assert variables["subnet_id"] == ARGS["subnet_id"]
    assert variables["iam_instance_profile"] == "profile-from-args"


def test_build_by_hand_takes_the_profile_as_an_option(script: ModuleType) -> None:
    """A build in a subnet of one's own: its profile is the option's, and Packer makes the key pair and the group."""
    result = CliRunner().invoke(script.cli, ["build", "--subnet-id", SUBNET, "--iam-instance-profile", PROFILE])
    assert result.exit_code == 0, result.output
    assert FakeBuild.variables == [
        {
            "subnet_id": SUBNET,
            "security_group_id": "",
            "ssh_keypair_name": "",
            "ssh_private_key_file": "",
            "iam_instance_profile": PROFILE,
        }
    ]


@pytest.mark.parametrize(
    "options, missing",
    [
        (["--subnet-id", SUBNET], "--iam-instance-profile"),
        (["--iam-instance-profile", PROFILE], "--subnet-id"),
    ],
)
def test_build_by_hand_needs_both_options_and_says_so_at_once(
    script: ModuleType, monkeypatch: pytest.MonkeyPatch, options: List[str], missing: str
) -> None:
    """One option without the other is refused before any call to AWS, and the message names the missing one."""

    def no_aws(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise AssertionError("called AWS before checking the options")

    monkeypatch.setattr(script.boto3, "client", no_aws)
    result = CliRunner().invoke(script.cli, ["build", *options])
    assert result.exit_code == 2
    assert f"needs {missing}" in result.output
    assert not FakeBuild.variables
