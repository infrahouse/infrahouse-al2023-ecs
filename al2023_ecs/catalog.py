"""
This pipeline's images in one region, as change detection, publishing and retention see them.

An image is this pipeline's when three things hold: the account owns it, it's tagged
``created_by = infrahouse-al2023-ecs``, and its name is ``infrahouse-al2023-ecs-<architecture>-<build time>``.
The tag alone isn't enough: tags on a public image are per account, and a hand-made image could carry it. The name
alone isn't either. Together they never match ubuntu-pro's images, or anyone else's.

An image is *published* when it's public and passed the gate (``gate_verdict = passed``).
"""

import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from al2023_ecs.gate import VERDICT_PASSED, VERDICT_TAG
from al2023_ecs.image import CREATED_BY, NAME_PREFIX


class PipelineImage:
    """
    One of this pipeline's images, as ``DescribeImages`` returns it.

    :param image: The image.
    """

    def __init__(self, image: Dict[str, Any]):
        self._image = image
        self._tags = {tag["Key"]: tag["Value"] for tag in image.get("Tags", [])}

    def __repr__(self) -> str:
        return f"PipelineImage({self.image_id!r}, {self.name!r})"

    # --- Public properties ---

    @property
    def created(self) -> datetime:
        """
        :return: When EC2 created the image: for a copy, when it was copied.
        """
        return datetime.fromisoformat(self._image["CreationDate"].replace("Z", "+00:00"))

    @property
    def description(self) -> str:
        """
        :return: The image's description; empty when it has none.
        """
        return self._image.get("Description", "")

    @property
    def image_id(self) -> str:
        """
        :return: The image ID.
        """
        return self._image["ImageId"]

    @property
    def is_encrypted(self) -> bool:
        """
        :return: Whether any of its EBS snapshots is encrypted. An image with one can't be made public.
        """
        return any(mapping.get("Ebs", {}).get("Encrypted", False) for mapping in self._image["BlockDeviceMappings"])

    @property
    def is_passed(self) -> bool:
        """
        :return: Whether the gate's verdict on it is ``passed``.
        """
        return self._tags.get(VERDICT_TAG) == VERDICT_PASSED

    @property
    def is_public(self) -> bool:
        """
        :return: Whether anyone may launch it.
        """
        return bool(self._image.get("Public", False))

    @property
    def is_published(self) -> bool:
        """
        :return: Whether it's public and passed the gate.
        """
        return self.is_public and self.is_passed

    @property
    def name(self) -> str:
        """
        :return: The image name.
        """
        return self._image["Name"]

    @property
    def owner_id(self) -> str:
        """
        :return: The account that owns it.
        """
        return self._image["OwnerId"]

    @property
    def snapshot_ids(self) -> List[str]:
        """
        :return: The EBS snapshots behind it. Read them before deregistering: afterwards nothing names them.
        """
        return [
            mapping["Ebs"]["SnapshotId"]
            for mapping in self._image.get("BlockDeviceMappings", [])
            if "SnapshotId" in mapping.get("Ebs", {})
        ]

    @property
    def state(self) -> str:
        """
        :return: ``available``, ``pending`` (being created or copied), ``failed`` and so on.
        """
        return self._image["State"]

    @property
    def verdict(self) -> Optional[str]:
        """
        :return: The gate's verdict; None when the image was never gated.
        """
        return self._tags.get(VERDICT_TAG)

    # --- Public methods ---

    def age(self, now: datetime) -> timedelta:
        """
        How old the image is.

        :param now: The time to measure at, timezone-aware.
        :return: The time since it was created.
        """
        return now - self.created

    def tag(self, key: str) -> Optional[str]:
        """
        A tag's value.

        :param key: The tag.
        :return: Its value, or None when the image doesn't have it.
        """
        return self._tags.get(key)

    def tags(self) -> Dict[str, str]:
        """
        :return: All its tags; a copy.
        """
        return dict(self._tags)


class PipelineImages:
    """
    This pipeline's images of one architecture in one region.

    :param ec2_client: boto3 EC2 client in the region.
    :param architecture: The architecture, as image names carry it.
    """

    def __init__(self, ec2_client: Any, architecture: str):
        self._ec2 = ec2_client
        self._architecture = architecture
        self._name = re.compile(rf"^{re.escape(NAME_PREFIX)}-{re.escape(architecture)}-\d{{14}}$")

    # --- Public methods ---

    def all(self, extra_filters: Optional[List[Dict[str, Any]]] = None) -> List[PipelineImage]:
        """
        The images, newest first.

        :param extra_filters: More ``DescribeImages`` filters, to narrow the list.
        :return: The images.
        :raises botocore.exceptions.ClientError: When EC2 refuses.
        :raises botocore.exceptions.BotoCoreError: When the call doesn't reach EC2.
        """
        filters = [
            {"Name": "name", "Values": [f"{NAME_PREFIX}-{self._architecture}-*"]},
            {"Name": "tag:created_by", "Values": [CREATED_BY]},
            *(extra_filters or []),
        ]
        images: List[PipelineImage] = []
        for page in self._ec2.get_paginator("describe_images").paginate(Owners=["self"], Filters=filters):
            images.extend(PipelineImage(image) for image in page["Images"] if self.is_pipeline_name(image["Name"]))
        return sorted(images, key=lambda image: image.created, reverse=True)

    def is_pipeline_name(self, name: str) -> bool:
        """
        Whether a name is one this pipeline gives its images of this architecture.

        :param name: The name.
        :return: True for ``infrahouse-al2023-ecs-<architecture>-<YYYYMMDDHHMMSS>``.
        """
        return bool(self._name.match(name))

    def newest_published(self) -> Optional[PipelineImage]:
        """
        The newest image that is public and passed the gate.

        :return: It, or None when there is none.
        :raises botocore.exceptions.ClientError: When EC2 refuses.
        :raises botocore.exceptions.BotoCoreError: When the call doesn't reach EC2.
        """
        published = self.all(
            [{"Name": "is-public", "Values": ["true"]}, {"Name": f"tag:{VERDICT_TAG}", "Values": [VERDICT_PASSED]}]
        )
        # The filters narrow the request; the check is here, so the answer doesn't rest on them alone.
        published = [image for image in published if image.is_published]
        return published[0] if published else None
