"""
Tests for al2023_ecs.retention: age-based retention of this pipeline's images, in each region on its own.

By age, never by count. A published image stops being public PUBLIC_DAYS after a newer one was published in
its region, so a launch template that names it keeps launching for that long after it's replaced; it's
deregistered with its snapshots once it's private and DELETE_DAYS old. An image that was never published (its gate
failed, it's pending, it was never gated, or it's a copy a failed run left private) is deleted after
NEVER_PUBLISHED_DAYS. In each region the newest published image and the one "latest" names are never touched.
Every snapshot is checked before an image is deregistered. Only this pipeline's images are touched: owned by the
account, tagged created_by and named as the pipeline names them. A region that fails doesn't stop the others; the
run reports it at the end.
"""

import logging
from datetime import timedelta
from typing import Dict, List, Optional

import pytest

from al2023_ecs.publish import PublishRegions
from al2023_ecs.retention import (
    DELETE_DAYS,
    NEVER_PUBLISHED_DAYS,
    PUBLIC_DAYS,
    PUBLIC_IMAGE_QUOTA,
    QUOTA_HEADROOM,
    Retention,
    RetentionError,
)
from tests.fake_aws import (
    ALL_REGIONS,
    BUILD_REGION,
    COPY_REGIONS,
    CREATED_BY,
    LATEST,
    NOW,
    OTHER_ACCOUNT,
    FakeAWS,
)

PASSED = {"created_by": CREATED_BY, "gate_verdict": "passed"}


def _name(days: float) -> str:
    """A pipeline image name for a build *days* before NOW."""
    return f"infrahouse-al2023-ecs-x86_64-{(NOW - timedelta(days=days)):%Y%m%d%H%M%S}"


def _image(  # pylint: disable=too-many-arguments
    aws: FakeAWS,
    days: float,
    *,
    region: str = BUILD_REGION,
    public: bool = False,
    verdict: Optional[str] = "passed",
    name: Optional[str] = None,
    tags: Optional[Dict[str, str]] = None,
    **kwargs,
) -> str:
    if tags is None:
        tags = {"created_by": CREATED_BY}
        if verdict is not None:
            tags["gate_verdict"] = verdict
    return aws.add_image(region, name=name or _name(days), age=timedelta(days=days), public=public, tags=tags, **kwargs)


#: How long ago a newest image was published, for tests where older images were replaced long enough ago to go.
LONG_AGO = PUBLIC_DAYS + 0.5


def _newest(aws: FakeAWS, region: str = BUILD_REGION, latest: bool = True, days: float = 1) -> str:
    """The newest published image, *days* old, and with *latest* what the region's "latest" names."""
    image_id = _image(aws, days, region=region, public=True)
    if latest:
        aws.parameters[region][LATEST] = image_id
    return image_id


def _retention(aws: FakeAWS, dry_run: bool = False, regions: Optional[List[str]] = None) -> Retention:
    regions = regions or ALL_REGIONS
    return Retention(
        client_factory=aws.client,
        regions=PublishRegions(regions[0], regions[1:]),
        architecture="x86_64",
        now=NOW,
        dry_run=dry_run,
    )


def _snapshot(aws: FakeAWS, region: str, image_id: str) -> str:
    return aws.image(region, image_id)["BlockDeviceMappings"][0]["Ebs"]["SnapshotId"]


def _messages(caplog, *words: str) -> List[str]:
    """Log messages that contain every word."""
    return [record.getMessage() for record in caplog.records if all(word in record.getMessage() for word in words)]


# --- The stages ---


def test_public_image_unpublished_public_days_after_replacement():
    """A published image replaced more than PUBLIC_DAYS ago stops being public, and stays registered with its
    snapshot."""
    aws = FakeAWS()
    _newest(aws, days=LONG_AGO)
    old = _image(aws, PUBLIC_DAYS + 1, public=True)
    snapshot = _snapshot(aws, BUILD_REGION, old)
    _retention(aws).run()
    assert not aws.is_public(BUILD_REGION, old)
    assert old in aws.images[BUILD_REGION]
    assert snapshot in aws.snapshots[BUILD_REGION]
    assert aws.events == [(BUILD_REGION, "private", old)]


def test_public_image_kept_before_public_days():
    """A published image younger than PUBLIC_DAYS stays public."""
    aws = FakeAWS()
    _newest(aws)
    young = _image(aws, PUBLIC_DAYS - 1, public=True)
    _retention(aws).run()
    assert aws.is_public(BUILD_REGION, young)
    assert not aws.events


@pytest.mark.parametrize("days", [PUBLIC_DAYS + 30, DELETE_DAYS + 30], ids=["past PUBLIC_DAYS", "past DELETE_DAYS"])
def test_old_image_replaced_recently_stays_public(days):
    """An image that was the newest for a long time stays public for PUBLIC_DAYS after it's replaced, however old
    it is: a launch template that names it keeps launching until its owner applies again."""
    aws = FakeAWS()
    _newest(aws, days=1)
    old = _image(aws, days, public=True)
    _retention(aws).run()
    assert aws.is_public(BUILD_REGION, old)
    assert old in aws.images[BUILD_REGION]
    assert not aws.events


def test_each_image_counts_from_its_own_replacement(caplog):
    """Each image's PUBLIC_DAYS start when the next newer published image was published, not the newest."""
    aws = FakeAWS()
    _newest(aws, days=1)
    replaced_recently = _image(aws, PUBLIC_DAYS - 1, public=True)  # replaced a day ago
    replaced_before = _image(aws, PUBLIC_DAYS + 20, public=True)  # replaced PUBLIC_DAYS - 1 days ago
    replaced_long_ago = _image(aws, PUBLIC_DAYS + 30, public=True)  # replaced PUBLIC_DAYS + 20 days ago
    with caplog.at_level(logging.INFO):
        _retention(aws).run()
    assert aws.is_public(BUILD_REGION, replaced_recently)
    assert aws.is_public(BUILD_REGION, replaced_before)
    assert not aws.is_public(BUILD_REGION, replaced_long_ago)
    assert aws.events == [(BUILD_REGION, "private", replaced_long_ago)]
    assert _messages(caplog, "kept", replaced_before, f"replaced {PUBLIC_DAYS - 1} days ago")
    assert _messages(caplog, "unpublished", replaced_long_ago, f"replaced {PUBLIC_DAYS + 20} days ago")


@pytest.mark.parametrize(
    "newer",
    [
        {"verdict": "failed"},
        {"verdict": "pending"},
        {"verdict": None},
        {"verdict": "passed"},
        {"verdict": "failed", "public": True},
    ],
    ids=["gate failed", "gate pending", "never gated", "passed, but private", "public, but gate failed"],
)
def test_only_a_published_image_replaces(newer):
    """A newer image that isn't published (public and passed) replaces nothing: the time counts from the next
    published one. The newer image here is older than PUBLIC_DAYS, so the old one's time would be up if it counted."""
    aws = FakeAWS()
    _newest(aws, days=1)
    _image(aws, PUBLIC_DAYS + 1, **newer)
    old = _image(aws, PUBLIC_DAYS + 30, public=True)
    _retention(aws).run()
    assert aws.is_public(BUILD_REGION, old)


def test_replacement_is_per_region():
    """An image is replaced by what's published in its own region, not by a newer image in another."""
    aws = FakeAWS()
    _newest(aws, BUILD_REGION, days=1)
    _newest(aws, "us-east-1", days=LONG_AGO)
    old_west = _image(aws, PUBLIC_DAYS + 1, public=True)
    old_east = _image(aws, PUBLIC_DAYS + 1, region="us-east-1", public=True)
    _retention(aws).run()
    assert aws.is_public(BUILD_REGION, old_west)
    assert not aws.is_public("us-east-1", old_east)


def test_unpublished_image_kept_until_delete_days():
    """An image that was published and no longer is stays registered until DELETE_DAYS: rollback depth."""
    aws = FakeAWS()
    _newest(aws)
    kept = [_image(aws, days) for days in (PUBLIC_DAYS + 1, DELETE_DAYS - 1)]
    _retention(aws).run()
    for image_id in kept:
        assert image_id in aws.images[BUILD_REGION]
    assert not aws.events


def test_deleted_after_delete_days():
    """After DELETE_DAYS the image is deregistered, then its snapshot is deleted."""
    aws = FakeAWS()
    _newest(aws)
    old = _image(aws, DELETE_DAYS + 1)
    snapshot = _snapshot(aws, BUILD_REGION, old)
    _retention(aws).run()
    assert old not in aws.images[BUILD_REGION]
    assert snapshot not in aws.snapshots[BUILD_REGION]
    assert aws.events == [(BUILD_REGION, "deregister", old), (BUILD_REGION, "delete_snapshot", snapshot)]


def test_public_image_past_delete_days():
    """A public image past DELETE_DAYS, replaced more than PUBLIC_DAYS ago, stops being public before it's
    deregistered: a deregistered public image a Recycle Bin kept would still count against the quota."""
    aws = FakeAWS()
    _newest(aws, days=LONG_AGO)
    old = _image(aws, DELETE_DAYS + 1, public=True)
    snapshot = _snapshot(aws, BUILD_REGION, old)
    _retention(aws).run()
    assert aws.events == [
        (BUILD_REGION, "private", old),
        (BUILD_REGION, "deregister", old),
        (BUILD_REGION, "delete_snapshot", snapshot),
    ]


def test_every_region():
    """Retention runs in all four regions, each with its own images."""
    aws = FakeAWS()
    old = {}
    for region in ALL_REGIONS:
        _newest(aws, region)
        old[region] = _image(aws, DELETE_DAYS + 1, region=region)
    _retention(aws).run()
    for region in ALL_REGIONS:
        assert old[region] not in aws.images[region]


def test_never_by_count():
    """Many young published images are all kept: retention never counts."""
    aws = FakeAWS()
    _newest(aws)
    # 30 images, all replaced less than PUBLIC_DAYS ago: more than the quota, and none of them due.
    young = [_image(aws, index * (PUBLIC_DAYS - 1) / 30, public=True) for index in range(30)]
    _retention(aws).run()
    for image_id in young:
        assert aws.is_public(BUILD_REGION, image_id)
    assert not aws.events


# --- The exemptions ---


def test_newest_published_is_exempt():
    """The newest published image is kept public at any age, even with "latest" naming nothing."""
    aws = FakeAWS()
    only = _image(aws, DELETE_DAYS + 10, public=True)
    aws.parameters[BUILD_REGION][LATEST] = "none"
    _retention(aws).run()
    assert aws.is_public(BUILD_REGION, only)
    assert not aws.events


def test_newest_published_is_exempt_when_newer_builds_failed():
    """Newer images that never passed don't take the exemption: the newest published one keeps it."""
    aws = FakeAWS()
    published = _image(aws, DELETE_DAYS + 10, public=True)
    failed = _image(aws, NEVER_PUBLISHED_DAYS + 1, verdict="failed")
    _retention(aws).run()
    assert aws.is_public(BUILD_REGION, published)
    assert failed not in aws.images[BUILD_REGION]


def test_latest_is_exempt():
    """The image "latest" names is kept, public, at any age, even when a newer one was published more than
    PUBLIC_DAYS ago: without the exemption it would be unpublished and, at this age, deleted."""
    aws = FakeAWS()
    _newest(aws, latest=False, days=LONG_AGO)
    advertised = _image(aws, DELETE_DAYS + 10, public=True)
    aws.parameters[BUILD_REGION][LATEST] = advertised
    _retention(aws).run()
    assert aws.is_public(BUILD_REGION, advertised)
    assert not aws.events


def test_exemptions_are_per_region():
    """An image exempt in one region exempts nothing in another."""
    aws = FakeAWS()
    _newest(aws, BUILD_REGION)
    _newest(aws, "us-east-1", latest=False, days=LONG_AGO)
    old_east = _image(aws, DELETE_DAYS + 1, region="us-east-1", public=True)
    # "latest" in the build region names an image ID that, in us-east-1, is a different image.
    aws.parameters["us-east-1"][LATEST] = aws.latest(BUILD_REGION)
    _retention(aws).run()
    assert old_east not in aws.images["us-east-1"]


def test_latest_parameter_missing():
    """A region without a "latest" parameter advertises nothing; the newest published image is still exempt."""
    aws = FakeAWS()
    newest = _image(aws, PUBLIC_DAYS + 1, region="us-east-2", public=True)
    older = _image(aws, PUBLIC_DAYS + 2, region="us-east-2", public=True)
    _retention(aws).run()
    assert aws.is_public("us-east-2", newest)
    assert not aws.is_public("us-east-2", older)


# --- Images that were never published ---


@pytest.mark.parametrize(
    "image",
    [
        {"verdict": "failed"},
        {"verdict": "pending"},
        {"verdict": None},
        {"verdict": "passed"},
        {"verdict": "passed", "region": "us-west-2"},
    ],
    ids=["gate failed", "gate pending", "never gated", "passed, never public", "copy left private"],
)
def test_never_published_deleted_after_their_days(image):
    """An image that was never published is deleted after NEVER_PUBLISHED_DAYS, and kept before."""
    aws = FakeAWS()
    region = image.get("region", BUILD_REGION)
    _newest(aws, region)
    old = _image(aws, NEVER_PUBLISHED_DAYS + 1, **image)
    young = _image(aws, NEVER_PUBLISHED_DAYS - 1, **image)
    snapshot = _snapshot(aws, region, old)
    _retention(aws).run()
    assert old not in aws.images[region]
    assert snapshot not in aws.snapshots[region]
    assert young in aws.images[region]


def test_never_published_days_shorter_than_public_days():
    """A private image that passed and is younger than PUBLIC_DAYS can't have been unpublished by retention, so it
    was never published, and is deleted; one older than that is taken to have been published, and kept until
    DELETE_DAYS. NEVER_PUBLISHED_DAYS is shorter than PUBLIC_DAYS, so the first is deleted before it's old enough to
    pass for the second."""
    assert NEVER_PUBLISHED_DAYS < PUBLIC_DAYS < DELETE_DAYS
    aws = FakeAWS()
    _newest(aws)
    never_published = _image(aws, PUBLIC_DAYS - 1)
    unpublished = _image(aws, PUBLIC_DAYS + 1)
    _retention(aws).run()
    assert never_published not in aws.images[BUILD_REGION]
    assert unpublished in aws.images[BUILD_REGION]


def test_failed_image_at_any_age_past_its_days():
    """An image that failed the gate is deleted however old it is, never kept for rollback."""
    aws = FakeAWS()
    _newest(aws)
    failed = _image(aws, PUBLIC_DAYS + 5, verdict="failed")
    _retention(aws).run()
    assert failed not in aws.images[BUILD_REGION]


def test_pending_state_is_left_alone():
    """An image still being created or copied isn't touched, whatever its age."""
    aws = FakeAWS()
    _newest(aws)
    pending = _image(aws, DELETE_DAYS + 1, state="pending")
    _retention(aws).run()
    assert pending in aws.images[BUILD_REGION]


def test_failed_copy_is_deleted():
    """A copy that ended in the failed state is deregistered once it's old enough."""
    aws = FakeAWS()
    _newest(aws, "us-east-1")
    failed = _image(aws, NEVER_PUBLISHED_DAYS + 1, region="us-east-1", state="failed")
    _retention(aws).run()
    assert failed not in aws.images["us-east-1"]


# --- Only this pipeline's images ---


@pytest.mark.parametrize(
    "image",
    [
        {"name": "infrahouse-ubuntu-pro-noble-1788536276", "tags": {"created_by": "infrahouse-ubuntu-pro"}},
        {"name": "infrahouse-ubuntu-pro-noble-1788536276", "tags": PASSED},
        {"tags": {"gate_verdict": "failed"}},
        {"tags": {"created_by": "infrahouse-ubuntu-pro", "gate_verdict": "failed"}},
        {"tags": {"created_by": CREATED_BY, "gate_verdict": "failed"}, "owner": OTHER_ACCOUNT},
        {"name": "infrahouse-al2023-ecs-arm64-20260101000000", "tags": {"created_by": CREATED_BY}},
        {"name": "infrahouse-al2023-ecs-x86_64-handmade", "tags": {"created_by": CREATED_BY}},
    ],
    ids=[
        "ubuntu-pro",
        "ubuntu-pro name with our tags",
        "no created_by",
        "other created_by",
        "other account",
        "other architecture",
        "not our name",
    ],
)
def test_only_this_pipelines_images(image):
    """Anything that isn't this pipeline's own image, of this architecture, is never touched, however old."""
    aws = FakeAWS()
    _newest(aws)
    other = _image(aws, DELETE_DAYS + 100, public=True, **image)
    _retention(aws).run()
    assert other in aws.images[BUILD_REGION]
    assert aws.is_public(BUILD_REGION, other)
    assert not aws.events


# --- Failures ---


def test_snapshot_that_cant_be_deleted(caplog):
    """An image with a snapshot the role can't delete stays registered with all its snapshots, so nothing is
    orphaned; the rest of the region and the other regions still run, and the run fails at the end."""
    aws = FakeAWS()
    for region in ALL_REGIONS:
        _newest(aws, region)
    stuck = _image(aws, DELETE_DAYS + 1, region="us-east-1")
    stuck_snapshot = _snapshot(aws, "us-east-1", stuck)
    aws.undeletable_snapshots.add(stuck_snapshot)
    other_same_region = _image(aws, DELETE_DAYS + 2, region="us-east-1")
    other_region = _image(aws, DELETE_DAYS + 1, region="us-west-2")
    with caplog.at_level(logging.INFO):
        with pytest.raises(RetentionError, match="us-east-1") as error:
            _retention(aws).run()
    assert "us-west-2" not in str(error.value)
    assert stuck in aws.images["us-east-1"]
    assert stuck_snapshot in aws.snapshots["us-east-1"]
    assert other_same_region not in aws.images["us-east-1"]
    assert other_region not in aws.images["us-west-2"]
    assert _messages(caplog, "us-east-1", stuck, stuck_snapshot)


def test_snapshot_without_created_by():
    """A snapshot that isn't tagged created_by can't be deleted by the role: its image is left registered."""
    aws = FakeAWS()
    _newest(aws)
    image_id = _image(aws, DELETE_DAYS + 1, snapshot_tags={})
    with pytest.raises(RetentionError, match=BUILD_REGION):
        _retention(aws).run()
    assert image_id in aws.images[BUILD_REGION]


def test_region_that_fails_doesnt_stop_the_others():
    """A region whose images can't be listed fails; the others are still pruned, and the error names it."""
    aws = FakeAWS()
    old = {}
    for region in ALL_REGIONS:
        _newest(aws, region)
        old[region] = _image(aws, DELETE_DAYS + 1, region=region)
    aws.fail("us-east-2", "describe_images")
    with pytest.raises(RetentionError) as error:
        _retention(aws).run()
    assert "us-east-2" in str(error.value)
    for region in ("us-east-1", "us-west-1", "us-west-2"):
        assert region not in str(error.value)
        assert old[region] not in aws.images[region]
    assert old["us-east-2"] in aws.images["us-east-2"]


def test_public_count_unreadable_touches_nothing() -> None:
    """When a region's public images can't be counted, though its images were read, nothing there is touched: the
    count is read before anything changes. The other regions are still pruned, and the error names the region."""
    aws = FakeAWS()
    due = {}
    for region in ALL_REGIONS:
        _newest(aws, region, days=LONG_AGO)
        due[region] = (
            _image(aws, PUBLIC_DAYS + 1, region=region, public=True),
            _image(aws, DELETE_DAYS + 1, region=region),
        )
    aws.executable_users_fails.add("us-east-2")
    with pytest.raises(RetentionError) as error:
        _retention(aws).run()
    assert "us-east-2" in str(error.value)
    assert not [event for event in aws.events if event[0] == "us-east-2"]
    to_unpublish, to_delete = due["us-east-2"]
    assert aws.is_public("us-east-2", to_unpublish)
    assert to_delete in aws.images["us-east-2"]
    for region in ("us-west-1", "us-east-1", "us-west-2"):
        assert region not in str(error.value)
        to_unpublish, to_delete = due[region]
        assert not aws.is_public(region, to_unpublish)
        assert to_delete not in aws.images[region]


def test_latest_unreadable_touches_nothing():
    """When a region's "latest" can't be read, what it advertises is unknown: nothing there is touched."""
    aws = FakeAWS()
    _newest(aws, "us-east-1", latest=False)
    old = _image(aws, DELETE_DAYS + 1, region="us-east-1", public=True)
    aws.failures[("us-east-1", "get_parameter")] = "AccessDeniedException"
    with pytest.raises(RetentionError, match="us-east-1"):
        _retention(aws).run()
    assert old in aws.images["us-east-1"]
    assert aws.is_public("us-east-1", old)


def test_public_without_passing_and_nothing_newer_goes_by_age():
    """An image public without having passed the gate, newer than the newest published one, has no replacement: it
    goes by its own age, and the role's refusal to unpublish it fails the region instead of hiding it."""
    aws = FakeAWS()
    _newest(aws, days=PUBLIC_DAYS + 10)
    stuck = _image(aws, PUBLIC_DAYS + 1, public=True, verdict="failed")
    with pytest.raises(RetentionError, match=BUILD_REGION):
        _retention(aws).run()
    assert aws.is_public(BUILD_REGION, stuck)


def test_unpublish_refused():
    """A public image the role may not unpublish (it isn't tagged passed) fails its region."""
    aws = FakeAWS()
    _newest(aws, days=LONG_AGO)
    stuck = _image(aws, PUBLIC_DAYS + 1, public=True, verdict="failed")
    with pytest.raises(RetentionError, match=BUILD_REGION):
        _retention(aws).run()
    assert aws.is_public(BUILD_REGION, stuck)


# --- The dry run and the report ---


def test_dry_run_changes_nothing_and_says_what_it_would_do(caplog):
    """The dry run changes nothing, and lists, region by region, what it would unpublish and delete."""
    aws = FakeAWS()
    planned = {}
    for region in ALL_REGIONS:
        _newest(aws, region, days=LONG_AGO)
        planned[region] = (
            _image(aws, PUBLIC_DAYS + 1, region=region, public=True),
            _image(aws, DELETE_DAYS + 1, region=region),
        )
    with caplog.at_level(logging.INFO):
        _retention(aws, dry_run=True).run()
    assert not aws.events
    for region, (to_unpublish, to_delete) in planned.items():
        assert aws.is_public(region, to_unpublish)
        assert to_delete in aws.images[region]
        assert _messages(caplog, region, "would unpublish", to_unpublish)
        assert _messages(caplog, region, "would delete", to_delete, _snapshot(aws, region, to_delete))


def test_every_image_is_listed_with_what_happens_to_it(caplog):
    """Each region lists every image that isn't exempt, with what it does with it and when the next stage
    comes, then a summary: so a dry run shows what it would do even when nothing is due."""
    aws = FakeAWS()
    newest = _newest(aws)
    young_public = _image(aws, PUBLIC_DAYS - 3, public=True)
    unpublished = _image(aws, PUBLIC_DAYS + 3)
    failed = _image(aws, NEVER_PUBLISHED_DAYS - 1, verdict="failed")
    pending = _image(aws, 1, state="pending")
    with caplog.at_level(logging.INFO):
        _retention(aws, dry_run=True).run()
    assert _messages(
        caplog, BUILD_REGION, "would keep", young_public, "replaced 1 days ago", f"private {PUBLIC_DAYS} days after"
    )
    assert _messages(caplog, BUILD_REGION, "would keep", unpublished, f"deleted at {DELETE_DAYS} days")
    assert _messages(caplog, BUILD_REGION, "would keep", failed, "gate failed", f"deleted at {NEVER_PUBLISHED_DAYS}")
    assert _messages(caplog, BUILD_REGION, "would keep", pending, "being created or copied")
    assert not _messages(caplog, "would keep", newest)
    assert _messages(caplog, BUILD_REGION, "would unpublish 0, would delete 0, would keep 4, 1 exempt, 0 failed")
    for region in COPY_REGIONS:
        assert _messages(caplog, region, "would unpublish 0, would delete 0, would keep 0, 0 exempt, 0 failed")


def test_real_run_summary(caplog):
    """A real run's summary says what it did."""
    aws = FakeAWS()
    _newest(aws, days=LONG_AGO)
    _image(aws, PUBLIC_DAYS + 1, public=True)
    _image(aws, DELETE_DAYS + 1)
    _image(aws, NEVER_PUBLISHED_DAYS - 1, verdict="failed")
    with caplog.at_level(logging.INFO):
        _retention(aws).run()
    assert _messages(caplog, BUILD_REGION, "unpublished 1, deleted 1, kept 1, 1 exempt, 0 failed")


def test_dry_run_checks_snapshots_too():
    """A dry run reports a snapshot the real run couldn't delete, instead of promising a deletion."""
    aws = FakeAWS()
    _newest(aws)
    stuck = _image(aws, DELETE_DAYS + 1)
    aws.undeletable_snapshots.add(_snapshot(aws, BUILD_REGION, stuck))
    with pytest.raises(RetentionError, match=BUILD_REGION):
        _retention(aws, dry_run=True).run()
    assert not aws.events


def test_dry_run_checks_unpublishing_too():
    """A dry run reports an image the real run couldn't unpublish."""
    aws = FakeAWS()
    _newest(aws, days=LONG_AGO)
    _image(aws, PUBLIC_DAYS + 1, public=True, verdict="failed")
    with pytest.raises(RetentionError, match=BUILD_REGION):
        _retention(aws, dry_run=True).run()


def test_quota_report(caplog):
    """Each region reports how many public images the account owns, ubuntu-pro's included, against the quota."""
    aws = FakeAWS()
    for region in ALL_REGIONS:
        _newest(aws, region, days=LONG_AGO)
    _image(aws, PUBLIC_DAYS + 1, public=True)
    for index in range(3):
        _image(aws, 1, name=f"infrahouse-ubuntu-pro-noble-17965686{index}", tags={"created_by": "x"}, public=True)
    with caplog.at_level(logging.INFO):
        _retention(aws).run()
    # us-west-1: our newest, and three of ubuntu-pro's; the older one was unpublished.
    (report,) = _messages(caplog, BUILD_REGION, "public images")
    assert "4 public images" in report
    assert "1 of them this pipeline's" in report
    assert f"quota {PUBLIC_IMAGE_QUOTA}" in report
    (report,) = _messages(caplog, "us-east-1", "public images")
    assert "1 public images" in report


def test_quota_report_dry_run(caplog):
    """The dry run reports the count it would leave, not the count now as if retention had run. An image it would
    unpublish, or delete while it's public, frees a slot; a private image it would delete frees none."""
    aws = FakeAWS()
    _newest(aws, days=LONG_AGO)
    _image(aws, PUBLIC_DAYS + 1, public=True)
    _image(aws, DELETE_DAYS + 1, public=True)
    _image(aws, DELETE_DAYS + 2)
    with caplog.at_level(logging.INFO):
        _retention(aws, dry_run=True).run()
    (report,) = _messages(caplog, BUILD_REGION, "public images")
    assert "3 public images" in report
    assert "would leave 1" in report


def test_quota_report_doesnt_count_what_the_run_made_private(caplog: pytest.LogCaptureFixture) -> None:
    """EC2 goes on listing an image as public for a moment after it's made private (run 50319898437). The report
    still gives the count the run left, and doesn't warn about a quota the run has just made room in."""
    aws = FakeAWS()
    aws.public_lag = 60
    _newest(aws, days=LONG_AGO)
    _image(aws, PUBLIC_DAYS + 1, public=True)
    # With our two, the region is within QUOTA_HEADROOM of the quota before the run, and one clear of it after.
    for index in range(PUBLIC_IMAGE_QUOTA - QUOTA_HEADROOM - 2):
        _image(aws, 1, name=f"infrahouse-ubuntu-pro-noble-1796568{index:03d}", tags={"created_by": "x"}, public=True)
    with caplog.at_level(logging.INFO):
        _retention(aws).run()
    (report,) = _messages(caplog, BUILD_REGION, "public images")
    assert f"{PUBLIC_IMAGE_QUOTA - QUOTA_HEADROOM - 1} public images" in report
    assert "1 of them this pipeline's" in report
    assert not [record for record in caplog.records if record.levelno == logging.WARNING]


@pytest.mark.parametrize("operation", ["deregister_image", "delete_snapshot"])
def test_quota_report_counts_a_slot_freed_before_a_failed_deletion(
    caplog: pytest.LogCaptureFixture, operation: str
) -> None:
    """A public image due for deletion is made private first. If its deregistration or a snapshot's deletion then
    fails, it no longer counts against the quota all the same: the report says so and doesn't warn. The region
    still fails, and says which image."""
    aws = FakeAWS()
    _newest(aws, days=LONG_AGO)
    old = _image(aws, DELETE_DAYS + 1, public=True)
    # With our two, the region is within QUOTA_HEADROOM of the quota before the run, and one clear of it after.
    for index in range(PUBLIC_IMAGE_QUOTA - QUOTA_HEADROOM - 2):
        _image(aws, 1, name=f"infrahouse-ubuntu-pro-noble-1796568{index:03d}", tags={"created_by": "x"}, public=True)
    aws.real_call_failures.add((BUILD_REGION, operation))
    with caplog.at_level(logging.INFO):
        with pytest.raises(RetentionError, match=BUILD_REGION):
            _retention(aws).run()
    assert (BUILD_REGION, "private", old) in aws.events
    (report,) = _messages(caplog, BUILD_REGION, "public images")
    assert f"{PUBLIC_IMAGE_QUOTA - QUOTA_HEADROOM - 1} public images" in report
    assert "1 of them this pipeline's" in report
    assert not [record for record in caplog.records if record.levelno == logging.WARNING]
    assert _messages(caplog, BUILD_REGION, "couldn't delete", old)


def test_quota_report_warns_near_the_quota(caplog):
    """A region within two of the quota is a warning: the next publish there may be refused."""
    aws = FakeAWS()
    _newest(aws)
    for index in range(PUBLIC_IMAGE_QUOTA - 2):
        _image(aws, 1, name=f"infrahouse-ubuntu-pro-noble-1796568{index:03d}", tags={"created_by": "x"}, public=True)
    with caplog.at_level(logging.INFO):
        _retention(aws).run()
    assert [record for record in caplog.records if record.levelno == logging.WARNING and "quota" in record.getMessage()]


def test_build_region_comes_first():
    """Regions are pruned in the order given: the build region first."""
    aws = FakeAWS()
    for region in ALL_REGIONS:
        _newest(aws, region)
        _image(aws, DELETE_DAYS + 1, region=region)
    _retention(aws).run()
    regions = [event[0] for event in aws.events]
    assert regions[0] == BUILD_REGION
    assert sorted(set(regions)) == sorted(ALL_REGIONS)
    assert COPY_REGIONS == [region for region in dict.fromkeys(regions) if region != BUILD_REGION]
