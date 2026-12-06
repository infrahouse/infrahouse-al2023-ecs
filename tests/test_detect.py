"""
Tests for al2023_ecs.detect: whether a scheduled run builds.

A run builds when forced, when no image is published yet, when AWS's recommended ECS image isn't the newest
published image's base, or when the newest AL2023 release is newer than that image's release. "Published" means
public and ``gate_verdict = passed``, in the build region: what was published, not what was last built, so a
build or a gate that failed is tried again by the next run. A value that can't be read is no signal: it never
causes a build, but it doesn't silence the triggers that could be read, and it marks the decision incomplete.
"""

import logging
from datetime import timedelta
from typing import Dict, Optional

import pytest
from botocore.exceptions import EndpointConnectionError

from al2023_ecs.detect import ChangeDetection
from al2023_ecs.patch import Release
from al2023_ecs.release import ReleaseLookupError
from tests.fake_aws import BUILD_REGION, CREATED_BY, OTHER_ACCOUNT, RECOMMENDED, FakeAWS

BASE = "ami-0b0b0b0b0b0b0b0b0"
NEW_BASE = "ami-0c0c0c0c0c0c0c0c0"
RELEASE = "2023.12.20261204"
NEW_RELEASE = "2023.12.20261211"


class FakeRepository:  # pylint: disable=too-few-public-methods
    """The latest repositories: their newest release, or an error."""

    def __init__(self, release: Optional[str] = RELEASE, error: Optional[Exception] = None):
        self._release = release
        self._error = error

    def newest(self) -> Release:
        """The newest release."""
        if self._error:
            raise self._error
        return Release(self._release)


def _tags(base: str = BASE, release: str = RELEASE, verdict: str = "passed") -> Dict[str, str]:
    return {"created_by": CREATED_BY, "base_image_id": base, "al2023_release": release, "gate_verdict": verdict}


def _aws(recommended: Optional[str] = BASE) -> FakeAWS:
    aws = FakeAWS()
    if recommended:
        aws.parameters[BUILD_REGION][RECOMMENDED] = recommended
    return aws


def _publish(aws: FakeAWS, name: str = "infrahouse-al2023-ecs-x86_64-20261206144137", **kwargs) -> str:
    age = kwargs.pop("age", timedelta(days=1))
    public = kwargs.pop("public", True)
    return aws.add_image(BUILD_REGION, name=name, age=age, public=public, tags=_tags(**kwargs))


def _decide(aws: FakeAWS, repository: Optional[FakeRepository] = None, force: bool = False):
    return ChangeDetection(
        ssm_client=aws.client("ssm", BUILD_REGION),
        ec2_client=aws.client("ec2", BUILD_REGION),
        repository=repository or FakeRepository(),
        architecture="x86_64",
        force=force,
    ).decide()


def test_nothing_new(caplog):
    """The newest published image is from AWS's recommended image and the newest release: nothing to build."""
    aws = _aws()
    image_id = _publish(aws)
    with caplog.at_level(logging.INFO):
        decision = _decide(aws)
    assert not decision.build
    assert decision.complete
    assert decision.github_output() == "build=false\ncomplete=true\n"
    # The log says why nothing is built.
    assert image_id in caplog.text
    assert BASE in caplog.text
    assert RELEASE in caplog.text
    assert "Nothing to build" in caplog.text


def test_forced(caplog):
    """A forced run builds even with nothing new."""
    aws = _aws()
    _publish(aws)
    with caplog.at_level(logging.INFO):
        decision = _decide(aws, force=True)
    assert decision.build
    assert decision.complete
    assert "forced" in caplog.text


def test_recommended_image_changed(caplog):
    """AWS recommends another ECS image than the published one's base: build."""
    aws = _aws(recommended=NEW_BASE)
    _publish(aws)
    with caplog.at_level(logging.INFO):
        decision = _decide(aws)
    assert decision.build
    assert decision.github_output() == "build=true\ncomplete=true\n"
    assert NEW_BASE in caplog.text and BASE in caplog.text


def test_newer_release(caplog):
    """A newer AL2023 release than the published image's: build."""
    aws = _aws()
    _publish(aws)
    with caplog.at_level(logging.INFO):
        decision = _decide(aws, FakeRepository(NEW_RELEASE))
    assert decision.build
    assert NEW_RELEASE in caplog.text and RELEASE in caplog.text


def test_both_triggers(caplog):
    """Both triggers are reported."""
    aws = _aws(recommended=NEW_BASE)
    _publish(aws)
    with caplog.at_level(logging.INFO):
        decision = _decide(aws, FakeRepository(NEW_RELEASE))
    assert decision.build
    assert len(decision.reasons) == 2


def test_no_published_image(caplog):
    """With no image published yet, build."""
    aws = _aws()
    with caplog.at_level(logging.INFO):
        decision = _decide(aws)
    assert decision.build
    assert decision.complete
    assert "No image is published" in caplog.text


@pytest.mark.parametrize(
    "image",
    [
        {"public": False},
        {"verdict": "failed"},
        {"verdict": "pending"},
    ],
    ids=["private, passed", "public, failed", "public, pending"],
)
def test_only_public_and_passed_is_published(image):
    """An image that is private, or didn't pass the gate, isn't published: with nothing else, build."""
    aws = _aws()
    _publish(aws, **image)
    assert _decide(aws).build


def test_never_gated_is_not_published():
    """A public image without a verdict, from before the gate, isn't published."""
    aws = _aws()
    aws.add_image(
        BUILD_REGION,
        name="infrahouse-al2023-ecs-x86_64-20261206040254",
        age=timedelta(days=1),
        public=True,
        tags={"created_by": CREATED_BY, "base_image_id": BASE, "al2023_release": RELEASE},
    )
    assert _decide(aws).build


def test_newest_published_image_decides():
    """An older published image from the current base doesn't hide that the newest one is from an older base."""
    aws = _aws(recommended=NEW_BASE)
    _publish(aws, name="infrahouse-al2023-ecs-x86_64-20261201000000", age=timedelta(days=5), base=NEW_BASE)
    _publish(aws, name="infrahouse-al2023-ecs-x86_64-20261206000000", age=timedelta(days=1), base=BASE)
    assert _decide(aws).build


def test_newest_build_that_failed_is_tried_again():
    """A newer build whose gate failed doesn't count: the published image is still from the old base."""
    aws = _aws(recommended=NEW_BASE)
    _publish(aws, name="infrahouse-al2023-ecs-x86_64-20261201000000", age=timedelta(days=5), base=BASE)
    _publish(
        aws, name="infrahouse-al2023-ecs-x86_64-20261206000000", age=timedelta(hours=6), base=NEW_BASE, verdict="failed"
    )
    assert _decide(aws).build


@pytest.mark.parametrize(
    "image",
    [
        {"name": "infrahouse-ubuntu-pro-noble-1796568658", "tags": _tags(base=NEW_BASE)},
        {"name": "infrahouse-al2023-ecs-x86_64-20261206000000", "tags": {**_tags(base=NEW_BASE), "created_by": "x"}},
        {"name": "infrahouse-al2023-ecs-x86_64-20261206000000", "tags": _tags(base=NEW_BASE), "owner": OTHER_ACCOUNT},
        {"name": "infrahouse-al2023-ecs-arm64-20261206000000", "tags": _tags(base=NEW_BASE)},
        {"name": "infrahouse-al2023-ecs-x86_64-20261206000000-copy", "tags": _tags(base=NEW_BASE)},
    ],
    ids=["ubuntu-pro", "not created_by", "other account", "other architecture", "other name"],
)
def test_only_this_pipelines_images(image):
    """Images that aren't this pipeline's own, of this architecture, aren't what's published."""
    aws = _aws(recommended=NEW_BASE)
    _publish(aws, name="infrahouse-al2023-ecs-x86_64-20261201000000", age=timedelta(days=5), base=BASE)
    aws.add_image(BUILD_REGION, age=timedelta(hours=1), public=True, **image)
    assert _decide(aws).build


def test_recommended_image_unreadable(caplog):
    """AWS's parameter can't be read: no signal from that trigger, so no build, and the decision is incomplete."""
    aws = _aws(recommended=None)
    _publish(aws)
    with caplog.at_level(logging.WARNING):
        decision = _decide(aws)
    assert not decision.build
    assert not decision.complete
    assert decision.github_output() == "build=false\ncomplete=false\n"
    assert RECOMMENDED in caplog.text


def test_recommended_image_not_an_image_id():
    """A parameter value that isn't an image ID is no signal."""
    aws = _aws(recommended="none")
    _publish(aws)
    decision = _decide(aws)
    assert not decision.build
    assert not decision.complete


def test_release_unreadable(caplog):
    """The repositories can't be read: no signal from that trigger."""
    aws = _aws()
    _publish(aws)
    with caplog.at_level(logging.WARNING):
        decision = _decide(aws, FakeRepository(error=ReleaseLookupError("mirror list: HTTP 503")))
    assert not decision.build
    assert not decision.complete
    assert "HTTP 503" in caplog.text


def test_published_images_unreadable(caplog):
    """What's published can't be read: nothing to compare with, so no build."""
    aws = _aws(recommended=NEW_BASE)
    _publish(aws)
    aws.fail(BUILD_REGION, "describe_images")
    with caplog.at_level(logging.WARNING):
        decision = _decide(aws, FakeRepository(NEW_RELEASE))
    assert not decision.build
    assert not decision.complete
    assert "published" in caplog.text


def test_published_images_unreachable():
    """A call that never reached AWS is no signal either."""

    class Unreachable:  # pylint: disable=too-few-public-methods
        """An EC2 client with no connection."""

        def get_paginator(self, name):
            """Every call fails before reaching AWS."""
            raise EndpointConnectionError(endpoint_url=f"https://ec2.{BUILD_REGION}.amazonaws.com/{name}")

    aws = _aws(recommended=NEW_BASE)
    decision = ChangeDetection(
        ssm_client=aws.client("ssm", BUILD_REGION),
        ec2_client=Unreachable(),
        repository=FakeRepository(NEW_RELEASE),
        architecture="x86_64",
        force=False,
    ).decide()
    assert not decision.build
    assert not decision.complete


def test_published_images_unreadable_but_forced():
    """Forcing builds whatever couldn't be read."""
    aws = _aws(recommended=None)
    aws.fail(BUILD_REGION, "describe_images")
    decision = _decide(aws, FakeRepository(error=ReleaseLookupError("down")), force=True)
    assert decision.build
    assert not decision.complete


def test_unreadable_value_does_not_silence_the_other_trigger():
    """The recommended image can't be read, but the release moved: build, and say the decision is incomplete."""
    aws = _aws(recommended=None)
    _publish(aws)
    decision = _decide(aws, FakeRepository(NEW_RELEASE))
    assert decision.build
    assert not decision.complete


def test_no_published_image_and_unreadable_values():
    """With nothing published, build, even when the upstream values can't be read."""
    aws = _aws(recommended=None)
    decision = _decide(aws, FakeRepository(error=ReleaseLookupError("down")))
    assert decision.build
    assert not decision.complete


def test_older_release_than_published_is_no_signal(caplog):
    """A newest release older than the published image's is a stale answer, not a reason to build."""
    aws = _aws()
    _publish(aws)
    with caplog.at_level(logging.WARNING):
        decision = _decide(aws, FakeRepository("2023.12.20261127"))
    assert not decision.build
    assert not decision.complete
    assert "2023.12.20261127" in caplog.text


@pytest.mark.parametrize(
    "tags",
    [
        {"created_by": CREATED_BY, "gate_verdict": "passed", "al2023_release": RELEASE},
        {"created_by": CREATED_BY, "gate_verdict": "passed", "base_image_id": BASE},
        {"created_by": CREATED_BY, "gate_verdict": "passed", "base_image_id": BASE, "al2023_release": "2023"},
    ],
    ids=["no base_image_id", "no al2023_release", "bad al2023_release"],
)
@pytest.mark.parametrize("other_trigger_moved", [False, True], ids=["other unchanged", "other moved"])
def test_published_image_without_a_tag(tags, other_trigger_moved):
    """A tag the published image lacks, or that isn't readable, is no signal; the other trigger still decides."""
    base_readable = "base_image_id" in tags
    # Move the trigger that can be read, or neither.
    recommended = NEW_BASE if (other_trigger_moved and base_readable) else BASE
    release = NEW_RELEASE if (other_trigger_moved and not base_readable) else RELEASE
    aws = _aws(recommended=recommended)
    aws.add_image(
        BUILD_REGION, name="infrahouse-al2023-ecs-x86_64-20261206144137", age=timedelta(days=1), public=True, tags=tags
    )
    decision = _decide(aws, FakeRepository(release))
    assert not decision.complete
    assert decision.build == other_trigger_moved
