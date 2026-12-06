"""The AWS image a build starts from, and the name and tags of the image it registers."""

import re
from datetime import datetime, timedelta
from typing import Any, Dict

#: Value of the ``created_by`` tag on everything a build creates. The build role's permissions to change or
#: delete an instance, image or snapshot are conditioned on it, and the later slices find images by it.
CREATED_BY = "infrahouse-al2023-ecs"

#: Image names start with this, then the architecture and the build time.
NAME_PREFIX = "infrahouse-al2023-ecs"


class BaseImage:
    """
    AWS's recommended ECS-optimized Amazon Linux 2023 image: what a build starts from.

    :param image_id: The image ID.
    :param name: The image name, as EC2 reports it.
    :param architecture: The image's architecture, such as ``x86_64``.
    :raises ValueError: When *image_id* isn't an image ID, or the architecture isn't supported.
    """

    #: AWS's public SSM parameter with the recommended image, per architecture. arm64 would add
    #: ``/aws/service/ecs/optimized-ami/amazon-linux-2023/arm64/recommended/image_id`` here.
    PARAMETERS = {"x86_64": "/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id"}

    _ID_PATTERN = re.compile(r"^ami-[0-9a-f]{8,17}$")

    def __init__(self, image_id: str, name: str, architecture: str):
        if not self._ID_PATTERN.match(image_id):
            raise ValueError(f"{image_id!r} is not an image ID")
        self._check_architecture(architecture)
        self._image_id = image_id
        self._name = name
        self._architecture = architecture

    # --- Public properties ---

    @property
    def architecture(self) -> str:
        """
        :return: The image's architecture.
        """
        return self._architecture

    @property
    def image_id(self) -> str:
        """
        :return: The image ID.
        """
        return self._image_id

    @property
    def name(self) -> str:
        """
        :return: The image name.
        """
        return self._name

    # --- Public methods ---

    @classmethod
    def recommended(cls, ssm_client: Any, ec2_client: Any, architecture: str) -> "BaseImage":
        """
        Look up the image AWS currently recommends for ECS in the clients' region.

        The ID comes from AWS's SSM parameter; the name and architecture from EC2, for that same ID.

        :param ssm_client: boto3 SSM client.
        :param ec2_client: boto3 EC2 client, in the same region.
        :param architecture: The architecture to build.
        :return: The base image.
        :raises ValueError: When the architecture isn't supported, or the image is of another one.
        :raises LookupError: When EC2 doesn't know the image the parameter names.
        """
        cls._check_architecture(architecture)
        image_id = ssm_client.get_parameter(Name=cls.PARAMETERS[architecture])["Parameter"]["Value"]
        if not cls._ID_PATTERN.match(image_id):
            raise ValueError(f"{cls.PARAMETERS[architecture]} holds {image_id!r}, which is not an image ID")
        images = ec2_client.describe_images(ImageIds=[image_id])["Images"]
        if len(images) != 1:
            raise LookupError(f"EC2 returned {len(images)} images for {image_id}")
        image = images[0]
        if image["Architecture"] != architecture:
            raise ValueError(f"{image_id} is {image['Architecture']}, not {architecture}")
        return cls(image_id, image["Name"], architecture)

    # --- Private methods ---

    @classmethod
    def _check_architecture(cls, architecture: str) -> None:
        if architecture not in cls.PARAMETERS:
            raise ValueError(
                f"Architecture {architecture!r} isn't supported; supported: {', '.join(sorted(cls.PARAMETERS))}"
            )


class ImageIdentity:
    """
    The name and tags of one image this pipeline registers.

    Packer sets :attr:`tags` when it registers the image. What the provisioner applied (the release and
    the kernel) is only known after that, so :meth:`patch_tags` is added to the image afterwards.

    :param base_image: The image the build starts from.
    :param build_time: When the build started, in UTC.
    :raises ValueError: When *build_time* isn't in UTC.
    """

    _RELEASE_PATTERN = re.compile(r"^\d{4}\.\d+\.\d{8}$")
    # As uname -r prints it: 6.1.192-240.417.amzn2023.x86_64
    _KERNEL_PATTERN = re.compile(r"^\d+\.\d+\.\d+-[0-9A-Za-z_.]+$")

    def __init__(self, base_image: BaseImage, build_time: datetime):
        if build_time.tzinfo is None or build_time.utcoffset() != timedelta(0):
            raise ValueError(f"build_time must be in UTC, got {build_time.isoformat()}")
        self._base_image = base_image
        self._build_time = build_time

    # --- Public properties ---

    @property
    def name(self) -> str:
        """
        :return: ``infrahouse-al2023-ecs-<architecture>-<YYYYMMDDHHMMSS>``; sorts by build time.
        """
        return f"{NAME_PREFIX}-{self._base_image.architecture}-{self._build_time:%Y%m%d%H%M%S}"

    @property
    def tags(self) -> Dict[str, str]:
        """
        :return: The tags Packer puts on the image and its snapshot when it registers them.
        """
        return {
            "Name": self.name,
            "created_by": CREATED_BY,
            "architecture": self._base_image.architecture,
            "base_image_id": self._base_image.image_id,
            "base_image_name": self._base_image.name,
        }

    # --- Public methods ---

    @classmethod
    def patch_tags(cls, release: str, kernel: str) -> Dict[str, str]:
        """
        The tags that say what the build applied.

        :param release: The AL2023 release whose security updates the image carries.
        :param kernel: The kernel the image boots, as ``uname -r`` prints it.
        :return: ``al2023_release`` and ``kernel_version``.
        :raises ValueError: When either value isn't in its expected shape.
        """
        if not cls._RELEASE_PATTERN.match(release):
            raise ValueError(f"{release!r} is not an AL2023 release version")
        if not cls._KERNEL_PATTERN.match(kernel):
            raise ValueError(f"{kernel!r} is not a kernel version")
        return {"al2023_release": release, "kernel_version": kernel}
