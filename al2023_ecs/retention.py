"""
Age-based retention of this pipeline's images, modeled on infrahouse-ubuntu-pro's ``ami_retention.py``.

By age, never by count: a count-based policy removes recent images exactly when builds come fastest, which is
when recent images matter most. Retention would rather leave a region near its quota, and say so, than remove an
image a few days old.

A published image (public, and passed the gate) goes through two stages:

* :data:`PUBLIC_DAYS` after it was replaced, it stops being public. It stays registered, and this account can still
  launch it;
* once it's private and :data:`DELETE_DAYS` old, it's deregistered and its snapshots are deleted.

An image is replaced when the next newer image is published in its region; the time counts from when that image was
created, which for a copy is when it was copied, minutes before it was published. Counting from the replacement,
not from the image's own age, is what lets a launch template that names an image keep launching for
:data:`PUBLIC_DAYS` after a newer one comes out, even when the image was the newest for longer than that. Only a
published image replaces another: a newer one that failed the gate, or a copy a failed run left private, doesn't.

An image that was never published (its gate failed, it's still ``pending``, it was never gated, or it's a copy a
failed run left private) is deregistered with its snapshots after :data:`NEVER_PUBLISHED_DAYS`. Which images were
never published is told from the image alone: one that isn't public now and didn't pass the gate never was; one
that passed but isn't public, and is younger than :data:`PUBLIC_DAYS`, never was either, because only retention
makes a published image private, and only :data:`PUBLIC_DAYS` after a newer image was created, so when it's older
than that. :data:`NEVER_PUBLISHED_DAYS` is shorter than :data:`PUBLIC_DAYS` so that such an image is deleted before
it could pass for one retention unpublished.

In each region, two images are exempt from every stage at any age: the newest published image, and the one
"latest" names. That's referential integrity, not retention: a quiet spell must not leave a region with nothing
published, or "latest" naming something gone.

Before deregistering an image, every snapshot is checked with a dry run of its deletion: deregistering is the
point of no return, and a snapshot that can't be deleted afterwards is orphaned (ubuntu-pro's run 33904005088). The
dry run of retention checks the same, so it never promises a deletion the real run can't do.

Each region is treated on its own: a failure in one is reported, and the others still run (ubuntu-pro's run
33904005088 stopped at the first region and left two untouched).
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from botocore.exceptions import BotoCoreError, ClientError

from al2023_ecs.catalog import PipelineImage, PipelineImages
from al2023_ecs.gate import VERDICT_FAILED, VERDICT_PENDING
from al2023_ecs.publish import PUBLIC_GROUP, LatestImage, PublishRegions

LOG = logging.getLogger(__name__)

# How the three windows are sized (IH-210 slice 5b, shortened on 2026-12-18; docs/pipeline.md has the same):
#
# The "Public AMIs" quota is 20 in each of the four regions (Service Quotas, L-0E3CBAB9, January 2027), for all the
# account's public images. This pipeline's are the only ones in image-builder until ubuntu-pro's pipeline moves in
# too, and the windows leave it room: in the CI/CD account, where both published until January 2027, the images that
# weren't ours took 11 or 12 of the 20 slots on 2026-12-18, depending on the region.
#
# This pipeline builds when AWS's recommended ECS image or the newest AL2023 release changes. In the 90 days to
# 2026-12-06, AWS's recommended image changed 17 times and AL2023 shipped 23 releases: at most 40 builds, 0.44 a
# day; the busiest 60 days had 28, 0.47 a day. The pipeline's first weeks ran faster: 8 images published from
# 2026-12-06 to 2026-12-17, about 0.7 a day. Each build that passes the gate is one public image per region.
#
# An image of ours is public while it's the newest published one, and until PUBLIC_DAYS after the next one was
# published. Each public image other than the newest is matched to the image that replaced it, a different one for
# each, published in the last PUBLIC_DAYS:
#
#     public images of ours <= PUBLIC_DAYS x 0.7 + 1 (the newest, exempt) = 7 x 0.7 + 1 = 5.9
#
# so at most 6, and 6 + 12 = 18 of 20, two slots spare. At 14 days it was 14 x 0.7 + 1 = 10.8: in the CI/CD account,
# us-east-1 was full on 2026-12-17, with 8 of ours, and every publish from then on was refused (run 50266594098 is
# one). Size it from published images, never from runs: the schedule runs every 6 hours and mostly builds nothing.

#: Days a published image stays public after a newer one was published in its region: how long an image ID in
#: someone's launch template keeps launching after it's replaced, and what bounds this pipeline's share of the
#: "Public AMIs" quota.
PUBLIC_DAYS = 7

#: Age at which a published image that's no longer public is deregistered and its snapshots deleted. Until then,
#: it's private and this account can still launch it: rollback that costs only snapshot storage. ubuntu-pro's
#: value.
DELETE_DAYS = 90

#: Days before an image that was never published is deregistered with its snapshots: three days to look into a
#: failed gate or a failed publish. Shorter than PUBLIC_DAYS, with days to spare for the 6-hourly runs to delete
#: it before it's PUBLIC_DAYS old and passes for one retention unpublished; see the module's docstring.
NEVER_PUBLISHED_DAYS = 3

#: The "Public AMIs" quota the windows above were sized against, in each region. The build role can't read
#: Service Quotas; the report compares with this number.
PUBLIC_IMAGE_QUOTA = 20

#: The report warns when a region has this few free public-image slots, or fewer.
QUOTA_HEADROOM = 2


class RetentionError(RuntimeError):
    """Retention couldn't do something it should have; the message says where."""


class RegionRetention:  # pylint: disable=too-many-instance-attributes
    """
    Retention in one region.

    :param ec2_client: boto3 EC2 client in the region.
    :param ssm_client: boto3 SSM client in the region: its "latest" parameter.
    :param region: The region, for the log.
    :param architecture: The images' architecture.
    :param now: The time every age is measured at, so one run treats all images alike.
    :param dry_run: Report and check what would be done; change nothing.
    """

    _VERBS = {
        "keep": ("kept", "would keep"),
        "unpublish": ("unpublished", "would unpublish"),
        "delete": ("deleted", "would delete"),
    }

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        ec2_client: Any,
        ssm_client: Any,
        region: str,
        architecture: str,
        now: datetime,
        dry_run: bool,
    ):
        self._ec2 = ec2_client
        self._ssm = ssm_client
        self._region = region
        self._architecture = architecture
        self._now = now
        self._dry_run = dry_run
        #: The images this run made private, or would in a dry run: the public-image slots it freed.
        self._made_private: Set[str] = set()

    # --- Public methods ---

    def run(self) -> None:
        """
        Apply the stages to the region's images, then report the region's public images.

        :raises RetentionError: When an image couldn't be unpublished or deleted, after all were tried.
        :raises botocore.exceptions.ClientError: When the images, "latest" or the count of public images can't be
            read: nothing was touched.
        :raises botocore.exceptions.BotoCoreError: Likewise, when a call didn't reach AWS.
        """
        # Read first: if what's advertised is unknown, nothing may be touched.
        latest = LatestImage(self._ssm, self._architecture).read()
        images = PipelineImages(self._ec2, self._architecture).all()
        # Counted now, for the report at the end: EC2 goes on listing an image as public for a moment after it's made
        # private, so a count taken after the loop below is the count from before it (run 50319898437).
        public = self._public_images()
        exempt = self._exemptions(images, latest)
        replaced = self._replacements(images)
        LOG.info(
            "%s: %d images; exempt: %s",
            self._region,
            len(images),
            ", ".join(f"{image_id} ({why})" for image_id, why in exempt.items()) or "none",
        )

        failures: List[str] = []
        done = {"keep": 0, "unpublish": 0, "delete": 0}
        self._made_private = set()
        for image in images:
            if image.image_id in exempt:
                continue
            stage, reason = self._action(image, replaced.get(image.image_id))
            if stage == "keep":
                LOG.info("%s: %s %s (%s): %s", self._region, self._verb(stage), image.image_id, image.name, reason)
                done[stage] += 1
                continue
            try:
                if stage == "unpublish":
                    self._unpublish(image, reason)
                else:
                    self._delete(image, reason)
                done[stage] += 1
            except (BotoCoreError, ClientError, RetentionError) as error:
                LOG.error("%s: couldn't %s %s (%s): %s", self._region, stage, image.image_id, image.name, error)
                failures.append(f"{stage} {image.image_id}: {error}")
        LOG.info(
            "%s: %s %d, %s %d, %s %d, %d exempt, %d failed",
            self._region,
            self._verb("unpublish"),
            done["unpublish"],
            self._verb("delete"),
            done["delete"],
            self._verb("keep"),
            done["keep"],
            len([image for image in images if image.image_id in exempt]),
            len(failures),
        )
        self._report(images, public, len(self._made_private))
        if failures:
            raise RetentionError(f"{self._region}: " + "; ".join(failures))

    # --- Private methods ---

    def _action(self, image: PipelineImage, replaced_at: Optional[datetime]) -> Tuple[str, str]:
        """
        What retention does with an image that isn't exempt, and why.

        :param image: The image.
        :param replaced_at: When the next newer published image in the region was created; ``None`` if there's none.
        :return: ``keep``, ``unpublish`` or ``delete``, and the reason, with the image's age and next stage.
        """
        if image.state == "pending":
            # Being created or copied right now: not retention's to touch.
            return "keep", "being created or copied"
        age = image.age(self._now)
        if image.is_public or (image.is_passed and age >= timedelta(days=PUBLIC_DAYS)):
            replaced = self._now - replaced_at if replaced_at is not None else None
            return self._published_action(image, age, replaced)
        why = f"never published ({self._never_published_why(image)}), {age.days} days old"
        if age >= timedelta(days=NEVER_PUBLISHED_DAYS):
            return "delete", why
        return "keep", f"{why}; deleted at {NEVER_PUBLISHED_DAYS} days"

    def _check_permitted(self, call: Callable[..., Any], what: str, **kwargs: Any) -> None:
        """
        Ask EC2 whether a call would be allowed, without making it.

        EC2 answers a permitted dry run with the error ``DryRunOperation``: here that error is the success.

        :raises RetentionError: When the call would be refused.
        """
        try:
            call(DryRun=True, **kwargs)
        except ClientError as error:
            if error.response["Error"]["Code"] == "DryRunOperation":
                return
            raise RetentionError(f"{what} would be refused: {error}") from error
        raise RetentionError(f"{what}: EC2 didn't answer the dry run")

    def _delete(self, image: PipelineImage, reason: str) -> None:
        # Read before deregistering: afterwards nothing names the snapshots, and they'd be billed forever.
        snapshots = image.snapshot_ids
        for snapshot_id in snapshots:
            self._check_permitted(
                self._ec2.delete_snapshot,
                f"deleting snapshot {snapshot_id} of {image.image_id}",
                SnapshotId=snapshot_id,
            )
        self._check_permitted(self._ec2.deregister_image, f"deregistering {image.image_id}", ImageId=image.image_id)
        if image.is_public:
            self._check_permitted(
                self._ec2.modify_image_attribute,
                f"unpublishing {image.image_id}",
                ImageId=image.image_id,
                LaunchPermission={"Remove": [{"Group": PUBLIC_GROUP}]},
            )
        description = f"{image.image_id} ({image.name}), snapshots {', '.join(snapshots) or 'none'}: {reason}"
        if self._dry_run:
            if image.is_public:
                self._made_private.add(image.image_id)
            LOG.info("%s: would delete %s", self._region, description)
            return
        if image.is_public:
            # Public first: a deregistered public image a Recycle Bin kept would still count against the quota.
            self._ec2.modify_image_attribute(
                ImageId=image.image_id, LaunchPermission={"Remove": [{"Group": PUBLIC_GROUP}]}
            )
            # Its slot is free from here, even if deregistering or deleting a snapshot fails next.
            self._made_private.add(image.image_id)
        self._ec2.deregister_image(ImageId=image.image_id)
        for snapshot_id in snapshots:
            self._ec2.delete_snapshot(SnapshotId=snapshot_id)
        LOG.info("%s: deleted %s", self._region, description)

    def _exemptions(self, images: List[PipelineImage], latest: Optional[str]) -> Dict[str, str]:
        exempt: Dict[str, str] = {}
        published = [image for image in images if image.is_published]
        if published:
            exempt[published[0].image_id] = "the newest published"
        if latest:
            why = exempt.get(latest)
            exempt[latest] = f"{why} and latest" if why else "latest"
        return exempt

    @staticmethod
    def _never_published_why(image: PipelineImage) -> str:
        if image.state == "failed":
            return "its copy failed"
        if image.verdict == VERDICT_FAILED:
            return "its gate failed"
        if image.verdict == VERDICT_PENDING:
            return "its gate never finished"
        if image.verdict is None:
            return "never gated"
        return "passed, but never made public"

    @staticmethod
    def _published_action(image: PipelineImage, age: timedelta, replaced: Optional[timedelta]) -> Tuple[str, str]:
        """
        What retention does with a published image, public or no longer.

        :param image: The image.
        :param age: How old it is.
        :param replaced: How long ago it was replaced; ``None`` if nothing published is newer.
        :return: ``keep``, ``unpublish`` or ``delete``, and the reason.
        """
        days = age.days
        if not image.is_public:
            if age >= timedelta(days=DELETE_DAYS):
                return "delete", f"published, {days} days old"
            return "keep", f"published and now private, {days} days old; deleted at {DELETE_DAYS} days"
        if replaced is None:
            # Every published image but the newest, which is exempt, has a newer published one. Only an image that's
            # public without having passed the gate, which the role can't make, may have none: it goes by its age.
            replaced, why = age, f"public, {days} days old, and nothing published is newer"
        else:
            why = f"public, {days} days old, replaced {replaced.days} days ago"
        if replaced < timedelta(days=PUBLIC_DAYS):
            return "keep", f"{why}; private {PUBLIC_DAYS} days after that"
        if age >= timedelta(days=DELETE_DAYS):
            return "delete", why
        return "unpublish", why

    @staticmethod
    def _replacements(images: List[PipelineImage]) -> Dict[str, datetime]:
        """
        When each image was replaced: when the next newer published image was created.

        :param images: The region's images, newest first.
        :return: Image ID to the time it was replaced; images with nothing published after them have no entry.
        """
        replaced: Dict[str, datetime] = {}
        newer: Optional[datetime] = None
        for image in images:
            if newer is not None:
                replaced[image.image_id] = newer
            if image.is_published:
                newer = image.created
        return replaced

    def _public_images(self) -> int:
        count = 0
        for page in self._ec2.get_paginator("describe_images").paginate(Owners=["self"], ExecutableUsers=["all"]):
            count += len(page["Images"])
        return count

    def _report(self, images: List[PipelineImage], public: int, freed: int) -> None:
        """
        Report the region's public images, every pipeline's: the quota counts them all.

        What the run leaves is what there was before it, less what it freed. Counting again after the run would
        still find the images it has just made private. An image made private is freed even when deregistering it
        or deleting a snapshot fails afterwards: it no longer counts against the quota.

        :param images: This pipeline's images, as read before the run changed anything.
        :param public: The account's public images in the region, counted before the run changed anything.
        :param freed: How many of them the run made private, or would in a dry run.
        """
        ours = sum(1 for image in images if image.is_public)
        after = public - freed
        if self._dry_run:
            LOG.info(
                "%s: %d public images owned by the account, %d of them this pipeline's; retention would leave %d; "
                "quota %d",
                self._region,
                public,
                ours,
                after,
                PUBLIC_IMAGE_QUOTA,
            )
        else:
            LOG.info(
                "%s: %d public images owned by the account, %d of them this pipeline's; quota %d",
                self._region,
                after,
                ours - freed,
                PUBLIC_IMAGE_QUOTA,
            )
        if after >= PUBLIC_IMAGE_QUOTA - QUOTA_HEADROOM:
            LOG.warning(
                "%s: %d of the public-image quota of %d in use: the next publish there may be refused",
                self._region,
                after,
                PUBLIC_IMAGE_QUOTA,
            )

    def _verb(self, stage: str) -> str:
        """
        :return: How the log names a stage: what the run did, or what a dry run would do.
        """
        done, would = self._VERBS[stage]
        return would if self._dry_run else done

    def _unpublish(self, image: PipelineImage, reason: str) -> None:
        description = f"{image.image_id} ({image.name}): {reason}"
        permission = {"Remove": [{"Group": PUBLIC_GROUP}]}
        if self._dry_run:
            self._check_permitted(
                self._ec2.modify_image_attribute,
                f"unpublishing {image.image_id}",
                ImageId=image.image_id,
                LaunchPermission=permission,
            )
            self._made_private.add(image.image_id)
            LOG.info("%s: would unpublish %s", self._region, description)
            return
        self._ec2.modify_image_attribute(ImageId=image.image_id, LaunchPermission=permission)
        self._made_private.add(image.image_id)
        LOG.info("%s: unpublished %s", self._region, description)


class Retention:  # pylint: disable=too-few-public-methods
    """
    Retention in every publish region, each on its own.

    :param client_factory: Makes a boto3 client: ``(service, region) -> client``.
    :param regions: The publish regions: the build region first.
    :param architecture: The images' architecture.
    :param now: The time every age is measured at.
    :param dry_run: Report and check what would be done; change nothing.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        client_factory: Callable[[str, str], Any],
        regions: PublishRegions,
        architecture: str,
        now: datetime,
        dry_run: bool,
    ):
        self._client = client_factory
        self._regions = regions
        self._architecture = architecture
        self._now = now
        self._dry_run = dry_run

    def run(self) -> None:
        """
        Run every region's retention.

        :raises RetentionError: When a region failed, after every region was tried. It names the regions.
        """
        LOG.info(
            "Retention%s: published images stop being public %d days after a newer one is published, and are "
            "deleted at %d days old; images never published are deleted after %d",
            " (dry run)" if self._dry_run else "",
            PUBLIC_DAYS,
            DELETE_DAYS,
            NEVER_PUBLISHED_DAYS,
        )
        failed: Set[str] = set()
        for region in self._regions.all_regions:
            try:
                RegionRetention(
                    ec2_client=self._client("ec2", region),
                    ssm_client=self._client("ssm", region),
                    region=region,
                    architecture=self._architecture,
                    now=self._now,
                    dry_run=self._dry_run,
                ).run()
            except (BotoCoreError, ClientError, RetentionError) as error:
                LOG.error("%s: retention failed: %s", region, error)
                failed.add(region)
        if failed:
            raise RetentionError(
                f"Retention failed in {', '.join(sorted(failed))}; the other regions completed. See the log above."
            )
