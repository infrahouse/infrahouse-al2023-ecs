"""
The newest Amazon Linux 2023 release, as the ``latest`` repositories offer it, read on the runner.

The build instance finds the release it patches to with
``dnf --releasever=latest repoquery --queryformat %{version} system-release``: the ``latest`` repositories carry
the ``system-release`` package of every release so far, versioned as the release (``al2023_ecs/patch.py``).
Change detection needs the same answer before deciding to build, without dnf and without launching an instance.
:class:`ReleaseRepository` reads the same repository metadata dnf reads, over HTTPS:

1. the mirror list of the ``latest`` repository, from the build region's AL2023 repository bucket, which is the
   URL ``/etc/yum.repos.d/amazonlinux.repo`` gives dnf on an instance there;
2. ``repodata/repomd.xml`` of the first mirror, for the location and checksum of the ``primary`` metadata;
3. the ``primary`` metadata, checked against that checksum, and its ``system-release`` versions.

The newest AL2023 version is the answer. Anything that can't be read or doesn't check out is an error, never a
release: change detection treats it as no signal.
"""

import gzip
import hashlib
import io
import logging
from typing import BinaryIO, Callable, Iterator, List, Optional, Tuple
from urllib.error import URLError
from urllib.request import urlopen
from xml.etree import ElementTree

from al2023_ecs.patch import RELEASE_LOCK_PACKAGE, Release

LOG = logging.getLogger(__name__)

#: The Amazon Linux major version this pipeline patches.
MAJOR_VERSION = 2023

_REPO_NAMESPACE = "{http://linux.duke.edu/metadata/repo}"
_COMMON_NAMESPACE = "{http://linux.duke.edu/metadata/common}"


class ReleaseLookupError(RuntimeError):
    """The repositories' newest release couldn't be read, or the answer can't be trusted."""


class ReleaseRepository:
    """
    The ``latest`` AL2023 core repository of one region and architecture.

    :param region: The region whose repository bucket to read: the build region, where the build instance runs.
    :param architecture: The image's architecture.
    :param fetch: Downloads a URL and returns its body; an HTTPS GET with :attr:`TIMEOUT` when None.
    :raises ValueError: When the architecture has no repository mapping.
    """

    #: The mirror list ``/etc/yum.repos.d/amazonlinux.repo`` names on an AL2023 instance, with ``$releasever``
    #: set to ``latest``. The bucket is AWS's, the same name in every region but for the region.
    MIRROR_LIST = (
        "https://al2023-repos-{region}-de612dc2.s3.dualstack.{region}.amazonaws.com"
        "/core/mirrors/latest/{basearch}/mirror.list"
    )

    #: dnf's ``$basearch`` per image architecture. arm64 would add ``"arm64": "aarch64"``.
    BASEARCH = {"x86_64": "x86_64"}

    #: Seconds each download may take. The primary metadata is about 9 MB.
    TIMEOUT = 60

    def __init__(self, region: str, architecture: str, fetch: Optional[Callable[[str], bytes]] = None):
        if architecture not in self.BASEARCH:
            raise ValueError(f"No AL2023 repository mapping for architecture {architecture!r}")
        self._region = region
        self._basearch = self.BASEARCH[architecture]
        self._fetch = fetch or self._https_get

    # --- Public properties ---

    @property
    def mirror_list_url(self) -> str:
        """
        :return: The mirror list of the ``latest`` repository.
        """
        return self.MIRROR_LIST.format(region=self._region, basearch=self._basearch)

    # --- Public methods ---

    def newest(self) -> Release:
        """
        The newest AL2023 release the ``latest`` repositories offer.

        :return: The release.
        :raises ReleaseLookupError: When the metadata can't be downloaded, doesn't parse, doesn't match its
            checksum, or offers no AL2023 release.
        """
        base = self._repository()
        href, checksum = self._primary_location(self._get(f"{base}repodata/repomd.xml"))
        primary = self._get(f"{base}{href}")
        if hashlib.sha256(primary).hexdigest() != checksum:
            raise ReleaseLookupError(
                f"{base}{href} doesn't match the sha256 checksum repomd.xml gives: it's from another revision"
            )
        releases = [release for release in self._system_releases(href, primary) if release.major == MAJOR_VERSION]
        if not releases:
            raise ReleaseLookupError(
                f"{base}{href} offers no Amazon Linux {MAJOR_VERSION} {RELEASE_LOCK_PACKAGE} package"
            )
        newest = max(releases)
        LOG.info("The latest repositories offer AL2023 releases up to %s (%s)", newest, base)
        return newest

    # --- Private methods ---

    def _get(self, url: str) -> bytes:
        try:
            return self._fetch(url)
        except (URLError, OSError) as error:
            # URLError (HTTPError included) and timeouts, which urllib raises as OSError subclasses.
            raise ReleaseLookupError(f"Couldn't download {url}: {error}") from error

    @classmethod
    def _https_get(cls, url: str) -> bytes:
        with urlopen(url, timeout=cls.TIMEOUT) as response:
            return response.read()

    @staticmethod
    def _parse(document: BinaryIO, what: str) -> Iterator[ElementTree.Element]:
        try:
            for _, element in ElementTree.iterparse(document, events=("end",)):
                yield element
        except ElementTree.ParseError as error:
            raise ReleaseLookupError(f"{what} isn't well-formed XML: {error}") from error
        except (OSError, EOFError) as error:
            # A gzip stream that is corrupt or cut short.
            raise ReleaseLookupError(f"{what} doesn't decompress: {error}") from error

    def _primary_location(self, repomd: bytes) -> Tuple[str, str]:
        for element in self._parse(io.BytesIO(repomd), "repomd.xml"):
            if element.tag == f"{_REPO_NAMESPACE}data" and element.get("type") == "primary":
                location = element.find(f"{_REPO_NAMESPACE}location")
                checksum = element.find(f"{_REPO_NAMESPACE}checksum")
                if location is None or checksum is None or checksum.get("type") != "sha256":
                    raise ReleaseLookupError("repomd.xml's primary metadata has no location or sha256 checksum")
                return location.get("href", ""), (checksum.text or "").strip()
        raise ReleaseLookupError("repomd.xml names no primary metadata")

    def _repository(self) -> str:
        mirror_list = self._get(self.mirror_list_url).decode("utf-8", errors="replace")
        for line in mirror_list.splitlines():
            url = line.strip()
            if url.startswith("https://"):
                return url if url.endswith("/") else f"{url}/"
        raise ReleaseLookupError(f"The mirror list {self.mirror_list_url} names no HTTPS repository")

    def _system_releases(self, href: str, primary: bytes) -> List[Release]:
        if href.endswith(".gz"):
            # Streamed: the metadata is about 120 MB once decompressed.
            document: BinaryIO = gzip.GzipFile(fileobj=io.BytesIO(primary))
        elif href.endswith(".xml"):
            document = io.BytesIO(primary)
        else:
            raise ReleaseLookupError(f"{href}: only gzip-compressed or plain primary metadata is supported")
        versions = []
        for element in self._parse(document, href):
            if element.tag != f"{_COMMON_NAMESPACE}package":
                continue
            if element.findtext(f"{_COMMON_NAMESPACE}name") == RELEASE_LOCK_PACKAGE:
                version = element.find(f"{_COMMON_NAMESPACE}version")
                if version is not None:
                    versions.append(version.get("ver", ""))
            # The metadata holds every package of every release: keep memory flat.
            element.clear()
        return Release.parse_all("\n".join(versions))
