"""
Publishing: copy an image that passed the gate to the other regions, make it public, and advertise it.

:class:`ImagePublisher` starts only from the image this run built, in the build region, owned by the account,
tagged ``created_by`` and ``gate_verdict = passed``: what the gate passed in this same run. Then:

1. it copies the image to each copy region. CopyImage itself tags each copy ``created_by`` on the image and on its
   snapshots, so the build role may later make it public, deregister it and delete its snapshots; and it copies
   the source's other tags (``gate_verdict`` among them) onto the image;
2. it waits until every copy is available, and checks each still carries ``gate_verdict = passed``;
3. region by region, the copy regions first and the build region last, it makes the region's image public for the
   group ``all`` and then writes its ID to the region's "latest" parameter.

So no region's "latest" ever names an image that isn't public, passed and available there. And because the build
region's image goes public last, a run that fails anywhere before leaves nothing new published in the build
region: change detection sees nothing new published, and the next run builds and publishes again. If the very
last step, the build region's "latest", fails, the build region's image is made private again for the same
reason.
"""

import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from botocore.exceptions import BotoCoreError, ClientError

from al2023_ecs.build import BUILD_ID_TAG
from al2023_ecs.catalog import PipelineImage, PipelineImages
from al2023_ecs.gate import Poller
from al2023_ecs.image import CREATED_BY

LOG = logging.getLogger(__name__)

#: In each publish region, the String parameter with the ID of the image published there. aws-control-303467602807
#: creates it with the value :data:`NO_IMAGE` and ignores changes to it.
LATEST_PARAMETER = "/infrahouse/al2023-ecs/latest/{architecture}"

#: The value Terraform creates "latest" with: no image published yet.
NO_IMAGE = "none"

#: The only group an image is ever shared with: everyone.
PUBLIC_GROUP = "all"


class PublishError(RuntimeError):
    """The image isn't one to publish, or a copy didn't become available."""


class PublishRegions:
    """
    Where images are published: the build region, and the regions they're copied to.

    :param build_region: Where the image is built and gated.
    :param copy_regions: Where it's copied to; the build region and duplicates are dropped.
    """

    def __init__(self, build_region: str, copy_regions: Sequence[str]):
        self._build_region = build_region
        self._copy_regions = [region for region in dict.fromkeys(copy_regions) if region != build_region]

    # --- Public properties ---

    @property
    def all_regions(self) -> List[str]:
        """
        :return: The build region, then the copy regions.
        """
        return [self._build_region, *self._copy_regions]

    @property
    def build_region(self) -> str:
        """
        :return: Where the image is built and gated.
        """
        return self._build_region

    @property
    def copy_regions(self) -> List[str]:
        """
        :return: Where the image is copied to, in order; a copy.
        """
        return list(self._copy_regions)

    # --- Public methods ---

    @classmethod
    def from_parameter(cls, ssm_client: Any, name: str, build_region: str) -> "PublishRegions":
        """
        Read the regions from the build's arguments: ``region`` and ``ami_regions``, as ubuntu-pro's have them.

        :param ssm_client: boto3 SSM client in the build region.
        :param name: The parameter, usually ``/infrahouse/al2023-ecs/args``.
        :param build_region: The region the run builds in; the parameter's ``region`` must be it.
        :return: The regions.
        :raises ValueError: When ``ami_regions`` is missing or not a list, or ``region`` is another region. The
            message names keys, never values: the parameter holds a private key.
        """
        value = json.loads(ssm_client.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"])
        if value.get("region") != build_region:
            raise ValueError(f"{name} is for region {value.get('region')}, not the build region {build_region}")
        copy_regions = value.get("ami_regions")
        if not isinstance(copy_regions, list) or not all(isinstance(region, str) for region in copy_regions):
            raise ValueError(f"{name} has no ami_regions list: the regions to copy images to")
        return cls(build_region, copy_regions)


class LatestImage:
    """
    One region's "latest" parameter: the image published there.

    :param ssm_client: boto3 SSM client in the region.
    :param architecture: The images' architecture.
    """

    def __init__(self, ssm_client: Any, architecture: str):
        self._ssm = ssm_client
        self._name = LATEST_PARAMETER.format(architecture=architecture)

    # --- Public properties ---

    @property
    def name(self) -> str:
        """
        :return: The parameter's name.
        """
        return self._name

    # --- Public methods ---

    def read(self) -> Optional[str]:
        """
        The image the parameter names.

        :return: Its ID, or None when the parameter doesn't exist or holds :data:`NO_IMAGE`.
        :raises botocore.exceptions.ClientError: On any other error: what's advertised is then unknown.
        """
        try:
            value = self._ssm.get_parameter(Name=self._name)["Parameter"]["Value"]
        except ClientError as error:
            if error.response["Error"]["Code"] == "ParameterNotFound":
                return None
            raise
        return None if value == NO_IMAGE else value

    def write(self, image_id: str) -> None:
        """
        Advertise an image.

        :param image_id: The image, public, passed and available in the parameter's region.
        """
        self._ssm.put_parameter(Name=self._name, Value=image_id, Type="String", Overwrite=True)


class ImagePublisher:  # pylint: disable=too-many-instance-attributes
    """
    Publish one image in every region.

    :param client_factory: Makes a boto3 client: ``(service, region) -> client``.
    :param regions: The build region and the copy regions.
    :param architecture: The image's architecture.
    :param image_id: The image, in the build region.
    :param build_id: This run's build ID: the image must carry it, so only this run's build is published.
    :param clock: Seconds from an arbitrary start; :func:`time.monotonic` when None.
    :param sleep: Sleeps for the given seconds; :func:`time.sleep` when None.
    """

    #: Seconds the copies get to become available, all three together. Measured on 2026-12-06 (run 47689708223):
    #: each copy of the 30 GiB image was available 64 to 65 s after CopyImage, to every region, at once. AWS gives
    #: standard copies no completion bound, so this allows about 18 times that; a copy slower still fails the run
    #: before anything is public, and the next run builds and publishes again.
    COPY_TIMEOUT = 20 * 60

    _COPY_INTERVAL = 15

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        client_factory: Callable[[str, str], Any],
        regions: PublishRegions,
        architecture: str,
        image_id: str,
        build_id: str,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ):
        self._client = client_factory
        self._regions = regions
        self._architecture = architecture
        self._image_id = image_id
        self._build_id = build_id
        self._clock = clock or time.monotonic
        self._poller = Poller(self._clock, sleep)
        self._copy_started: Dict[str, float] = {}

    # --- Public methods ---

    def run(self) -> Dict[str, str]:
        """
        Copy, wait, make public and advertise, in that order; the build region last.

        :return: The published image's ID per region, the build region's included.
        :raises PublishError: When the image isn't this run's image that passed the gate, or a copy fails or
            doesn't become available in time. Nothing is public or advertised then.
        :raises botocore.exceptions.ClientError: When AWS refuses a step. The regions published before it stay
            published and advertised; the build region's image is never left public without its "latest".
        """
        source = self._source()
        LOG.info("Publishing %s (%s) from %s", source.image_id, source.name, self._regions.build_region)
        copies = {region: self._copy(source, region) for region in self._regions.copy_regions}
        self._wait_for(copies)
        self._check_copies(copies)

        for region in self._regions.copy_regions:
            self._publish_in(region, copies[region])
        self._publish_in_build_region(source.image_id)
        published = {self._regions.build_region: source.image_id, **copies}
        LOG.info("Published %s", ", ".join(f"{region}: {image}" for region, image in published.items()))
        return published

    # --- Private methods ---

    def _check_copies(self, copies: Dict[str, str]) -> None:
        for region, image_id in copies.items():
            copy = self._describe(region, image_id)
            if copy is None or not copy.is_passed or copy.tag("created_by") != CREATED_BY or copy.is_encrypted:
                raise PublishError(
                    f"The copy {image_id} in {region} isn't tagged created_by = {CREATED_BY} and passed, "
                    "or is encrypted: it can't be published"
                )

    def _copy(self, source: PipelineImage, region: str) -> str:
        created_by = [{"Key": "created_by", "Value": CREATED_BY}]
        response = self._client("ec2", region).copy_image(
            SourceRegion=self._regions.build_region,
            SourceImageId=source.image_id,
            Name=source.name,
            Description=source.description,
            # The source's tags on the image: gate_verdict, kernel_version, al2023_release, base_image_id...
            CopyImageTags=True,
            # created_by on the image and the snapshots from the moment they exist: the role may change, publish
            # and delete only what carries it, and can't add it afterwards.
            TagSpecifications=[
                {"ResourceType": "image", "Tags": created_by},
                {"ResourceType": "snapshot", "Tags": created_by},
            ],
            # A retried request doesn't start a second copy.
            ClientToken=f"{self._build_id}-{region}"[:64],
        )
        self._copy_started[region] = self._clock()
        LOG.info("Copying %s to %s as %s", source.image_id, region, response["ImageId"])
        return response["ImageId"]

    def _describe(self, region: str, image_id: str) -> Optional[PipelineImage]:
        try:
            images = self._client("ec2", region).describe_images(ImageIds=[image_id], Owners=["self"])["Images"]
        except ClientError as error:
            if not error.response["Error"]["Code"].startswith("InvalidAMIID"):
                raise
            return None
        return PipelineImage(images[0]) if len(images) == 1 else None

    def _make_public(self, region: str, image_id: str, public: bool) -> None:
        change = "Add" if public else "Remove"
        self._client("ec2", region).modify_image_attribute(
            ImageId=image_id, LaunchPermission={change: [{"Group": PUBLIC_GROUP}]}
        )
        LOG.info("%s: %s is %s", region, image_id, "public" if public else "private again")

    def _publish_in(self, region: str, image_id: str) -> None:
        self._make_public(region, image_id, public=True)
        LatestImage(self._client("ssm", region), self._architecture).write(image_id)
        LOG.info("%s: latest is %s", region, image_id)

    def _publish_in_build_region(self, image_id: str) -> None:
        region = self._regions.build_region
        self._make_public(region, image_id, public=True)
        latest = LatestImage(self._client("ssm", region), self._architecture)
        try:
            latest.write(image_id)
        except (BotoCoreError, ClientError) as error:
            LOG.error("%s: couldn't write %s: %s. Making %s private again", region, latest.name, error, image_id)
            try:
                self._make_public(region, image_id, public=False)
            except (BotoCoreError, ClientError) as revoke_error:
                LOG.error(
                    "%s: couldn't make %s private again either: %s. It is published, but %s doesn't name it, and "
                    "the next run won't build again: write %s to %s by hand.",
                    region,
                    image_id,
                    revoke_error,
                    latest.name,
                    image_id,
                    latest.name,
                )
            raise
        LOG.info("%s: latest is %s", region, image_id)

    def _source(self) -> PipelineImage:
        region = self._regions.build_region
        source = self._describe(region, self._image_id)
        if source is None:
            raise PublishError(f"The account owns no image {self._image_id} in {region}")
        refusal = self._refusal(source)
        if refusal:
            raise PublishError(f"Not publishing {source.image_id} ({source.name}): {refusal}")
        return source

    def _refusal(self, source: PipelineImage) -> Optional[str]:
        images = PipelineImages(self._client("ec2", self._regions.build_region), self._architecture)
        checks = [
            (
                images.is_pipeline_name(source.name),
                f"it isn't named as this pipeline names its {self._architecture} images",
            ),
            (source.tag("created_by") == CREATED_BY, f"it isn't tagged created_by = {CREATED_BY}"),
            (
                source.tag(BUILD_ID_TAG) == self._build_id,
                f"it's from build {source.tag(BUILD_ID_TAG)}, not this run's build {self._build_id}",
            ),
            (source.is_passed, f"its gate verdict is {source.verdict}, not passed"),
            (source.state == "available", f"it's {source.state}, not available"),
            (not source.is_encrypted, "its snapshot is encrypted, and an image with one can't be public"),
        ]
        return next((refusal for passes, refusal in checks if not passes), None)

    def _wait_for(self, copies: Dict[str, str]) -> None:
        waiting = dict(copies)

        def check() -> Optional[bool]:
            for region, image_id in list(waiting.items()):
                copy = self._describe(region, image_id)
                # Right after CopyImage, EC2 may not list the copy yet: that's pending too.
                state = copy.state if copy else "pending"
                if state == "available":
                    elapsed = self._clock() - self._copy_started[region]
                    LOG.info("%s: %s available after %d min %02d s", region, image_id, elapsed // 60, elapsed % 60)
                    del waiting[region]
                elif state != "pending":
                    raise PublishError(f"The copy {image_id} to {region} is {state}")
            return True if not waiting else None

        if self._poller.until(check, self.COPY_TIMEOUT, self._COPY_INTERVAL) is None:
            raise PublishError(
                f"Copies still not available after {self.COPY_TIMEOUT // 60} minutes: "
                + ", ".join(f"{image_id} in {region}" for region, image_id in waiting.items())
            )
