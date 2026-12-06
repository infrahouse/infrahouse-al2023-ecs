"""Tests for al2023_ecs.image: the base image a build starts from, and the name and tags of what it registers."""

from datetime import datetime, timedelta, timezone

import pytest

from al2023_ecs.image import CREATED_BY, BaseImage, ImageIdentity

BASE_ID = "ami-006e53d891d958860"
BASE_NAME = "al2023-ami-ecs-hvm-2023.0.20261119-kernel-6.1-x86_64"
BUILD_TIME = datetime(2026, 12, 6, 1, 30, 5, tzinfo=timezone.utc)


class FakeSSM:  # pylint: disable=too-few-public-methods
    """SSM client holding AWS's public ECS image parameters."""

    def __init__(self, parameters):
        self.parameters = parameters
        self.requested = []

    def get_parameter(self, Name):  # pylint: disable=invalid-name
        """Return one parameter, as the SSM API shapes it."""
        self.requested.append(Name)
        return {"Parameter": {"Name": Name, "Value": self.parameters[Name]}}


class FakeEC2:  # pylint: disable=too-few-public-methods
    """EC2 client that knows a few images."""

    def __init__(self, images):
        self.images = images

    def describe_images(self, ImageIds):  # pylint: disable=invalid-name
        """Return the images asked for that exist."""
        return {"Images": [image for image in self.images if image["ImageId"] in ImageIds]}


def _recommended(image_id=BASE_ID, architecture="x86_64", images=None):
    ssm = FakeSSM({"/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id": image_id})
    if images is None:
        images = [{"ImageId": BASE_ID, "Name": BASE_NAME, "Architecture": "x86_64"}]
    return BaseImage.recommended(ssm, FakeEC2(images), architecture), ssm


def test_base_image_is_aws_recommended_ecs_image():
    """The base comes from AWS's recommended-image parameter, named as EC2 knows it."""
    base, ssm = _recommended()
    assert ssm.requested == ["/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id"]
    assert base.image_id == BASE_ID
    assert base.name == BASE_NAME
    assert base.architecture == "x86_64"


def test_base_image_refuses_an_unsupported_architecture():
    """Only x86_64 is built for now; arm64 is one more entry in BaseImage.PARAMETERS, not a silent fallback."""
    with pytest.raises(ValueError, match="arm64"):
        _recommended(architecture="arm64")


def test_base_image_refuses_a_parameter_that_is_not_an_image_id():
    """A malformed parameter value never reaches Packer as source_ami."""
    with pytest.raises(ValueError, match="not an image ID"):
        _recommended(image_id="none")


def test_base_image_refuses_an_image_ec2_does_not_know():
    """The parameter naming an image this region can't see is an error, not an empty build."""
    with pytest.raises(LookupError, match=BASE_ID):
        _recommended(images=[])


def test_base_image_refuses_an_image_of_another_architecture():
    """The parameter and the image must agree on the architecture the build was asked for."""
    with pytest.raises(ValueError, match="arm64"):
        _recommended(images=[{"ImageId": BASE_ID, "Name": BASE_NAME, "Architecture": "arm64"}])


@pytest.fixture(name="identity")
def fixture_identity() -> ImageIdentity:
    """The identity of an image built from the recommended x86_64 base."""
    return ImageIdentity(BaseImage(BASE_ID, BASE_NAME, "x86_64"), BUILD_TIME)


def test_name_carries_architecture_and_build_time(identity):
    """Names sort by build time within an architecture, and fit EC2's 128-character limit."""
    assert identity.name == "infrahouse-al2023-ecs-x86_64-20261206013005"
    assert len(identity.name) <= 128


def test_names_differ_a_second_apart():
    """Two builds a second apart get different names; EC2 refuses a duplicate name."""
    base = BaseImage(BASE_ID, BASE_NAME, "x86_64")
    assert ImageIdentity(base, BUILD_TIME).name != ImageIdentity(base, BUILD_TIME + timedelta(seconds=1)).name


def test_build_time_must_be_utc():
    """A local or naive time would make names depend on where the build ran."""
    base = BaseImage(BASE_ID, BASE_NAME, "x86_64")
    with pytest.raises(ValueError, match="UTC"):
        ImageIdentity(base, datetime(2026, 12, 6, 1, 30, 5))
    with pytest.raises(ValueError, match="UTC"):
        ImageIdentity(base, datetime(2026, 12, 6, 1, 30, 5, tzinfo=timezone(timedelta(hours=-8))))


def test_tags_let_later_slices_find_the_image_and_its_base(identity):
    """created_by finds the image and gates the build role's write permissions; base_image_id says where it came from."""
    assert identity.tags == {
        "Name": "infrahouse-al2023-ecs-x86_64-20261206013005",
        "created_by": "infrahouse-al2023-ecs",
        "architecture": "x86_64",
        "base_image_id": BASE_ID,
        "base_image_name": BASE_NAME,
    }
    assert CREATED_BY == "infrahouse-al2023-ecs"


def test_patch_tags_name_the_release_and_kernel():
    """What the provisioner applied is tagged on the image after Packer registers it."""
    assert ImageIdentity.patch_tags("2023.12.20261204", "6.1.192-240.417.amzn2023.x86_64") == {
        "al2023_release": "2023.12.20261204",
        "kernel_version": "6.1.192-240.417.amzn2023.x86_64",
    }


@pytest.mark.parametrize(
    "release, kernel",
    [
        ("", "6.1.192-240.417.amzn2023.x86_64"),
        ("latest", "6.1.192-240.417.amzn2023.x86_64"),
        ("2023.12.20261204", ""),
        ("2023.12.20261204", "6.1.192"),
        ("2023.12.20261204", "6.1.192-240.417.amzn2023.x86_64 extra"),
    ],
)
def test_patch_tags_refuse_values_the_provisioner_should_never_report(release, kernel):
    """A malformed release or kernel would make change detection and aging guess; the build stops instead."""
    with pytest.raises(ValueError):
        ImageIdentity.patch_tags(release, kernel)
