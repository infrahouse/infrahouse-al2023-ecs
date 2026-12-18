"""
Fakes of EC2 images and snapshots, and of SSM parameters, in several regions at once.

Change detection, publishing and retention all act on the same things: this pipeline's images in the four
regions, their snapshots, their launch permissions, and each region's "latest" parameter. :class:`FakeAWS` holds
them all, on one simulated clock, and hands out per-region clients the way ``boto3.client(service, region_name)``
would. Every change is appended to :attr:`FakeAWS.events`, so a test can check the order of what happened.

The fakes enforce the build role's rules from aws-control-303467602807 (slices 2 and 5a), because the code must
work within them:

- an image may be made public, or stop being public, only while it's tagged ``created_by = infrahouse-al2023-ecs``
  and ``gate_verdict = passed``, and only for the group ``all``;
- an image or snapshot may be deregistered or deleted only while it's tagged ``created_by``;
- a copy takes the tags of its ``TagSpecifications``, and with ``CopyImageTags`` the source image's tags too.
"""

import fnmatch
import itertools
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

from botocore.exceptions import ClientError

# Placeholders, not real accounts.
ACCOUNT = "000000000000"
OTHER_ACCOUNT = "999999999999"

BUILD_REGION = "us-west-1"
COPY_REGIONS = ["us-east-1", "us-east-2", "us-west-2"]
ALL_REGIONS = [BUILD_REGION, *COPY_REGIONS]

CREATED_BY = "infrahouse-al2023-ecs"
LATEST = "/infrahouse/al2023-ecs/latest/x86_64"
RECOMMENDED = "/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id"

#: The simulated "now" every test starts at.
NOW = datetime(2026, 12, 6, 18, 0, 0, tzinfo=timezone.utc)


def client_error(code: str, operation: str) -> ClientError:
    """
    A ClientError as botocore raises it.

    :param code: The error code.
    :param operation: The API operation.
    :return: The error.
    """
    return ClientError({"Error": {"Code": code, "Message": f"{code} (fake)"}}, operation)


class FakeClock:
    """Simulated time, in seconds from the start of the test. Sleeping advances it."""

    # No wait of the pipeline's comes near a day: one that gets there has no bound, and would hang the test.
    UNBOUNDED = 24 * 3600

    def __init__(self):
        self.time = 0.0

    def now(self) -> float:
        """The current simulated time."""
        return self.time

    def sleep(self, seconds: float) -> None:
        """Advance the clock."""
        self.time += seconds
        assert self.time < self.UNBOUNDED, "a wait has no bound"


class FakeAWS:  # pylint: disable=too-many-instance-attributes
    """
    Images, snapshots and parameters in every region, and the failures a test asks for.

    Failures are keyed by ``(region, operation)``; the value is the error code to raise, once per call, for as
    long as it is set.
    """

    def __init__(self):
        self.clock = FakeClock()
        self.images: Dict[str, Dict[str, Dict[str, Any]]] = {region: {} for region in ALL_REGIONS}
        self.snapshots: Dict[str, Dict[str, Dict[str, Any]]] = {region: {} for region in ALL_REGIONS}
        self.parameters: Dict[str, Dict[str, str]] = {region: {} for region in ALL_REGIONS}
        self.events: List[Tuple[str, str, str]] = []
        self.failures: Dict[Tuple[str, str], str] = {}
        self.copy_calls: List[Dict[str, Any]] = []
        #: Seconds a copy takes to become available, per destination region.
        self.copy_seconds: Dict[str, float] = {region: 300 for region in ALL_REGIONS}
        #: Copies that end in the "failed" state, per destination region.
        self.copy_fails: Set[str] = set()
        #: Regions where CopyImageTags copies nothing, as if the source's tags weren't readable.
        self.copy_drops_tags: Set[str] = set()
        #: Snapshots the role may not delete: their DeleteSnapshot is UnauthorizedOperation, dry run or not.
        self.undeletable_snapshots: Set[str] = set()
        #: Regions where DescribeImages with ExecutableUsers, the listing of the account's public images, fails with
        #: InternalError. Every other DescribeImages there works.
        self.executable_users_fails: Set[str] = set()
        #: Operations, by ``(region, operation)``, whose dry run succeeds and whose real call then fails with
        #: InternalError: a failure after retention's checks passed.
        self.real_call_failures: Set[Tuple[str, str]] = set()
        #: Seconds DescribeImages goes on listing an image as public after it was made private. EC2 did that in run
        #: 50319898437: a count taken 0.2 s after four images were made private still had all four.
        self.public_lag: float = 0.0
        self._ids = itertools.count(1)

    # --- Public methods ---

    def add_image(  # pylint: disable=too-many-arguments
        self,
        region: str,
        *,
        name: str,
        age: timedelta,
        tags: Optional[Dict[str, str]] = None,
        public: bool = False,
        owner: str = ACCOUNT,
        state: str = "available",
        encrypted: bool = False,
        snapshot_tags: Optional[Dict[str, str]] = None,
    ) -> str:
        """
        Register an image with one snapshot.

        :param region: Where.
        :param name: Its name.
        :param age: How old it is at :data:`NOW`.
        :param tags: Its tags; ``created_by`` alone when None.
        :param public: Whether the group ``all`` may launch it.
        :param owner: The owning account.
        :param state: Its state.
        :param encrypted: Whether its snapshot is encrypted.
        :param snapshot_tags: The snapshot's tags; ``created_by`` alone when None.
        :return: The image ID.
        """
        image_id = self._new_id("ami")
        snapshot_id = self._new_id("snap")
        self.snapshots[region][snapshot_id] = {
            "SnapshotId": snapshot_id,
            "Tags": dict({"created_by": CREATED_BY} if snapshot_tags is None else snapshot_tags),
        }
        self.images[region][image_id] = {
            "ImageId": image_id,
            "Name": name,
            "Description": f"{name} description",
            "State": state,
            "OwnerId": owner,
            "CreationDate": (NOW - age).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "Architecture": "x86_64",
            "Tags": dict({"created_by": CREATED_BY} if tags is None else tags),
            "LaunchPermissions": {"all"} if public else set(),
            "BlockDeviceMappings": [
                {"DeviceName": "/dev/xvda", "Ebs": {"SnapshotId": snapshot_id, "Encrypted": encrypted}}
            ],
        }
        return image_id

    def client(self, service: str, region: str) -> Any:
        """
        A client of one service in one region, as ``boto3.client(service, region_name=region)``.

        :param service: ``ec2`` or ``ssm``.
        :param region: The region.
        :return: The client.
        """
        if service == "ec2":
            return FakeEC2(self, region)
        if service == "ssm":
            return FakeSSM(self, region)
        raise AssertionError(f"no fake for {service}")

    def image(self, region: str, image_id: str) -> Dict[str, Any]:
        """
        An image as stored.

        :param region: Where it is.
        :param image_id: The image.
        :return: Its record.
        """
        return self.images[region][image_id]

    def is_public(self, region: str, image_id: str) -> bool:
        """
        :return: Whether the group ``all`` may launch the image.
        """
        return "all" in self.images[region][image_id]["LaunchPermissions"]

    def latest(self, region: str) -> Optional[str]:
        """
        :return: The value of the region's "latest" parameter, or None when it doesn't exist.
        """
        return self.parameters[region].get(LATEST)

    def fail(self, region: str, operation: str) -> None:
        """
        Make an operation of a region fail with an ``InternalError`` while this is set.

        :param region: The region.
        :param operation: The client method's name, such as ``copy_image``.
        """
        self.failures[(region, operation)] = "InternalError"

    def check_failure(self, region: str, operation: str) -> None:
        """
        Raise the failure a test set for the operation, if any.

        :param region: The region.
        :param operation: The client method's name.
        """
        code = self.failures.get((region, operation))
        if code:
            raise client_error(code, operation)

    def check_real_call_failure(self, region: str, operation: str) -> None:
        """
        Raise the failure a test set for the operation's real call, if any. Called after the dry run has answered.

        :param region: The region.
        :param operation: The client method's name.
        """
        if (region, operation) in self.real_call_failures:
            raise client_error("InternalError", operation)

    def record(self, region: str, action: str, subject: str) -> None:
        """
        Note a change.

        :param region: Where.
        :param action: What, such as ``public`` or ``latest``.
        :param subject: The image or parameter value.
        """
        self.events.append((region, action, subject))

    # --- Private methods ---

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}-{next(self._ids):017x}"


class FakePaginator:  # pylint: disable=too-few-public-methods
    """A paginator over one call that returns everything in one page."""

    def __init__(self, method: Callable[..., Dict[str, Any]]):
        self._method = method

    def paginate(self, **kwargs) -> Iterator[Dict[str, Any]]:
        """Yield the call's one page."""
        yield self._method(**kwargs)


class FakeEC2:
    """EC2 in one region: images, snapshots, copies and launch permissions."""

    def __init__(self, aws: FakeAWS, region: str):
        self._aws = aws
        self._region = region

    # --- Public methods ---

    def copy_image(self, **kwargs) -> Dict[str, str]:  # pylint: disable=too-many-locals
        """CopyImage into this region, with the role's tagging rules."""
        self._aws.check_failure(self._region, "copy_image")
        self._aws.copy_calls.append({"Region": self._region, **kwargs})
        source = self._aws.images[kwargs["SourceRegion"]][kwargs["SourceImageId"]]
        tags_by_type: Dict[str, Dict[str, str]] = {"image": {}, "snapshot": {}}
        for specification in kwargs.get("TagSpecifications", []):
            assert specification["ResourceType"] in tags_by_type, specification
            tags_by_type[specification["ResourceType"]].update(
                {tag["Key"]: tag["Value"] for tag in specification["Tags"]}
            )
        image_tags = {}
        if kwargs.get("CopyImageTags") and self._region not in self._aws.copy_drops_tags:
            image_tags.update(source["Tags"])
        image_tags.update(tags_by_type["image"])
        image_id = self._aws.add_image(
            self._region,
            name=kwargs["Name"],
            age=timedelta(0),
            tags=image_tags,
            state="pending",
            snapshot_tags=tags_by_type["snapshot"],
        )
        image = self._aws.image(self._region, image_id)
        image["Description"] = kwargs.get("Description", "")
        image["_ready_at"] = self._aws.clock.now() + self._aws.copy_seconds[self._region]
        self._aws.record(self._region, "copy", image_id)
        return {"ImageId": image_id}

    def delete_snapshot(self, SnapshotId: str, DryRun: bool = False) -> None:  # pylint: disable=invalid-name
        """DeleteSnapshot: only a snapshot tagged created_by, and not one a registered image uses."""
        self._aws.check_failure(self._region, "delete_snapshot")
        snapshot = self._aws.snapshots[self._region][SnapshotId]
        if SnapshotId in self._aws.undeletable_snapshots or snapshot["Tags"].get("created_by") != CREATED_BY:
            raise client_error("UnauthorizedOperation", "DeleteSnapshot")
        if DryRun:
            raise client_error("DryRunOperation", "DeleteSnapshot")
        self._aws.check_real_call_failure(self._region, "delete_snapshot")
        for image in self._aws.images[self._region].values():
            for mapping in image["BlockDeviceMappings"]:
                if mapping["Ebs"]["SnapshotId"] == SnapshotId:
                    raise client_error("InvalidSnapshot.InUse", "DeleteSnapshot")
        del self._aws.snapshots[self._region][SnapshotId]
        self._aws.record(self._region, "delete_snapshot", SnapshotId)

    def deregister_image(self, ImageId: str, DryRun: bool = False) -> None:  # pylint: disable=invalid-name
        """DeregisterImage: only an image tagged created_by."""
        self._aws.check_failure(self._region, "deregister_image")
        image = self._aws.images[self._region][ImageId]
        if image["Tags"].get("created_by") != CREATED_BY:
            raise client_error("UnauthorizedOperation", "DeregisterImage")
        if DryRun:
            raise client_error("DryRunOperation", "DeregisterImage")
        self._aws.check_real_call_failure(self._region, "deregister_image")
        del self._aws.images[self._region][ImageId]
        self._aws.record(self._region, "deregister", ImageId)

    def describe_images(self, **kwargs) -> Dict[str, List[Dict[str, Any]]]:
        """DescribeImages with ImageIds, Owners, ExecutableUsers and the filters the pipeline uses."""
        self._aws.check_failure(self._region, "describe_images")
        if kwargs.get("ExecutableUsers") is not None and self._region in self._aws.executable_users_fails:
            raise client_error("InternalError", "DescribeImages")
        images = []
        for image in self._aws.images[self._region].values():
            self._advance_copy(image)
            if self._matches(image, **kwargs):
                images.append(self._as_returned(image))
        return {"Images": images}

    def get_paginator(self, name: str) -> FakePaginator:
        """A paginator for DescribeImages."""
        assert name == "describe_images", name
        return FakePaginator(self.describe_images)

    def modify_image_attribute(  # pylint: disable=invalid-name
        self, ImageId: str, LaunchPermission: Dict[str, List[Dict[str, str]]], DryRun: bool = False
    ) -> None:
        """
        The launch permission: only for the group ``all``, and only on an image tagged created_by and passed.
        """
        self._aws.check_failure(self._region, "modify_image_attribute")
        image = self._aws.images[self._region][ImageId]
        ((change, permissions),) = LaunchPermission.items()
        tags = image["Tags"]
        allowed = (
            permissions == [{"Group": "all"}]
            and tags.get("created_by") == CREATED_BY
            and tags.get("gate_verdict") == "passed"
        )
        if not allowed:
            raise client_error("UnauthorizedOperation", "ModifyImageAttribute")
        if DryRun:
            raise client_error("DryRunOperation", "ModifyImageAttribute")
        if change == "Add":
            image["LaunchPermissions"].add("all")
            self._aws.record(self._region, "public", ImageId)
        else:
            assert change == "Remove", change
            image["LaunchPermissions"].discard("all")
            image["_private_at"] = self._aws.clock.now()
            self._aws.record(self._region, "private", ImageId)

    # --- Private methods ---

    def _advance_copy(self, image: Dict[str, Any]) -> None:
        ready_at = image.get("_ready_at")
        if image["State"] == "pending" and ready_at is not None and self._aws.clock.now() >= ready_at:
            image["State"] = "failed" if self._region in self._aws.copy_fails else "available"

    def _as_returned(self, image: Dict[str, Any]) -> Dict[str, Any]:
        returned = {key: value for key, value in image.items() if not key.startswith("_") and key != "Tags"}
        returned["Public"] = self._listed_as_public(image)
        del returned["LaunchPermissions"]
        if image["Tags"]:
            returned["Tags"] = [{"Key": key, "Value": value} for key, value in image["Tags"].items()]
        return returned

    def _listed_as_public(self, image: Dict[str, Any]) -> bool:
        """
        Whether DescribeImages says the image is public: it is, or it stopped being less than ``public_lag`` ago.
        """
        if "all" in image["LaunchPermissions"]:
            return True
        private_at = image.get("_private_at")
        return private_at is not None and self._aws.clock.now() < private_at + self._aws.public_lag

    def _matches(self, image: Dict[str, Any], **kwargs) -> bool:  # pylint: disable=too-many-return-statements
        if "ImageIds" in kwargs and image["ImageId"] not in kwargs["ImageIds"]:
            return False
        owners = kwargs.get("Owners")
        if owners is not None:
            assert owners == ["self"], owners
            if image["OwnerId"] != ACCOUNT:
                return False
        if kwargs.get("ExecutableUsers") is not None:
            assert kwargs["ExecutableUsers"] == ["all"], kwargs["ExecutableUsers"]
            if not self._listed_as_public(image):
                return False
        for image_filter in kwargs.get("Filters", []):
            name, values = image_filter["Name"], image_filter["Values"]
            if name == "name":
                actual = image["Name"]
            elif name.startswith("tag:"):
                actual = image["Tags"].get(name[4:])
            elif name == "is-public":
                actual = "true" if self._listed_as_public(image) else "false"
            elif name == "state":
                actual = image["State"]
            else:
                raise AssertionError(f"the fake has no filter {name}")
            if actual is None or not any(fnmatch.fnmatchcase(actual, value) for value in values):
                return False
        return True


class FakeSSM:
    """SSM in one region: the parameters the pipeline reads and writes."""

    def __init__(self, aws: FakeAWS, region: str):
        self._aws = aws
        self._region = region

    def get_parameter(self, Name: str, WithDecryption: bool = False) -> Dict[str, Any]:  # pylint: disable=invalid-name
        """GetParameter."""
        del WithDecryption
        self._aws.check_failure(self._region, "get_parameter")
        if Name not in self._aws.parameters[self._region]:
            raise client_error("ParameterNotFound", "GetParameter")
        return {"Parameter": {"Name": Name, "Value": self._aws.parameters[self._region][Name]}}

    def put_parameter(  # pylint: disable=invalid-name
        self, Name: str, Value: str, Type: str, Overwrite: bool = False
    ) -> Dict[str, int]:
        """PutParameter: a String parameter, overwritten."""
        self._aws.check_failure(self._region, "put_parameter")
        assert Type == "String", Type
        assert Overwrite, "the pipeline overwrites the latest parameter"
        self._aws.parameters[self._region][Name] = Value
        self._aws.record(self._region, "latest", Value)
        return {"Version": 2}
