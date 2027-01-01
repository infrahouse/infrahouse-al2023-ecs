"""
Tests for al2023_ecs.build: one Packer build, the tags Packer can't set, and what a build must not leave behind.

The leftover tests matter most. A build that fails halfway must still end with no instance, key pair or
security group of its own, and the cleanup must not touch anything another build or pipeline owns.
"""

import json
import os
import stat
from datetime import datetime, timezone
from typing import Dict, List, Optional

import pytest
from botocore.exceptions import ClientError

from al2023_ecs import build as build_module
from al2023_ecs.build import (
    BuildError,
    BuildFacts,
    BuildLeftovers,
    BuildNetwork,
    ImageBuild,
    Packer,
    PackerManifest,
)

REGION = "us-west-1"
BUILD_ID = "1234567890-1"
BASE_ID = "ami-0b0b0b0b0b0b0b0b0"
BASE_NAME = "al2023-ami-ecs-hvm-2023.0.20261119-kernel-6.1-x86_64"
BUILT_ID = "ami-0123456789abcdef0"
SNAPSHOT_ID = "snap-0123456789abcdef0"
PROFILE = "infrahouse-al2023-ecs-build"
PRIVATE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nnot-a-real-key\n-----END OPENSSH PRIVATE KEY-----\n"

FACTS = {
    "base_release": "2023.12.20261119",
    "al2023_release": "2023.12.20261204",
    "kernel": "6.1.192-240.417.amzn2023.x86_64",
    "excluded_packages": {
        "docker": "0:25.0.18-1.amzn2023.0.4",
        "containerd": "0:2.3.7-1.amzn2023.0.4",
        "runc": "0:1.4.3-1.amzn2023.0.3",
        "ecs-init": "0:1.108.3-1.amzn2023",
    },
    "installed_before": {},
    "changes": [
        {"package": "glibc", "arch": "x86_64", "before": "0:2.34-231.amzn2023.0.5", "after": "0:2.34-231.amzn2023.0.7"},
        {
            "package": "kernel",
            "arch": "x86_64",
            "before": "0:6.1.190-237.442.amzn2023",
            "after": "0:6.1.192-240.417.amzn2023",
        },
    ],
}


class FakeSSM:  # pylint: disable=too-few-public-methods
    """SSM client with the build's own arguments and AWS's public ECS image parameter."""

    def __init__(self, parameters: Dict[str, str]):
        self.parameters = parameters
        self.decrypted: List[str] = []

    def get_parameter(self, Name, WithDecryption=False):  # pylint: disable=invalid-name
        """Return one parameter, as the SSM API shapes it."""
        if WithDecryption:
            self.decrypted.append(Name)
        return {"Parameter": {"Name": Name, "Value": self.parameters[Name]}}


class FakePaginator:  # pylint: disable=too-few-public-methods
    """describe_instances paginator over the fake's instances."""

    def __init__(self, ec2: "FakeEC2"):
        self._ec2 = ec2

    def paginate(self, Filters):  # pylint: disable=invalid-name
        """Apply the tag and state filters the way EC2 does."""
        wanted = {flt["Name"]: flt["Values"] for flt in Filters}
        instances = [
            instance
            for instance in self._ec2.instances
            if instance["State"]["Name"] in wanted["instance-state-name"]
            and self._ec2.tagged(instance, wanted, "tag:build_id")
        ]
        return [{"Reservations": [{"Instances": instances}]}]


class FakeWaiter:  # pylint: disable=too-few-public-methods
    """instance_terminated waiter that records what it waited for."""

    def __init__(self, ec2: "FakeEC2"):
        self._ec2 = ec2

    def wait(self, InstanceIds):  # pylint: disable=invalid-name
        """Mark the instances terminated."""
        self._ec2.waited.extend(InstanceIds)
        for instance in self._ec2.instances:
            if instance["InstanceId"] in InstanceIds:
                instance["State"]["Name"] = "terminated"


class FakeEC2:  # pylint: disable=too-many-instance-attributes
    """EC2 client that records what a build changes."""

    def __init__(self):
        self.instances: List[Dict] = []
        self.security_groups: List[Dict] = []
        self.key_pairs: List[Dict] = []
        self.images = [
            {"ImageId": BASE_ID, "Name": BASE_NAME, "Architecture": "x86_64", "BlockDeviceMappings": []},
            {
                "ImageId": BUILT_ID,
                "Name": "infrahouse-al2023-ecs-x86_64-20261206013005",
                "Architecture": "x86_64",
                "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {"SnapshotId": SNAPSHOT_ID}}],
            },
        ]
        self.terminated: List[str] = []
        self.waited: List[str] = []
        self.deleted_groups: List[str] = []
        self.deleted_keys: List[str] = []
        self.created_tags: List[Dict] = []
        self.calls: List[str] = []
        self.group_busy_attempts = 0

    @staticmethod
    def tagged(resource: Dict, wanted: Dict[str, List[str]], tag_filter: str) -> bool:
        """Whether *resource* carries the tag value a filter asks for."""
        key = tag_filter.split(":", 1)[1]
        tags = {tag["Key"]: tag["Value"] for tag in resource.get("Tags", [])}
        return tags.get(key) in wanted[tag_filter]

    def add_instance(self, instance_id: str, build_id: str = BUILD_ID, state: str = "running") -> None:
        """An instance some build launched."""
        self.instances.append(
            {
                "InstanceId": instance_id,
                "State": {"Name": state},
                "Tags": [
                    {"Key": "build_id", "Value": build_id},
                    {"Key": "created_by", "Value": "infrahouse-al2023-ecs"},
                ],
            }
        )

    def get_paginator(self, name):
        """Only describe_instances is paginated here."""
        assert name == "describe_instances"
        self.calls.append(name)
        return FakePaginator(self)

    def get_waiter(self, name):
        """Only instance_terminated is waited on."""
        assert name == "instance_terminated"
        return FakeWaiter(self)

    def terminate_instances(self, InstanceIds):  # pylint: disable=invalid-name
        """Record a termination."""
        self.terminated.extend(InstanceIds)

    def describe_security_groups(self, Filters):  # pylint: disable=invalid-name
        """Groups tagged with the filter's build_id."""
        self.calls.append("describe_security_groups")
        wanted = {flt["Name"]: flt["Values"] for flt in Filters}
        return {
            "SecurityGroups": [group for group in self.security_groups if self.tagged(group, wanted, "tag:build_id")]
        }

    def delete_security_group(self, GroupId):  # pylint: disable=invalid-name
        """Delete, failing while the terminated instance's network interface is still attached."""
        if self.group_busy_attempts:
            self.group_busy_attempts -= 1
            raise ClientError({"Error": {"Code": "DependencyViolation", "Message": "in use"}}, "DeleteSecurityGroup")
        self.deleted_groups.append(GroupId)

    def describe_key_pairs(self, Filters):  # pylint: disable=invalid-name
        """Key pairs tagged with the filter's build_id."""
        self.calls.append("describe_key_pairs")
        wanted = {flt["Name"]: flt["Values"] for flt in Filters}
        return {"KeyPairs": [key for key in self.key_pairs if self.tagged(key, wanted, "tag:build_id")]}

    def delete_key_pair(self, KeyPairId):  # pylint: disable=invalid-name
        """Record a key pair deletion."""
        self.deleted_keys.append(KeyPairId)

    def describe_images(self, ImageIds):  # pylint: disable=invalid-name
        """The images asked for that exist."""
        return {"Images": [image for image in self.images if image["ImageId"] in ImageIds]}

    def create_tags(self, Resources, Tags):  # pylint: disable=invalid-name
        """Record tags."""
        self.created_tags.append({"Resources": Resources, "Tags": Tags})


@pytest.fixture(name="ec2")
def fixture_ec2() -> FakeEC2:
    """An EC2 client with nothing running."""
    return FakeEC2()


def _tag(key: str, value: str) -> List[Dict[str, str]]:
    return [{"Key": key, "Value": value}]


# --- BuildNetwork ---


def _args_ssm(**overrides) -> FakeSSM:
    args = {
        "region": REGION,
        "subnet_id": "subnet-0a0a0a0a0a0a0a0a0",
        "security_group_id": "sg-0123456789abcdef0",
        "ssh_keypair_name": "infrahouse-al2023-ecs-key",
        "ssh_private_key": PRIVATE_KEY,
        "iam_instance_profile": PROFILE,
    }
    args.update(overrides)
    args = {key: value for key, value in args.items() if value is not None}
    return FakeSSM({"/infrahouse/al2023-ecs/args": json.dumps(args)})


def test_network_from_parameter_hands_packer_the_key_as_a_private_file():
    """The key reaches Packer as a 0600 file that exists only while Packer runs."""
    ssm = _args_ssm()
    network = BuildNetwork.from_parameter(ssm, "/infrahouse/al2023-ecs/args")
    assert ssm.decrypted == ["/infrahouse/al2023-ecs/args"]
    assert not network.is_temporary

    with network.packer_variables() as variables:
        key_file = variables["ssh_private_key_file"]
        assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600
        with open(key_file, encoding="utf-8") as key:
            assert key.read() == PRIVATE_KEY
        assert variables == {
            "subnet_id": "subnet-0a0a0a0a0a0a0a0a0",
            "security_group_id": "sg-0123456789abcdef0",
            "ssh_keypair_name": "infrahouse-al2023-ecs-key",
            "ssh_private_key_file": key_file,
            "iam_instance_profile": PROFILE,
        }
    assert not os.path.exists(key_file)


def test_network_removes_the_key_file_when_packer_fails():
    """A failed build doesn't leave the private key on the runner."""
    network = BuildNetwork.from_parameter(_args_ssm(), "/infrahouse/al2023-ecs/args")
    with pytest.raises(RuntimeError):
        with network.packer_variables() as variables:
            key_file = variables["ssh_private_key_file"]
            raise RuntimeError("packer failed")
    assert not os.path.exists(key_file)


@pytest.mark.parametrize("value", [None, ""])
@pytest.mark.parametrize("key", ["security_group_id", "iam_instance_profile"])
def test_network_parameter_missing_a_key_names_it_without_the_values(key: str, value: Optional[str]) -> None:
    """The error names the key that's missing or empty, and never prints the parameter, which holds a private key."""
    with pytest.raises(ValueError) as error:
        BuildNetwork.from_parameter(_args_ssm(**{key: value}), "/infrahouse/al2023-ecs/args")
    assert str(error.value) == f"/infrahouse/al2023-ecs/args has no {key}"


def test_network_needs_all_of_group_key_and_private_key_or_none():
    """Half a network (a group but no key) would make Packer create a key the build doesn't expect."""
    with pytest.raises(ValueError, match="all or none"):
        BuildNetwork("subnet-0a0a0a0a0a0a0a0a0", PROFILE, security_group_id="sg-0123456789abcdef0")


@pytest.mark.parametrize("profile", [None, ""])
def test_network_needs_an_instance_profile(profile: Optional[str]) -> None:
    """Packer reaches the instance through Session Manager, so there is no network without a profile."""
    with pytest.raises(ValueError, match="iam_instance_profile"):
        BuildNetwork("subnet-0a0a0a0a0a0a0a0a0", profile)


def test_temporary_network_lets_packer_create_key_and_group():
    """With only a subnet and a profile, Packer makes a temporary key pair and a group open to nobody."""
    network = BuildNetwork("subnet-0a0a0a0a0a0a0a0a0", PROFILE)
    assert network.is_temporary
    with network.packer_variables() as variables:
        assert variables == {
            "subnet_id": "subnet-0a0a0a0a0a0a0a0a0",
            "security_group_id": "",
            "ssh_keypair_name": "",
            "ssh_private_key_file": "",
            "iam_instance_profile": PROFILE,
        }


# --- BuildLeftovers ---


def test_leftovers_terminate_the_builds_instance_and_wait(ec2):
    """An instance Packer didn't terminate is terminated, and the cleanup waits until it's gone."""
    ec2.add_instance("i-0aaaaaaaaaaaaaaaa")
    removed = BuildLeftovers(ec2, BUILD_ID, temporary_network=False).remove()
    assert removed == ["i-0aaaaaaaaaaaaaaaa"]
    assert ec2.terminated == ["i-0aaaaaaaaaaaaaaaa"]
    assert ec2.waited == ["i-0aaaaaaaaaaaaaaaa"]


def test_leftovers_leave_other_builds_alone(ec2):
    """Only this build's instances are touched, found by its build_id tag."""
    ec2.add_instance("i-0bbbbbbbbbbbbbbbb", build_id="another-build")
    ec2.add_instance("i-0cccccccccccccccc", state="terminated")
    assert not BuildLeftovers(ec2, BUILD_ID, temporary_network=False).remove()
    assert ec2.terminated == []


def test_leftovers_of_a_ci_build_are_instances_only(ec2):
    """A CI build uses the key and group from aws-control; it neither looks for nor deletes either."""
    ec2.security_groups.append({"GroupId": "sg-0123456789abcdef0", "Tags": _tag("build_id", BUILD_ID)})
    BuildLeftovers(ec2, BUILD_ID, temporary_network=False).remove()
    assert "describe_key_pairs" not in ec2.calls
    assert "describe_security_groups" not in ec2.calls
    assert ec2.deleted_groups == []


def test_leftovers_of_a_temporary_network_include_key_and_group(ec2):
    """A build with a temporary network also leaves no key pair or security group, even if Packer was killed."""
    ec2.add_instance("i-0aaaaaaaaaaaaaaaa")
    ec2.security_groups.append({"GroupId": "sg-0aaaaaaaaaaaaaaaa", "Tags": _tag("build_id", BUILD_ID)})
    ec2.security_groups.append({"GroupId": "sg-0bbbbbbbbbbbbbbbb", "Tags": _tag("build_id", "another-build")})
    ec2.key_pairs.append(
        {"KeyPairId": "key-0aaaaaaaaaaaaaaaa", "KeyName": "packer_x", "Tags": _tag("build_id", BUILD_ID)}
    )
    ec2.group_busy_attempts = 2

    removed = BuildLeftovers(ec2, BUILD_ID, temporary_network=True, retry_delay=0).remove()

    assert removed == ["i-0aaaaaaaaaaaaaaaa", "sg-0aaaaaaaaaaaaaaaa", "key-0aaaaaaaaaaaaaaaa"]
    assert ec2.deleted_groups == ["sg-0aaaaaaaaaaaaaaaa"]
    assert ec2.deleted_keys == ["key-0aaaaaaaaaaaaaaaa"]


def test_leftovers_give_up_on_a_group_that_stays_in_use(ec2):
    """A group that can't be deleted is an error, not a silent leftover."""
    ec2.security_groups.append({"GroupId": "sg-0aaaaaaaaaaaaaaaa", "Tags": _tag("build_id", BUILD_ID)})
    ec2.group_busy_attempts = 100
    with pytest.raises(ClientError, match="DependencyViolation"):
        BuildLeftovers(ec2, BUILD_ID, temporary_network=True, retry_delay=0).remove()


def test_leftovers_with_nothing_left(ec2):
    """The usual case: Packer cleaned up, and there is nothing to do."""
    assert not BuildLeftovers(ec2, BUILD_ID, temporary_network=True).remove()


# --- PackerManifest ---


def _manifest(tmp_path, artifact_id: str) -> str:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"builds": [{"artifact_id": artifact_id}], "last_run_uuid": "x"}), encoding="utf-8")
    return str(path)


def test_manifest_gives_the_image_in_the_build_region(tmp_path):
    """Packer's manifest names one image, in the build region."""
    assert PackerManifest(_manifest(tmp_path, f"{REGION}:{BUILT_ID}")).image_id(REGION) == BUILT_ID


def test_manifest_with_copies_is_refused(tmp_path):
    """This build registers in us-west-1 only; a copy elsewhere means the template changed under it."""
    path = _manifest(tmp_path, f"{REGION}:{BUILT_ID},us-east-1:ami-0fedcba9876543210")
    with pytest.raises(BuildError, match="us-east-1"):
        PackerManifest(path).image_id(REGION)


def test_manifest_from_another_region_is_refused(tmp_path):
    """An image in another region than the one asked for is not this build's."""
    with pytest.raises(BuildError, match="us-east-1"):
        PackerManifest(_manifest(tmp_path, f"us-east-1:{BUILT_ID}")).image_id(REGION)


def test_missing_manifest_is_an_error(tmp_path):
    """No manifest means no image, whatever Packer's exit code said."""
    with pytest.raises(BuildError, match="manifest"):
        PackerManifest(str(tmp_path / "manifest.json")).image_id(REGION)


# --- Packer ---


class FakeProcess:  # pylint: disable=too-few-public-methods
    """A packer process that records its variables and exits with a given code."""

    seen: List[Dict] = []

    def __init__(self, command, cwd, returncode):
        var_file = [arg for arg in command if arg.startswith("-var-file=")][0].split("=", 1)[1]
        with open(var_file, encoding="utf-8") as variables:
            FakeProcess.seen.append({"command": command, "cwd": cwd, "variables": json.load(variables)})
        self._returncode = returncode

    def wait(self):
        """Exit."""
        return self._returncode


def _fake_popen(returncode):
    def popen(command, cwd):
        return FakeProcess(command, cwd, returncode)

    return popen


def test_packer_gets_variables_in_a_file_and_cleans_up_on_error(monkeypatch, tmp_path):
    """Variables go in a var file, and Packer is told to clean up after itself when a step fails."""
    FakeProcess.seen = []
    monkeypatch.setattr(build_module.subprocess, "Popen", _fake_popen(0))
    Packer(str(tmp_path)).build({"region": REGION, "ami_tags": {"created_by": "infrahouse-al2023-ecs"}})
    (seen,) = FakeProcess.seen
    assert seen["cwd"] == str(tmp_path)
    assert seen["command"][:2] == ["packer", "build"]
    assert "-on-error=cleanup" in seen["command"]
    assert seen["variables"] == {"region": REGION, "ami_tags": {"created_by": "infrahouse-al2023-ecs"}}


def test_packer_failure_is_an_error(monkeypatch, tmp_path):
    """A non-zero exit fails the build."""
    monkeypatch.setattr(build_module.subprocess, "Popen", _fake_popen(1))
    with pytest.raises(BuildError, match="exited with 1"):
        Packer(str(tmp_path)).build({"region": REGION})


# --- BuildFacts ---


def test_facts_report_lists_versions_before_and_after(tmp_path):
    """The report shows the release, the excluded packages as left alone, and every changed package."""
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(FACTS), encoding="utf-8")
    facts = BuildFacts.load(str(path))
    assert facts.release == "2023.12.20261204"
    assert facts.kernel == "6.1.192-240.417.amzn2023.x86_64"
    report = facts.report()
    assert "2023.12.20261119 -> 2023.12.20261204" in report
    assert "docker" in report and "0:25.0.18-1.amzn2023.0.4 (unchanged)" in report
    assert "glibc" in report and "0:2.34-231.amzn2023.0.5 -> 0:2.34-231.amzn2023.0.7" in report


def test_facts_without_the_verify_phase_are_refused(tmp_path):
    """Facts without 'changes' come from a build that never verified its reboot; they don't tag an image."""
    path = tmp_path / "facts.json"
    path.write_text(json.dumps({key: value for key, value in FACTS.items() if key != "changes"}), encoding="utf-8")
    with pytest.raises(BuildError, match="changes"):
        BuildFacts.load(str(path))


# --- ImageBuild ---


class FakePacker:  # pylint: disable=too-few-public-methods
    """Stands in for Packer: writes the manifest and facts a successful build leaves, or fails."""

    def __init__(self, workdir: str, ec2: FakeEC2, fail: bool = False):
        self.workdir = workdir
        self.ec2 = ec2
        self.fail = fail
        self.variables: Dict = {}

    def build(self, variables: Dict) -> None:
        """Launch an instance, then either fail leaving it behind or finish cleanly."""
        self.variables = variables
        self.ec2.add_instance("i-0dddddddddddddddd", build_id=variables["run_tags"]["build_id"])
        if self.fail:
            raise BuildError("packer build exited with 1")
        self.ec2.instances[-1]["State"]["Name"] = "terminated"
        with open(os.path.join(self.workdir, "manifest.json"), "w", encoding="utf-8") as manifest:
            json.dump({"builds": [{"artifact_id": f"{REGION}:{BUILT_ID}"}]}, manifest)
        with open(variables["facts_file"], "w", encoding="utf-8") as facts:
            json.dump(FACTS, facts)


def _image_build(tmp_path, ec2: FakeEC2, packer: FakePacker) -> ImageBuild:
    ssm = FakeSSM({"/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id": BASE_ID})
    return ImageBuild(
        ec2_client=ec2,
        ssm_client=ssm,
        region=REGION,
        architecture="x86_64",
        network=BuildNetwork("subnet-0a0a0a0a0a0a0a0a0", PROFILE),
        build_id=BUILD_ID,
        workdir=str(tmp_path),
        packer=packer,
    )


def test_build_registers_a_private_image_tagged_with_what_was_applied(tmp_path, ec2):
    """Packer gets the base, name and tags; afterwards the image and its snapshot get the release and kernel."""
    packer = FakePacker(str(tmp_path), ec2)
    image_id = _image_build(tmp_path, ec2, packer).run(datetime(2026, 12, 6, 1, 30, 5, tzinfo=timezone.utc))

    assert image_id == BUILT_ID
    variables = packer.variables
    assert variables["region"] == REGION
    assert variables["source_ami"] == BASE_ID
    assert variables["iam_instance_profile"] == PROFILE
    assert variables["ami_name"] == "infrahouse-al2023-ecs-x86_64-20261206013005"
    assert variables["ami_tags"]["created_by"] == "infrahouse-al2023-ecs"
    assert variables["ami_tags"]["base_image_id"] == BASE_ID
    assert variables["run_tags"] == {"created_by": "infrahouse-al2023-ecs", "build_id": BUILD_ID}
    # Nothing in the variables makes the image public or copies it.
    assert not {"ami_groups", "ami_users", "ami_regions", "snapshot_users"} & set(variables)

    assert ec2.created_tags == [
        {
            "Resources": [BUILT_ID, SNAPSHOT_ID],
            "Tags": [
                {"Key": "al2023_release", "Value": "2023.12.20261204"},
                {"Key": "kernel_version", "Value": "6.1.192-240.417.amzn2023.x86_64"},
            ],
        }
    ]


def test_failed_build_still_removes_what_it_launched(tmp_path, ec2):
    """Packer failing with an instance still up: the instance is terminated and the failure still raised."""
    packer = FakePacker(str(tmp_path), ec2, fail=True)
    with pytest.raises(BuildError, match="exited with 1"):
        _image_build(tmp_path, ec2, packer).run()
    assert ec2.terminated == ["i-0dddddddddddddddd"]
    assert ec2.created_tags == []


def test_build_ignores_outputs_of_an_earlier_build(tmp_path, ec2):
    """A manifest left by an earlier run must not be mistaken for this run's image."""
    (tmp_path / "manifest.json").write_text(json.dumps({"builds": [{"artifact_id": f"{REGION}:ami-0old"}]}))
    packer = FakePacker(str(tmp_path), ec2, fail=True)
    with pytest.raises(BuildError):
        _image_build(tmp_path, ec2, packer).run()
    assert not (tmp_path / "manifest.json").exists()
