"""
One Packer build of the image, and what Packer can't do by itself.

Packer registers the image with the tags known before the build starts. What the provisioner applied (the
AL2023 release and the kernel) is known only afterwards, so :class:`ImageBuild` tags the image with it.

Packer removes its instance, temporary key pair and temporary security group when a build fails. A Packer
that is killed can't. :class:`BuildLeftovers` finds whatever a build launched by its ``build_id`` tag and
removes it, after every build and from the workflow's last step.
"""

import json
import logging
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

from botocore.exceptions import ClientError

from al2023_ecs.image import CREATED_BY, BaseImage, ImageIdentity

LOG = logging.getLogger(__name__)

#: SSM parameter (SecureString JSON) with the build's subnet, security group, SSH key and instance profile, from
#: aws-control-628654596326. It mirrors ``/infrahouse/ubuntu-pro/args``.
ARGS_PARAMETER = "/infrahouse/al2023-ecs/args"

#: Where Packer's manifest post-processor writes, relative to the template directory.
MANIFEST_FILE = "manifest.json"

#: Where Packer downloads the provisioner's facts to, relative to the template directory.
FACTS_FILE = "build-facts.json"

#: Run tag on everything a build launches, so the build (or the workflow, after a cancellation) finds it.
BUILD_ID_TAG = "build_id"


class BuildError(RuntimeError):
    """The build failed, or produced something this pipeline doesn't register."""


class BuildNetwork:
    """
    Where the build instance runs and how Packer reaches it.

    Packer's SSH goes through a Session Manager session to the instance's SSM agent, so the instance always needs
    an instance profile that lets the agent register, and no security group needs an inbound rule.

    Either Packer uses a security group and key pair made for this pipeline (all three of
    *security_group_id*, *ssh_keypair_name* and *ssh_private_key*), or none of them, and Packer creates a
    temporary key pair and a temporary security group with no inbound rule.

    :param subnet_id: Subnet to launch the build instance in. It must give the instance a route to the internet.
    :param iam_instance_profile: Name of the instance profile the build instance is launched with.
    :param security_group_id: Security group for the build instance.
    :param ssh_keypair_name: Name of the EC2 key pair the instance is launched with.
    :param ssh_private_key: Private key of that key pair.
    :raises ValueError: When there is no instance profile, or only some of the three are given.
    """

    _PARAMETER_KEYS = (
        "subnet_id",
        "security_group_id",
        "ssh_keypair_name",
        "ssh_private_key",
        "iam_instance_profile",
    )

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        subnet_id: str,
        iam_instance_profile: str,
        security_group_id: Optional[str] = None,
        ssh_keypair_name: Optional[str] = None,
        ssh_private_key: Optional[str] = None,
    ) -> None:
        if not iam_instance_profile:
            raise ValueError("Give iam_instance_profile: Packer reaches the build instance through Session Manager")
        given = [value is not None for value in (security_group_id, ssh_keypair_name, ssh_private_key)]
        if any(given) and not all(given):
            raise ValueError("Give security_group_id, ssh_keypair_name and ssh_private_key all or none")
        self._subnet_id = subnet_id
        self._iam_instance_profile = iam_instance_profile
        self._security_group_id = security_group_id
        self._ssh_keypair_name = ssh_keypair_name
        self._ssh_private_key = ssh_private_key

    # --- Public properties ---

    @property
    def is_temporary(self) -> bool:
        """
        :return: True when Packer creates the key pair and security group for this build.
        """
        return self._security_group_id is None

    # --- Public methods ---

    @classmethod
    def from_parameter(cls, ssm_client: Any, name: str) -> "BuildNetwork":
        """
        Read the network from the pipeline's SSM parameter.

        :param ssm_client: boto3 SSM client in the build region.
        :param name: The parameter, usually :data:`ARGS_PARAMETER`.
        :return: The network it describes.
        :raises ValueError: When the parameter lacks a key. The message names the keys, never the values:
            the parameter holds a private key.
        """
        value = json.loads(ssm_client.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"])
        missing = [key for key in cls._PARAMETER_KEYS if not value.get(key)]
        if missing:
            raise ValueError(f"{name} has no {', '.join(missing)}")
        return cls(**{key: value[key] for key in cls._PARAMETER_KEYS})

    @contextmanager
    def packer_variables(self) -> Iterator[Dict[str, str]]:
        """
        The Packer variables for this network, valid while the context lasts.

        The private key goes to Packer as a file readable by this user only, removed when the context
        ends, however it ends. An empty value tells the template to let Packer create a temporary one.

        :return: Context manager yielding ``subnet_id``, ``security_group_id``, ``ssh_keypair_name``,
            ``ssh_private_key_file`` and ``iam_instance_profile``.
        """
        if self.is_temporary:
            yield {
                "subnet_id": self._subnet_id,
                "security_group_id": "",
                "ssh_keypair_name": "",
                "ssh_private_key_file": "",
                "iam_instance_profile": self._iam_instance_profile,
            }
            return
        descriptor, key_file = tempfile.mkstemp(prefix="al2023-ecs-key-", suffix=".pem")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as key:
                key.write(self._ssh_private_key)
            yield {
                "subnet_id": self._subnet_id,
                "security_group_id": self._security_group_id,
                "ssh_keypair_name": self._ssh_keypair_name,
                "ssh_private_key_file": key_file,
                "iam_instance_profile": self._iam_instance_profile,
            }
        finally:
            os.remove(key_file)


class BuildLeftovers:
    """
    Whatever one build launched and is still there: found by the build's :data:`BUILD_ID_TAG` tag.

    :param ec2_client: boto3 EC2 client in the build region.
    :param build_id: The build's ID.
    :param temporary_network: Whether the build had Packer create a key pair and security group. A build
        with the pipeline's own network creates neither, so neither is looked for: the CI role isn't
        granted to list key pairs, and has no business deleting a security group.
    :param retry_delay: Seconds between attempts to delete a security group still held by a terminating
        instance's network interface.
    """

    _GROUP_ATTEMPTS = 30
    _LIVE_STATES = ["pending", "running", "shutting-down", "stopping", "stopped"]

    def __init__(self, ec2_client: Any, build_id: str, temporary_network: bool, retry_delay: float = 10):
        self._ec2 = ec2_client
        self._build_id = build_id
        self._temporary_network = temporary_network
        self._retry_delay = retry_delay

    # --- Public methods ---

    def instances(self, include_terminated: bool = False) -> List[str]:
        """
        The build's instances.

        :param include_terminated: Also those already terminated, which EC2 still lists for about an hour.
        :return: Their IDs.
        """
        filters = self._filters()
        if not include_terminated:
            filters.append({"Name": "instance-state-name", "Values": self._LIVE_STATES})
        instance_ids = []
        for page in self._ec2.get_paginator("describe_instances").paginate(Filters=filters):
            for reservation in page["Reservations"]:
                instance_ids.extend(instance["InstanceId"] for instance in reservation["Instances"])
        return instance_ids

    def remove(self) -> List[str]:
        """
        Terminate the build's instances, then delete its temporary security groups and key pairs.

        :return: IDs of what was removed; empty when Packer had already cleaned up.
        :raises botocore.exceptions.ClientError: When something can't be removed. A leftover is an error,
            never a warning.
        """
        removed = []
        instance_ids = self.instances()
        if instance_ids:
            LOG.warning("Terminating instances build %s left: %s", self._build_id, ", ".join(instance_ids))
            self._ec2.terminate_instances(InstanceIds=instance_ids)
            self._ec2.get_waiter("instance_terminated").wait(InstanceIds=instance_ids)
            removed.extend(instance_ids)
        if self._temporary_network:
            for group_id in self._security_groups():
                LOG.warning("Deleting security group build %s left: %s", self._build_id, group_id)
                self._delete_security_group(group_id)
                removed.append(group_id)
            for key_pair_id in self._key_pairs():
                LOG.warning("Deleting key pair build %s left: %s", self._build_id, key_pair_id)
                self._ec2.delete_key_pair(KeyPairId=key_pair_id)
                removed.append(key_pair_id)
        return removed

    # --- Private methods ---

    def _delete_security_group(self, group_id: str) -> None:
        for attempt in range(1, self._GROUP_ATTEMPTS + 1):
            try:
                self._ec2.delete_security_group(GroupId=group_id)
                return
            except ClientError as error:
                # The terminated instance's network interface can hold the group for a short while.
                if error.response["Error"]["Code"] != "DependencyViolation" or attempt == self._GROUP_ATTEMPTS:
                    raise
                LOG.info("%s is still in use; retrying in %s s", group_id, self._retry_delay)
                time.sleep(self._retry_delay)

    def _filters(self) -> List[Dict[str, Any]]:
        return [{"Name": f"tag:{BUILD_ID_TAG}", "Values": [self._build_id]}]

    def _key_pairs(self) -> List[str]:
        return [key["KeyPairId"] for key in self._ec2.describe_key_pairs(Filters=self._filters())["KeyPairs"]]

    def _security_groups(self) -> List[str]:
        groups = self._ec2.describe_security_groups(Filters=self._filters())["SecurityGroups"]
        return [group["GroupId"] for group in groups]


class BuildFacts:
    """
    What the provisioner applied, as ``al2023_ecs/patch.py`` recorded it on the build instance.

    :param data: The facts file's content.
    :raises BuildError: When a fact is missing: the provisioner didn't finish both phases.
    """

    _REQUIRED = ("base_release", "al2023_release", "kernel", "excluded_packages", "changes")

    def __init__(self, data: Dict[str, Any]):
        missing = [key for key in self._REQUIRED if key not in data]
        if missing:
            raise BuildError(f"The build's facts have no {', '.join(missing)}")
        self._data = data

    # --- Public properties ---

    @property
    def kernel(self) -> str:
        """
        :return: The kernel the image boots.
        """
        return self._data["kernel"]

    @property
    def release(self) -> str:
        """
        :return: The AL2023 release whose security updates the image carries.
        """
        return self._data["al2023_release"]

    # --- Public methods ---

    @classmethod
    def load(cls, path: str) -> "BuildFacts":
        """
        Read the facts file Packer downloaded.

        :param path: The file.
        :return: The facts.
        :raises BuildError: When the file is missing or incomplete.
        """
        try:
            with open(path, encoding="utf-8") as facts:
                return cls(json.load(facts))
        except FileNotFoundError as error:
            raise BuildError(f"Packer finished without downloading the build's facts to {path}") from error

    def report(self) -> str:
        """
        The package versions before and after, for the build log.

        :return: Several lines of text.
        """
        lines = [
            f"AL2023 release: {self._data['base_release']} -> {self.release}",
            f"Kernel: {self.kernel}",
            "Held at the base image's versions:",
        ]
        lines += [
            f"  {name} {version} (unchanged)" for name, version in sorted(self._data["excluded_packages"].items())
        ]
        lines.append("Changed:")
        lines += [
            f"  {change['package']}.{change['arch']} {change['before'] or '-'} -> {change['after'] or '-'}"
            for change in self._data["changes"]
        ]
        return "\n".join(lines)


class PackerManifest:
    """
    The manifest Packer's manifest post-processor writes.

    :param path: The manifest file.
    """

    def __init__(self, path: str):
        self._path = path

    def image_id(self, region: str) -> str:
        """
        The image the last build registered.

        :param region: The build region.
        :return: The image ID.
        :raises BuildError: When there's no manifest, or the build registered anything but one image in
            *region*. This slice never copies the image to other regions.
        """
        try:
            with open(self._path, encoding="utf-8") as manifest:
                artifact_id = json.load(manifest)["builds"][-1]["artifact_id"]
        except FileNotFoundError as error:
            raise BuildError(f"Packer wrote no manifest at {self._path}") from error
        # "us-west-1:ami-0123", one region:image pair per region the image is in.
        images = dict(pair.split(":", 1) for pair in artifact_id.split(","))
        if list(images) != [region]:
            raise BuildError(f"Expected one image in {region}; Packer registered it in {', '.join(images)}")
        return images[region]


class Packer:
    """
    Runs ``packer build`` on the template in a directory.

    :param workdir: The directory with ``packer.pkr.hcl``.
    :param executable: The packer binary.
    """

    def __init__(self, workdir: str, executable: str = "packer"):
        self._workdir = workdir
        self._executable = executable

    def build(self, variables: Dict[str, Any]) -> None:
        """
        Build with *variables*, passed in a var file.

        ``-on-error=cleanup`` makes Packer terminate its instance and delete its temporary key pair and
        security group when a step fails. It's Packer's default; it's spelled out because the build relies on it.

        :param variables: The template's variables.
        :raises BuildError: When Packer exits non-zero.
        :raises KeyboardInterrupt: Re-raised once Packer, interrupted too, has finished cleaning up.
        """
        with tempfile.TemporaryDirectory(prefix="al2023-ecs-") as directory:
            var_file = os.path.join(directory, "build.pkrvars.json")
            with open(var_file, "w", encoding="utf-8") as output:
                json.dump(variables, output)
            command = [self._executable, "build", "-color=false", "-on-error=cleanup", f"-var-file={var_file}", "."]
            LOG.info("Running: %s", " ".join(command))
            # Popen rather than subprocess.run: on Ctrl-C, run() kills the child at once, and Packer, which got
            # the same SIGINT, needs time to terminate its instance.
            process = subprocess.Popen(command, cwd=self._workdir)  # pylint: disable=consider-using-with
            try:
                returncode = process.wait()
            except KeyboardInterrupt:
                LOG.warning("Interrupted; waiting for Packer to clean up")
                process.wait()
                raise
        if returncode != 0:
            raise BuildError(f"packer build exited with {returncode}")


class ImageBuild:
    """
    Build one image: Packer, then the tags it can't set, and never a leftover.

    :param ec2_client: boto3 EC2 client in the build region.
    :param ssm_client: boto3 SSM client in the build region.
    :param region: The build region.
    :param architecture: The architecture to build.
    :param network: Where the build instance runs.
    :param build_id: Tags everything the build launches.
    :param workdir: The directory with ``packer.pkr.hcl``; Packer's outputs land there.
    :param packer: Runs Packer; a :class:`Packer` in *workdir* when None.
    :param instance_type: The build instance's type.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        ec2_client: Any,
        ssm_client: Any,
        region: str,
        architecture: str,
        network: BuildNetwork,
        build_id: str,
        workdir: str,
        packer: Optional[Packer] = None,
        instance_type: str = "t3.small",
    ):
        self._ec2 = ec2_client
        self._ssm = ssm_client
        self._region = region
        self._architecture = architecture
        self._network = network
        self._build_id = build_id
        self._workdir = workdir
        self._packer = packer or Packer(workdir)
        self._instance_type = instance_type

    # --- Public properties ---

    @property
    def run_tags(self) -> Dict[str, str]:
        """
        :return: Tags on everything the build launches: instance, volume, temporary key pair and group.
        """
        return {"created_by": CREATED_BY, BUILD_ID_TAG: self._build_id}

    # --- Public methods ---

    def run(self, build_time: Optional[datetime] = None) -> str:
        """
        Build and register the image.

        :param build_time: When the build started; now when None. It names the image.
        :return: The new image's ID.
        :raises BuildError: When Packer fails or produces something this pipeline doesn't register.
        """
        base = BaseImage.recommended(self._ssm, self._ec2, self._architecture)
        identity = ImageIdentity(base, build_time or datetime.now(timezone.utc))
        LOG.info("Building %s from %s (%s), build %s", identity.name, base.image_id, base.name, self._build_id)

        manifest = os.path.join(self._workdir, MANIFEST_FILE)
        facts_file = os.path.join(self._workdir, FACTS_FILE)
        # Packer's manifest post-processor appends: an earlier run's entry must not pass for this run's image.
        for stale in (manifest, facts_file):
            if os.path.exists(stale):
                os.remove(stale)

        try:
            with self._network.packer_variables() as network:
                self._packer.build(
                    {
                        **network,
                        "region": self._region,
                        "instance_type": self._instance_type,
                        "source_ami": base.image_id,
                        "ami_name": identity.name,
                        "ami_tags": identity.tags,
                        "run_tags": self.run_tags,
                        "facts_file": facts_file,
                    }
                )
        finally:
            removed = BuildLeftovers(self._ec2, self._build_id, self._network.is_temporary).remove()
            if removed:
                LOG.warning("Removed what Packer left behind: %s", ", ".join(removed))

        image_id = PackerManifest(manifest).image_id(self._region)
        facts = BuildFacts.load(facts_file)
        self._tag(image_id, ImageIdentity.patch_tags(facts.release, facts.kernel))
        LOG.info("Registered %s (%s)\n%s", image_id, identity.name, facts.report())
        return image_id

    # --- Private methods ---

    def _tag(self, image_id: str, tags: Dict[str, str]) -> None:
        (image,) = self._ec2.describe_images(ImageIds=[image_id])["Images"]
        snapshot_ids = [
            mapping["Ebs"]["SnapshotId"]
            for mapping in image["BlockDeviceMappings"]
            if "SnapshotId" in mapping.get("Ebs", {})
        ]
        self._ec2.create_tags(
            Resources=[image_id, *snapshot_ids],
            Tags=[{"Key": key, "Value": value} for key, value in tags.items()],
        )
