"""
Tests for al2023_ecs.publish: copy an image that passed the gate to the other regions, make it public, and
advertise it in each region's "latest" parameter.

Publishing starts only from an image of this run's build that passed the gate. Whatever fails, and wherever, no
region's "latest" ever names an image that isn't public, passed and available there; and the build region's
image goes public last, so a run that fails partway leaves nothing new published there, and the next run builds
and tries again.
"""

import logging
from datetime import timedelta
from typing import Dict, Optional

import pytest
from botocore.exceptions import ClientError

from al2023_ecs.publish import ImagePublisher, LatestImage, PublishError, PublishRegions
from tests.fake_aws import (
    ALL_REGIONS,
    BUILD_REGION,
    COPY_REGIONS,
    CREATED_BY,
    LATEST,
    OTHER_ACCOUNT,
    FakeAWS,
    FakeClock,
    client_error,
)

BUILD_ID = "47700000000-1"
NAME = "infrahouse-al2023-ecs-x86_64-20261206180000"
OLD_NAME = "infrahouse-al2023-ecs-x86_64-20261201000000"
SOURCE_TAGS = {
    "Name": NAME,
    "created_by": CREATED_BY,
    "build_id": BUILD_ID,
    "architecture": "x86_64",
    "base_image_id": "ami-0b0b0b0b0b0b0b0b0",
    "base_image_name": "al2023-ami-ecs-hvm-2023.0.20261119-kernel-6.1-x86_64",
    "al2023_release": "2023.12.20261204",
    "kernel_version": "6.1.192-240.417.amzn2023.x86_64",
    "gate_verdict": "passed",
}


def _world(latest_value: str = "old") -> FakeAWS:
    """
    The build's image in the build region, and in every region an older published image that "latest" names.

    :param latest_value: ``old`` for the older image, or the literal value of the parameter, such as ``none``.
    """
    aws = FakeAWS()
    for region in ALL_REGIONS:
        old = aws.add_image(
            region,
            name=OLD_NAME,
            age=timedelta(days=5),
            public=True,
            tags={**SOURCE_TAGS, "Name": OLD_NAME, "build_id": "47600000000-1"},
        )
        aws.parameters[region][LATEST] = old if latest_value == "old" else latest_value
    aws.add_image(BUILD_REGION, name=NAME, age=timedelta(minutes=20), tags=dict(SOURCE_TAGS))
    return aws


def _source(aws: FakeAWS) -> str:
    (image_id,) = [image_id for image_id, image in aws.images[BUILD_REGION].items() if image["Name"] == NAME]
    return image_id


def _publisher(aws: FakeAWS, image_id: Optional[str] = None, build_id: str = BUILD_ID) -> ImagePublisher:
    return ImagePublisher(
        client_factory=aws.client,
        regions=PublishRegions(BUILD_REGION, COPY_REGIONS),
        architecture="x86_64",
        image_id=image_id or _source(aws),
        build_id=build_id,
        clock=aws.clock.now,
        sleep=aws.clock.sleep,
    )


def assert_latest_is_sound(aws: FakeAWS) -> None:
    """No region's "latest" names an image that isn't public, passed and available there."""
    for region in ALL_REGIONS:
        value = aws.latest(region)
        if value in (None, "none"):
            continue
        assert value in aws.images[region], f"{region}: latest names {value}, which isn't there"
        image = aws.image(region, value)
        assert image["State"] == "available", f"{region}: latest names {value}, {image['State']}"
        assert aws.is_public(region, value), f"{region}: latest names {value}, which isn't public"
        assert image["Tags"].get("gate_verdict") == "passed", f"{region}: latest names {value}, not passed"


def _old_latest(aws: FakeAWS) -> Dict[str, str]:
    return {region: aws.latest(region) for region in ALL_REGIONS}


def _new_images(aws: FakeAWS) -> Dict[str, str]:
    """The images named NAME in each region: the source and its copies."""
    return {
        region: image_id
        for region in ALL_REGIONS
        for image_id, image in aws.images[region].items()
        if image["Name"] == NAME
    }


def _nothing_new_is_public(aws: FakeAWS) -> None:
    for region, image_id in _new_images(aws).items():
        assert not aws.is_public(region, image_id), f"{region}: {image_id} is public"


# --- The happy path ---


def test_publish_everywhere(caplog):
    """Copies in each copy region; public and in "latest" in all four, each region with its own image."""
    aws = _world()
    source = _source(aws)
    with caplog.at_level(logging.INFO):
        published = _publisher(aws).run()

    assert set(published) == set(ALL_REGIONS)
    assert published[BUILD_REGION] == source
    for region in ALL_REGIONS:
        image_id = published[region]
        assert image_id in aws.images[region]
        assert aws.is_public(region, image_id)
        assert aws.latest(region) == image_id
    assert len(set(published.values())) == 4
    assert_latest_is_sound(aws)
    # The copy times are in the log, to size the bounds from.
    for region in COPY_REGIONS:
        assert f"{region}" in caplog.text
    assert "available after" in caplog.text


def test_copies_carry_tags_from_creation():
    """Each copy is tagged created_by on the image and its snapshots by CopyImage itself, and takes the source's
    tags on the image; the source's name and description are kept."""
    aws = _world()
    published = _publisher(aws).run()
    assert [call["Region"] for call in aws.copy_calls] == COPY_REGIONS
    tokens = set()
    for call in aws.copy_calls:
        assert call["SourceRegion"] == BUILD_REGION
        assert call["SourceImageId"] == published[BUILD_REGION]
        assert call["Name"] == NAME
        assert call["Description"] == f"{NAME} description"
        assert call["CopyImageTags"] is True
        assert "Encrypted" not in call and "KmsKeyId" not in call
        specifications = {spec["ResourceType"]: spec["Tags"] for spec in call["TagSpecifications"]}
        assert specifications == {
            "image": [{"Key": "created_by", "Value": CREATED_BY}],
            "snapshot": [{"Key": "created_by", "Value": CREATED_BY}],
        }
        tokens.add(call["ClientToken"])
    assert len(tokens) == len(COPY_REGIONS)
    for region in COPY_REGIONS:
        copy = aws.image(region, published[region])
        assert copy["Tags"] == SOURCE_TAGS
        (mapping,) = copy["BlockDeviceMappings"]
        assert aws.snapshots[region][mapping["Ebs"]["SnapshotId"]]["Tags"] == {"created_by": CREATED_BY}


def test_order_build_region_last():
    """All copies are available before anything goes public; each region goes public before its "latest" names
    the image; the build region goes public after every copy region, and its "latest" is the last change."""
    aws = _world()
    published = _publisher(aws).run()
    events = aws.events
    copies = [index for index, event in enumerate(events) if event[1] == "copy"]
    publics = [index for index, event in enumerate(events) if event[1] == "public"]
    assert len(copies) == 3 and len(publics) == 4
    assert max(copies) < min(publics)
    for region in ALL_REGIONS:
        assert events.index((region, "public", published[region])) < events.index((region, "latest", published[region]))
    build_public = events.index((BUILD_REGION, "public", published[BUILD_REGION]))
    for region in COPY_REGIONS:
        assert events.index((region, "latest", published[region])) < build_public
    assert events[-1] == (BUILD_REGION, "latest", published[BUILD_REGION])


def test_first_publish_over_none():
    """Terraform creates "latest" with the value none; the first publish replaces it."""
    aws = _world(latest_value="none")
    published = _publisher(aws).run()
    for region in ALL_REGIONS:
        assert aws.latest(region) == published[region]


def test_copies_are_awaited_together():
    """Copies run at once: the wait is the slowest copy's, not their sum."""
    aws = _world()
    aws.copy_seconds.update({"us-east-1": 600, "us-east-2": 900, "us-west-2": 1200})
    _publisher(aws).run()
    assert aws.clock.now() < 1200 + 60


# --- Refusals: nothing is copied, published or advertised ---


@pytest.mark.parametrize(
    "change",
    [
        {"tags": {**SOURCE_TAGS, "gate_verdict": "failed"}},
        {"tags": {**SOURCE_TAGS, "gate_verdict": "pending"}},
        {"tags": {key: value for key, value in SOURCE_TAGS.items() if key != "gate_verdict"}},
        {"tags": {**SOURCE_TAGS, "build_id": "47600000000-1"}},
        {"tags": {key: value for key, value in SOURCE_TAGS.items() if key != "build_id"}},
        {"tags": {**SOURCE_TAGS, "created_by": "infrahouse-ubuntu-pro"}},
        {"owner": OTHER_ACCOUNT},
        {"state": "pending"},
        {"encrypted": True},
        {"name": "infrahouse-ubuntu-pro-noble-1796568658"},
        {"name": "infrahouse-al2023-ecs-arm64-20261206180000"},
    ],
    ids=[
        "gate failed",
        "gate pending",
        "never gated",
        "gated in another run",
        "no build_id",
        "not created_by",
        "other account",
        "not available",
        "encrypted",
        "other name",
        "other architecture",
    ],
)
def test_refused_images(change):
    """Only an image of this run's build, which passed the gate, is published: anything else is refused at once."""
    aws = _world()
    old_latest = _old_latest(aws)
    arguments = {"name": NAME, "age": timedelta(minutes=20), "tags": dict(SOURCE_TAGS), **change}
    image_id = aws.add_image(BUILD_REGION, **arguments)
    events_before = list(aws.events)
    with pytest.raises(PublishError):
        _publisher(aws, image_id=image_id).run()
    assert not aws.copy_calls
    assert aws.events == events_before
    assert _old_latest(aws) == old_latest
    assert not aws.is_public(BUILD_REGION, image_id)


def test_unknown_image():
    """An image EC2 doesn't know is refused."""
    aws = _world()
    with pytest.raises(PublishError):
        _publisher(aws, image_id="ami-0fffffffffffffff0").run()
    assert not aws.copy_calls


def test_image_gated_in_another_run():
    """The image passed the gate, but in another run: this run's build ID doesn't match, so nothing happens."""
    aws = _world()
    with pytest.raises(PublishError, match="build"):
        _publisher(aws, build_id="47700000001-1").run()
    assert not aws.copy_calls


# --- Failures partway ---


def _fails_cleanly(aws: FakeAWS, error: type = Exception) -> None:
    old_latest = _old_latest(aws)
    with pytest.raises(error):
        _publisher(aws).run()
    assert_latest_is_sound(aws)
    # The build region's image never went public, so the next run doesn't see it published, and builds again.
    assert not aws.is_public(BUILD_REGION, _source(aws))
    assert aws.latest(BUILD_REGION) == old_latest[BUILD_REGION]


@pytest.mark.parametrize("region", COPY_REGIONS)
def test_copy_refused(region):
    """CopyImage fails in a region: nothing goes public anywhere, and no "latest" changes."""
    aws = _world()
    old_latest = _old_latest(aws)
    aws.fail(region, "copy_image")
    _fails_cleanly(aws, ClientError)
    _nothing_new_is_public(aws)
    assert _old_latest(aws) == old_latest


@pytest.mark.parametrize("region", COPY_REGIONS)
def test_copy_fails(region):
    """A copy ends in the failed state: nothing goes public anywhere."""
    aws = _world()
    old_latest = _old_latest(aws)
    aws.copy_fails.add(region)
    with pytest.raises(PublishError, match=region):
        _publisher(aws).run()
    _nothing_new_is_public(aws)
    assert _old_latest(aws) == old_latest
    assert_latest_is_sound(aws)


def test_copy_never_available():
    """A copy that takes longer than the bound fails the run before anything goes public."""
    aws = _world()
    old_latest = _old_latest(aws)
    aws.copy_seconds["us-east-2"] = FakeClock.UNBOUNDED / 2
    with pytest.raises(PublishError, match="us-east-2"):
        _publisher(aws).run()
    assert aws.clock.now() >= ImagePublisher.COPY_TIMEOUT
    _nothing_new_is_public(aws)
    assert _old_latest(aws) == old_latest


def test_copy_without_the_source_tags():
    """A copy that didn't get the source's tags (no gate_verdict) fails the run before anything goes public."""
    aws = _world()
    aws.copy_drops_tags.add("us-west-2")
    with pytest.raises(PublishError, match="us-west-2"):
        _publisher(aws).run()
    _nothing_new_is_public(aws)


def test_describe_fails_while_waiting():
    """EC2 errors while waiting for the copies: nothing goes public."""
    aws = _world()
    aws.copy_seconds["us-east-1"] = 60

    real_sleep = aws.clock.sleep

    def sleep_then_fail(seconds):
        real_sleep(seconds)
        aws.fail("us-east-1", "describe_images")

    publisher = ImagePublisher(
        client_factory=aws.client,
        regions=PublishRegions(BUILD_REGION, COPY_REGIONS),
        architecture="x86_64",
        image_id=_source(aws),
        build_id=BUILD_ID,
        clock=aws.clock.now,
        sleep=sleep_then_fail,
    )
    with pytest.raises(ClientError):
        publisher.run()
    _nothing_new_is_public(aws)


@pytest.mark.parametrize("failing", range(len(COPY_REGIONS)))
def test_public_refused_in_a_copy_region(failing):
    """The launch permission fails in one copy region (the public-image quota, say): the regions before it are
    published and advertise the new image, the failing one and those after it keep their old "latest", and the
    build region's image stays private."""
    aws = _world()
    old_latest = _old_latest(aws)
    failing_region = COPY_REGIONS[failing]
    aws.failures[(failing_region, "modify_image_attribute")] = "ResourceLimitExceeded"
    _fails_cleanly(aws, ClientError)
    new = _new_images(aws)
    for region in COPY_REGIONS[:failing]:
        assert aws.latest(region) == new[region]
    for region in COPY_REGIONS[failing:]:
        assert aws.latest(region) == old_latest[region]
        assert not aws.is_public(region, new[region])


@pytest.mark.parametrize("failing", range(len(COPY_REGIONS)))
def test_latest_refused_in_a_copy_region(failing):
    """Writing a copy region's "latest" fails: that region's copy is public but not advertised, and the build
    region's image stays private."""
    aws = _world()
    old_latest = _old_latest(aws)
    failing_region = COPY_REGIONS[failing]
    aws.fail(failing_region, "put_parameter")
    _fails_cleanly(aws, ClientError)
    assert aws.latest(failing_region) == old_latest[failing_region]


def test_public_refused_in_the_build_region():
    """The build region's launch permission fails: its "latest" isn't touched."""
    aws = _world()
    aws.fail(BUILD_REGION, "modify_image_attribute")
    _fails_cleanly(aws, ClientError)


def test_latest_refused_in_the_build_region(caplog):
    """Writing the build region's "latest" fails after its image went public: the image is made private again,
    so the next run sees nothing new published and tries again."""
    aws = _world()
    aws.fail(BUILD_REGION, "put_parameter")
    with caplog.at_level(logging.WARNING):
        _fails_cleanly(aws, ClientError)
    source = _source(aws)
    assert (BUILD_REGION, "public", source) in aws.events
    assert aws.events[-1] == (BUILD_REGION, "private", source)
    assert "private again" in caplog.text


def test_latest_and_revocation_refused_in_the_build_region(caplog):
    """Both the build region's "latest" and the revocation fail: the run fails with the first error, the log says
    what to fix by hand, and "latest" still names the old, published image."""
    aws = _world()
    old_latest = _old_latest(aws)
    aws.fail(BUILD_REGION, "put_parameter")
    real_modify = aws.client("ec2", BUILD_REGION).modify_image_attribute
    calls = []

    class Ec2OnceThenFail:  # pylint: disable=too-few-public-methods
        """The build region's EC2: the first launch permission change works, the second fails."""

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def modify_image_attribute(self, **kwargs):
            """Fail the revocation."""
            calls.append(kwargs)
            if len(calls) > 1:
                raise client_error("InternalError", "ModifyImageAttribute")
            return real_modify(**kwargs)

    def client_factory(service, region):
        client = aws.client(service, region)
        if service == "ec2" and region == BUILD_REGION:
            return Ec2OnceThenFail(client)
        return client

    publisher = ImagePublisher(
        client_factory=client_factory,
        regions=PublishRegions(BUILD_REGION, COPY_REGIONS),
        architecture="x86_64",
        image_id=_source(aws),
        build_id=BUILD_ID,
        clock=aws.clock.now,
        sleep=aws.clock.sleep,
    )
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ClientError, match="put_parameter"):
            publisher.run()
    assert aws.latest(BUILD_REGION) == old_latest[BUILD_REGION]
    assert_latest_is_sound(aws)
    assert _source(aws) in caplog.text


# --- The regions and the "latest" parameter ---


def test_regions_from_the_build_arguments():
    """The copy regions are the build arguments' ami_regions, without the build region."""
    aws = FakeAWS()
    aws.parameters[BUILD_REGION]["/infrahouse/al2023-ecs/args"] = (
        '{"region": "us-west-1", "subnet_id": "subnet-1", "ami_regions": ["us-east-1", "us-west-1", "us-east-2", '
        '"us-west-2", "us-east-1"]}'
    )
    regions = PublishRegions.from_parameter(
        aws.client("ssm", BUILD_REGION), "/infrahouse/al2023-ecs/args", BUILD_REGION
    )
    assert regions.build_region == BUILD_REGION
    assert regions.copy_regions == COPY_REGIONS
    assert regions.all_regions == ALL_REGIONS


@pytest.mark.parametrize(
    "value, message",
    [
        ('{"region": "us-west-1", "subnet_id": "subnet-1"}', "ami_regions"),
        ('{"region": "us-west-1", "ami_regions": "us-east-1"}', "ami_regions"),
        ('{"region": "us-east-1", "ami_regions": ["us-west-2"]}', "us-east-1"),
    ],
    ids=["no ami_regions", "not a list", "another build region"],
)
def test_bad_build_arguments(value, message):
    """Without a list of copy regions, or for another build region, there's nothing to publish to."""
    aws = FakeAWS()
    aws.parameters[BUILD_REGION]["/infrahouse/al2023-ecs/args"] = value
    with pytest.raises(ValueError, match=message):
        PublishRegions.from_parameter(aws.client("ssm", BUILD_REGION), "/infrahouse/al2023-ecs/args", BUILD_REGION)


@pytest.mark.parametrize("value, expected", [(None, None), ("none", None), ("ami-0123", "ami-0123")])
def test_latest_read(value, expected):
    """A parameter that doesn't exist, or holds Terraform's "none", advertises nothing."""
    aws = FakeAWS()
    if value is not None:
        aws.parameters[BUILD_REGION][LATEST] = value
    latest = LatestImage(aws.client("ssm", BUILD_REGION), "x86_64")
    assert latest.name == LATEST
    assert latest.read() == expected


def test_latest_read_error():
    """Any other error reading the parameter is an error, never "nothing advertised"."""
    aws = FakeAWS()
    aws.failures[(BUILD_REGION, "get_parameter")] = "AccessDeniedException"
    with pytest.raises(ClientError):
        LatestImage(aws.client("ssm", BUILD_REGION), "x86_64").read()
