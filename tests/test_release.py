"""
Tests for al2023_ecs.release: the newest AL2023 release, read on the runner from the ``latest`` repositories.

The build instance finds the release with ``dnf --releasever=latest repoquery system-release`` (slice 3). The
runner has no dnf and launches no instance, so it reads the same repository metadata over HTTPS: the mirror list
of the build region's ``latest`` repository, its ``repomd.xml``, and the ``primary`` metadata, and takes the
newest ``system-release`` version of AL2023. Anything it can't read, or doesn't trust, is an error, never a
release.
"""

import gzip
import hashlib
from typing import Dict, List
from urllib.error import HTTPError, URLError

import pytest

from al2023_ecs.patch import Release
from al2023_ecs.release import ReleaseLookupError, ReleaseRepository

BUCKET = "https://al2023-repos-us-west-1-de612dc2.s3.dualstack.us-west-1.amazonaws.com"
MIRROR_LIST = f"{BUCKET}/core/mirrors/latest/x86_64/mirror.list"
BASE = f"{BUCKET}/core/guids/0123abcd/x86_64/"


def _primary(packages: List[Dict[str, str]]) -> bytes:
    entries = "".join(
        f"""<package type="rpm">
  <name>{package['name']}</name>
  <arch>{package.get('arch', 'noarch')}</arch>
  <version epoch="0" ver="{package['ver']}" rel="0.amzn2023"/>
  <summary>s</summary>
</package>
"""
        for package in packages
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<metadata xmlns="http://linux.duke.edu/metadata/common" xmlns:rpm="http://linux.duke.edu/metadata/rpm" '
        f'packages="{len(packages)}">\n{entries}</metadata>\n'
    ).encode()


def _repomd(primary_href: str, checksum: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<repomd xmlns="http://linux.duke.edu/metadata/repo">
  <revision>1796330021</revision>
  <data type="filelists">
    <checksum type="sha256">{'0' * 64}</checksum>
    <location href="repodata/filelists.xml.gz"/>
  </data>
  <data type="primary">
    <checksum type="sha256">{checksum}</checksum>
    <location href="{primary_href}"/>
  </data>
</repomd>
""".encode()


class FakeRepository:
    """The URLs the reader fetches, and what each returns."""

    def __init__(self, packages: List[Dict[str, str]]):
        primary = gzip.compress(_primary(packages))
        self.responses: Dict[str, bytes] = {
            MIRROR_LIST: f"{BASE}\n".encode(),
            f"{BASE}repodata/repomd.xml": _repomd("repodata/primary.xml.gz", hashlib.sha256(primary).hexdigest()),
            f"{BASE}repodata/primary.xml.gz": primary,
        }
        self.errors: Dict[str, Exception] = {}
        self.fetched: List[str] = []

    def fetch(self, url: str) -> bytes:
        """Return the URL's body, or raise its error."""
        self.fetched.append(url)
        if url in self.errors:
            raise self.errors[url]
        if url not in self.responses:
            raise HTTPError(url, 404, "Not Found", {}, None)
        return self.responses[url]


RELEASES = [
    {"name": "system-release", "ver": "2023.9.20251208"},
    {"name": "system-release", "ver": "2023.12.20261127"},
    # 2023.12 sorts after 2023.9 by number, not as text.
    {"name": "system-release", "ver": "2023.12.20261204"},
    {"name": "system-release", "ver": "2023.10.20260105"},
    {"name": "kernel", "ver": "6.1.192", "arch": "x86_64"},
    # Another package whose version looks like a newer release.
    {"name": "amazon-linux-repo-cdn", "ver": "2023.12.20261231"},
]


def _repository(fake: FakeRepository) -> ReleaseRepository:
    return ReleaseRepository("us-west-1", "x86_64", fetch=fake.fetch)


def test_newest_release_from_primary_metadata():
    """The newest system-release of AL2023, by number, from the build region's latest repository."""
    fake = FakeRepository(RELEASES)
    assert _repository(fake).newest() == Release("2023.12.20261204")
    assert fake.fetched == [MIRROR_LIST, f"{BASE}repodata/repomd.xml", f"{BASE}repodata/primary.xml.gz"]


def test_mirror_list_of_the_region_and_architecture():
    """The mirror list is the one dnf reads on an instance in the build region, for the image's architecture."""
    assert ReleaseRepository("us-west-1", "x86_64").mirror_list_url == MIRROR_LIST
    assert ReleaseRepository("us-east-2", "x86_64").mirror_list_url == (
        "https://al2023-repos-us-east-2-de612dc2.s3.dualstack.us-east-2.amazonaws.com"
        "/core/mirrors/latest/x86_64/mirror.list"
    )


def test_unsupported_architecture():
    """An architecture without a repository mapping is refused at once."""
    with pytest.raises(ValueError, match="arm64"):
        ReleaseRepository("us-west-1", "arm64")


def test_other_major_versions_are_ignored():
    """A release of another Amazon Linux major version is no source of AL2023's security updates."""
    fake = FakeRepository([*RELEASES, {"name": "system-release", "ver": "2025.1.20261201"}])
    assert _repository(fake).newest() == Release("2023.12.20261204")


def test_mirror_list_comments_and_blank_lines():
    """The first URL in the mirror list is the repository; comments and blank lines are skipped."""
    fake = FakeRepository(RELEASES)
    fake.responses[MIRROR_LIST] = f"# mirrors\n\n{BASE.rstrip('/')}\n".encode()
    assert _repository(fake).newest() == Release("2023.12.20261204")


def test_uncompressed_primary():
    """Primary metadata that isn't compressed is read as it is."""
    fake = FakeRepository(RELEASES)
    primary = _primary(RELEASES)
    fake.responses[f"{BASE}repodata/repomd.xml"] = _repomd("repodata/primary.xml", hashlib.sha256(primary).hexdigest())
    fake.responses[f"{BASE}repodata/primary.xml"] = primary
    assert _repository(fake).newest() == Release("2023.12.20261204")


@pytest.mark.parametrize(
    "url",
    [MIRROR_LIST, f"{BASE}repodata/repomd.xml", f"{BASE}repodata/primary.xml.gz"],
    ids=["mirror list", "repomd", "primary"],
)
@pytest.mark.parametrize(
    "error",
    [HTTPError("u", 503, "Slow Down", {}, None), URLError("timed out"), TimeoutError("read timed out")],
    ids=["http error", "url error", "timeout"],
)
def test_unreachable_metadata_is_an_error(url, error):
    """A download that fails is an error, never a release."""
    fake = FakeRepository(RELEASES)
    fake.errors[url] = error
    with pytest.raises(ReleaseLookupError):
        _repository(fake).newest()


def test_checksum_mismatch():
    """Primary metadata whose checksum isn't repomd's is not read: it may be from another revision."""
    fake = FakeRepository(RELEASES)
    fake.responses[f"{BASE}repodata/primary.xml.gz"] = gzip.compress(
        _primary([{"name": "system-release", "ver": "2023.99.20991231"}])
    )
    with pytest.raises(ReleaseLookupError, match="checksum"):
        _repository(fake).newest()


@pytest.mark.parametrize(
    "mirror_list",
    [b"", b"# nothing here\n", b"http://insecure.example.com/repo/\n"],
    ids=["empty", "comments only", "not https"],
)
def test_mirror_list_without_a_repository(mirror_list):
    """A mirror list with no HTTPS URL names no repository."""
    fake = FakeRepository(RELEASES)
    fake.responses[MIRROR_LIST] = mirror_list
    with pytest.raises(ReleaseLookupError, match="mirror list"):
        _repository(fake).newest()


def test_repomd_without_primary():
    """A repomd.xml with no primary metadata is an error."""
    fake = FakeRepository(RELEASES)
    fake.responses[f"{BASE}repodata/repomd.xml"] = b'<repomd xmlns="http://linux.duke.edu/metadata/repo"/>'
    with pytest.raises(ReleaseLookupError, match="primary"):
        _repository(fake).newest()


@pytest.mark.parametrize(
    "body",
    [b"<repomd", b"not xml at all"],
    ids=["truncated", "garbage"],
)
def test_malformed_repomd(body):
    """repomd.xml that isn't XML is an error."""
    fake = FakeRepository(RELEASES)
    fake.responses[f"{BASE}repodata/repomd.xml"] = body
    with pytest.raises(ReleaseLookupError):
        _repository(fake).newest()


def test_malformed_primary():
    """Primary metadata that doesn't decompress is an error."""
    fake = FakeRepository(RELEASES)
    garbage = b"definitely not gzip"
    fake.responses[f"{BASE}repodata/repomd.xml"] = _repomd(
        "repodata/primary.xml.gz", hashlib.sha256(garbage).hexdigest()
    )
    fake.responses[f"{BASE}repodata/primary.xml.gz"] = garbage
    with pytest.raises(ReleaseLookupError):
        _repository(fake).newest()


def test_unsupported_compression():
    """Primary metadata in a compression this reader doesn't know is an error, not an empty answer."""
    fake = FakeRepository(RELEASES)
    body = b"zstd frame"
    fake.responses[f"{BASE}repodata/repomd.xml"] = _repomd("repodata/primary.xml.zst", hashlib.sha256(body).hexdigest())
    fake.responses[f"{BASE}repodata/primary.xml.zst"] = body
    with pytest.raises(ReleaseLookupError, match="zst"):
        _repository(fake).newest()


@pytest.mark.parametrize(
    "packages",
    [
        [{"name": "kernel", "ver": "6.1.192", "arch": "x86_64"}],
        [{"name": "system-release", "ver": "2025.1.20261201"}],
        [{"name": "system-release", "ver": "latest"}],
    ],
    ids=["no system-release", "other major only", "not a release version"],
)
def test_no_al2023_release(packages):
    """Metadata without an AL2023 system-release offers no release: an error, never a guess."""
    with pytest.raises(ReleaseLookupError, match="system-release"):
        _repository(FakeRepository(packages)).newest()
