"""
Change detection: whether a run builds.

A run builds when it's forced, when no image is published yet, or when upstream moved past the newest published
image: AWS recommends another ECS image than its ``base_image_id``, or the ``latest`` repositories offer a newer
AL2023 release than its ``al2023_release``. "Published" means public and ``gate_verdict = passed``, in the build
region. The comparison is with what was published, not with what was last built, so a build or a gate that
failed is tried again by the next run.

A value that can't be read (AWS's parameter, the repositories, what's published, a tag of the published image) is
no signal. It never causes a build, and it doesn't silence a trigger that could be read; the decision is then
marked incomplete, so the run can end red for someone to look.
"""

import logging
import re
from typing import Any, List, Optional

from botocore.exceptions import BotoCoreError, ClientError

from al2023_ecs.catalog import PipelineImage, PipelineImages
from al2023_ecs.image import BaseImage
from al2023_ecs.patch import Release
from al2023_ecs.release import ReleaseLookupError, ReleaseRepository

LOG = logging.getLogger(__name__)


class Decision:
    """
    Whether to build, why, and what couldn't be read.

    :param reasons: Why to build; empty when nothing calls for a build.
    :param unread: What couldn't be read, each with why.
    :param summary: Why nothing is built, when *reasons* is empty.
    """

    def __init__(self, reasons: List[str], unread: List[str], summary: str = ""):
        self._reasons = list(reasons)
        self._unread = list(unread)
        self._summary = summary

    # --- Public properties ---

    @property
    def build(self) -> bool:
        """
        :return: Whether the run builds.
        """
        return bool(self._reasons)

    @property
    def complete(self) -> bool:
        """
        :return: Whether every value was read: False when some trigger gave no signal.
        """
        return not self._unread

    @property
    def reasons(self) -> List[str]:
        """
        :return: Why the run builds; a copy.
        """
        return list(self._reasons)

    @property
    def unread(self) -> List[str]:
        """
        :return: What couldn't be read; a copy.
        """
        return list(self._unread)

    # --- Public methods ---

    def github_output(self) -> str:
        """
        The decision as GitHub Actions step outputs.

        :return: ``build=true|false`` and ``complete=true|false``, one per line.
        """
        return f"build={str(self.build).lower()}\ncomplete={str(self.complete).lower()}\n"

    def log(self) -> None:
        """
        Log the decision and why.
        """
        for item in self._unread:
            LOG.warning("No signal: %s", item)
        if self.build:
            LOG.info("Building: %s", "; ".join(self._reasons))
        else:
            LOG.info("Nothing to build: %s", self._summary)


class ChangeDetection:
    """
    Decide whether a run builds.

    :param ssm_client: boto3 SSM client in the build region: AWS's recommended image.
    :param ec2_client: boto3 EC2 client in the build region: what's published.
    :param repository: The build region's ``latest`` AL2023 repositories.
    :param architecture: The image's architecture.
    :param force: Build whatever upstream did.
    """

    _IMAGE_ID = re.compile(r"^ami-[0-9a-f]{8,17}$")

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        ssm_client: Any,
        ec2_client: Any,
        repository: ReleaseRepository,
        architecture: str,
        force: bool,
    ):
        self._ssm = ssm_client
        self._ec2 = ec2_client
        self._repository = repository
        self._architecture = architecture
        self._force = force

    # --- Public methods ---

    def decide(self) -> Decision:
        """
        Compare upstream with the newest published image.

        :return: The decision, already logged.
        """
        unread: List[str] = []
        recommended = self._recommended(unread)
        release = self._newest_release(unread)
        reasons = ["forced"] if self._force else []
        summary = ""
        try:
            published = PipelineImages(self._ec2, self._architecture).newest_published()
        except (BotoCoreError, ClientError) as error:
            unread.append(f"couldn't read which images are published: {error}")
        else:
            if published is None:
                reasons.append("No image is published yet")
            else:
                reasons += self._base_moved(published, recommended, unread)
                reasons += self._release_moved(published, release, unread)
                summary = (
                    f"{published.name} ({published.image_id}) is published, built from "
                    f"{published.tag('base_image_id')} with release {published.tag('al2023_release')}; "
                    f"AWS recommends {recommended or 'an image that could not be read'}, and the newest release "
                    f"is {release or 'one that could not be read'}"
                )
        decision = Decision(reasons, unread, summary or "nothing could be compared")
        decision.log()
        return decision

    # --- Private methods ---

    @staticmethod
    def _base_moved(published: PipelineImage, recommended: Optional[str], unread: List[str]) -> List[str]:
        base = published.tag("base_image_id")
        if base is None:
            unread.append(f"{published.image_id} has no base_image_id tag")
            return []
        if recommended is None or recommended == base:
            return []
        return [f"AWS recommends {recommended}, and {published.name} is built from {base}"]

    def _newest_release(self, unread: List[str]) -> Optional[Release]:
        try:
            return self._repository.newest()
        except ReleaseLookupError as error:
            unread.append(f"couldn't read the newest AL2023 release: {error}")
            return None

    def _recommended(self, unread: List[str]) -> Optional[str]:
        name = BaseImage.PARAMETERS[self._architecture]
        try:
            value = self._ssm.get_parameter(Name=name)["Parameter"]["Value"]
        except (BotoCoreError, ClientError) as error:
            unread.append(f"couldn't read AWS's recommended image from {name}: {error}")
            return None
        if not self._IMAGE_ID.match(value):
            unread.append(f"{name} holds {value!r}, which isn't an image ID")
            return None
        return value

    @staticmethod
    def _release_moved(published: PipelineImage, newest: Optional[Release], unread: List[str]) -> List[str]:
        tag = published.tag("al2023_release")
        try:
            release = Release(tag or "")
        except ValueError:
            unread.append(f"{published.image_id}'s al2023_release tag is {tag!r}, not a release")
            return []
        if newest is None or newest == release:
            return []
        if newest < release:
            # The build would refuse it too (patch.ReleaseSelector): a stale repository answer, not a new release.
            unread.append(
                f"the newest release offered, {newest}, is older than {published.name}'s {release}: a stale answer"
            )
            return []
        return [f"release {newest} is out, and {published.name} has {release}"]
