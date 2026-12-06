#!/usr/bin/env python3
"""
Apply the newest Amazon Linux 2023 release's security updates on the build instance, and prove the result.

Packer uploads this file to the build instance and runs it there as root, with the instance's own
``python3`` (3.9 on AL2023). It has nothing from this repository or from PyPI: only the standard library
and the ``dnf`` module the instance ships. That is why it imports nothing from the package it sits in,
and uses :mod:`argparse` and :mod:`logging` rather than click and infrahouse-core.

Packer runs it twice (see ``provision.sh``):

``apply``, before a reboot
    Select the newest release, apply its security updates except :data:`EXCLUDED_PACKAGES`, move the
    release lock to it, and check the result.
``verify-boot``, after the reboot
    Check the instance booted the patched kernel, remove the kernels it no longer boots, and record
    what changed.

Both write what they found to a JSON file. Packer downloads it, and ``packer-build.py`` tags the image
from it.
"""

import argparse
import functools
import json
import logging
import os
import re
import subprocess
import sys
from typing import Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

LOG = logging.getLogger("al2023_patch")

#: Packages the upgrade holds at the base image's versions. AWS tests its ECS agent against these exact
#: versions of the container runtime and ecs-init; the project plan keeps them. Exact package names, as
#: AWS's image installs them: a glob like ``docker*`` would also hold back unrelated packages.
EXCLUDED_PACKAGES = ("docker", "containerd", "runc", "ecs-init")

#: The kernel package of AWS's ECS image (the 6.1 line).
KERNEL_PACKAGE = "kernel"

#: dnf takes ``$releasever`` from the ``system-release(releasever)`` this package provides: it is the
#: release lock that decides which release's repositories the host reads.
RELEASE_LOCK_PACKAGE = "system-release"

#: ``dnf check-update`` exits 100 when updates are available. That is an answer, not a failure.
UPDATES_AVAILABLE = 100


class PatchError(RuntimeError):
    """The image would not be what the pipeline promises, so the build must stop."""


class CommandResult(NamedTuple):
    """What a command printed to stdout, and how it exited."""

    exit_code: int
    stdout: str


@functools.total_ordering
class Release:
    """
    An Amazon Linux release version, such as ``2023.12.20261204``.

    Compares numerically, field by field: ``2023.10.x`` is newer than ``2023.9.x``.

    :param version: The version, as ``dnf --releasever`` takes it.
    :raises ValueError: When *version* isn't MAJOR.MINOR.YYYYMMDD.
    """

    _PATTERN = re.compile(r"^(?P<major>\d{4})\.(?P<minor>\d+)\.(?P<date>\d{8})$")

    def __init__(self, version: str):
        match = self._PATTERN.match(version)
        if match is None:
            raise ValueError(f"{version!r} is not an Amazon Linux release version, like 2023.12.20261204")
        self._version = version
        self._key = (int(match["major"]), int(match["minor"]), int(match["date"]))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Release):
            return NotImplemented
        return self._key == other._key

    def __hash__(self) -> int:
        return hash(self._key)

    def __lt__(self, other: "Release") -> bool:
        return self._key < other._key

    def __repr__(self) -> str:
        return f"Release({self._version!r})"

    def __str__(self) -> str:
        return self._version

    # --- Public properties ---

    @property
    def major(self) -> int:
        """
        The major version: 2023 for AL2023.

        :return: The first field of the version.
        """
        return self._key[0]

    # --- Public methods ---

    @classmethod
    def parse_all(cls, text: str) -> List["Release"]:
        """
        Every line of *text* that is a release version, in order. Other lines are skipped.

        :param text: Command output, one version per line, possibly with notices between them.
        :return: The releases found.
        """
        releases = []
        for line in text.splitlines():
            candidate = line.strip()
            if cls._PATTERN.match(candidate):
                releases.append(cls(candidate))
        return releases


class ReleaseSelector:
    """
    Choose the release whose security updates the build applies: the newest of the image's major version.

    :param current: The base image's release.
    """

    def __init__(self, current: Release):
        self._current = current

    def newest(self, offered: str) -> Release:
        """
        Pick the newest release of the current major version from the versions the ``latest`` repository offers.

        A release of another major version is an upgrade to a different Amazon Linux, never a source of
        security updates for this one, so it's ignored.

        :param offered: Output of :meth:`Dnf.offered_releases`: one ``system-release`` version per line.
        :return: The newest release offered; the current one when it is the newest.
        :raises PatchError: When no release of the current major version is offered at all, or the newest
            offered is older than the base image's own release. Either means the answer can't be trusted.
        """
        candidates = [release for release in Release.parse_all(offered) if release.major == self._current.major]
        if not candidates:
            raise PatchError(
                f"The latest repository offered no Amazon Linux {self._current.major} release. dnf said:\n{offered}"
            )
        newest = max(candidates)
        if newest < self._current:
            raise PatchError(
                f"The newest release offered, {newest}, is older than the base image's release {self._current}: "
                "the repository answer is stale."
            )
        return newest


class Dnf:
    """
    The dnf command lines the build runs.

    Every command sets ``skip_if_unavailable=False``. AL2023's ``/etc/dnf/dnf.conf`` sets it to True, so an
    unreachable repository is skipped with a warning and dnf exits 0. For this build that would be an
    upgrade that silently does nothing, followed by a check that finds nothing pending.

    :param release: The release whose repositories the commands read.
    """

    _BASE = ("dnf", "--assumeyes", "--setopt=skip_if_unavailable=False")

    def __init__(self, release: Release):
        self._release = release

    # --- Public methods ---

    @staticmethod
    def excludes() -> List[str]:
        """
        The options that hold :data:`EXCLUDED_PACKAGES` back.

        :return: One ``--exclude`` per package.
        """
        return [f"--exclude={name}" for name in EXCLUDED_PACKAGES]

    def newest_kernel(self) -> List[str]:
        """
        Ask for the newest kernel the release ships.

        :return: A ``dnf repoquery`` command that prints it as ``uname -r`` would.
        """
        return [
            *self._for_release(),
            "repoquery",
            "--latest-limit=1",
            "--queryformat",
            "%{version}-%{release}.%{arch}",
            KERNEL_PACKAGE,
        ]

    @classmethod
    def offered_releases(cls) -> List[str]:
        """
        Ask the ``latest`` repositories which releases exist.

        ``latest`` always points at the newest release, and its repositories carry the ``system-release``
        package of every release so far, versioned as the release.

        :return: A ``dnf repoquery`` command that prints one release version per line.
        """
        return [
            *cls._BASE,
            "--refresh",
            "--releasever=latest",
            "repoquery",
            "--queryformat",
            "%{version}",
            RELEASE_LOCK_PACKAGE,
        ]

    def pending_security_updates(self) -> List[str]:
        """
        Ask whether the release still has security updates for this host, not counting the excluded packages.

        :return: A ``dnf check-update`` command; it exits 100 when updates are pending.
        """
        return [*self._for_release(), "check-update", "--security", *self.excludes()]

    def release_lock(self) -> List[str]:
        """
        Move the release lock to the release.

        :return: A ``dnf upgrade`` of the ``system-release`` package alone.
        """
        return [*self._for_release(), "upgrade", RELEASE_LOCK_PACKAGE]

    @classmethod
    def remove(cls, packages: Sequence[str]) -> List[str]:
        """
        Remove installed packages.

        :param packages: Package specs, such as ``kernel-6.1.190-237.442.amzn2023.x86_64``.
        :return: A ``dnf remove`` command.
        """
        return [*cls._BASE, "remove", *packages]

    def security_upgrade(self) -> List[str]:
        """
        Apply the release's security updates, holding back :data:`EXCLUDED_PACKAGES`.

        :return: A ``dnf upgrade --security`` command.
        """
        return [*self._for_release(), "upgrade", "--security", *self.excludes()]

    # --- Private methods ---

    def _for_release(self) -> List[str]:
        return [*self._BASE, f"--releasever={self._release}"]


class PackageChange(NamedTuple):
    """One package whose installed versions differ between two :class:`PackageSet` snapshots."""

    name: str
    arch: str
    before: Tuple[str, ...]
    after: Tuple[str, ...]

    def as_dict(self) -> Dict[str, str]:
        """
        The change as the facts file records it.

        :return: Package, arch, and the versions before and after, comma-separated; empty when absent.
        """
        return {
            "package": self.name,
            "arch": self.arch,
            "before": ", ".join(self.before),
            "after": ", ".join(self.after),
        }


class PackageSet:
    """
    The packages installed on the host, as rpm reports them.

    Installonly packages such as the kernel can have several versions installed at once, so each name and
    arch maps to a set of ``epoch:version-release`` strings.

    :param packages: ``(name, arch)`` to installed versions.
    """

    #: The rpm query whose output :meth:`parse` reads.
    QUERY = ("rpm", "--query", "--all", "--queryformat", "%{NAME} %{ARCH} %{EPOCHNUM}:%{VERSION}-%{RELEASE}\\n")

    def __init__(self, packages: Dict[Tuple[str, str], Set[str]]):
        self._packages = packages

    # --- Public properties ---

    @property
    def packages(self) -> Dict[Tuple[str, str], Set[str]]:
        """
        :return: ``(name, arch)`` to installed versions; a copy.
        """
        return {key: set(versions) for key, versions in self._packages.items()}

    # --- Public methods ---

    def as_dict(self) -> Dict[str, List[str]]:
        """
        The set in a JSON-friendly shape, for the facts file.

        :return: ``"name arch"`` to sorted versions.
        """
        return {f"{name} {arch}": sorted(versions) for (name, arch), versions in sorted(self._packages.items())}

    def changes(self, after: "PackageSet") -> List[PackageChange]:
        """
        What differs between this snapshot and a later one.

        :param after: The later snapshot.
        :return: One change per package whose versions differ, sorted by name and arch.
        """
        changes = []
        later = after.packages
        for key in sorted(set(self._packages) | set(later)):
            before_versions = self._packages.get(key, set())
            after_versions = later.get(key, set())
            if before_versions != after_versions:
                changes.append(
                    PackageChange(key[0], key[1], tuple(sorted(before_versions)), tuple(sorted(after_versions)))
                )
        return changes

    @classmethod
    def from_dict(cls, data: Dict[str, List[str]]) -> "PackageSet":
        """
        Rebuild a snapshot from :meth:`as_dict`'s shape.

        :param data: What :meth:`as_dict` returned, after a JSON round trip.
        :return: The snapshot.
        """
        packages: Dict[Tuple[str, str], Set[str]] = {}
        for key, versions in data.items():
            name, arch = key.split(" ", 1)
            packages[(name, arch)] = set(versions)
        return cls(packages)

    @classmethod
    def parse(cls, text: str) -> "PackageSet":
        """
        Read the output of :data:`QUERY`.

        :param text: One ``name arch epoch:version-release`` line per installed package.
        :return: The snapshot.
        :raises PatchError: On a line of any other shape: the query format broke, and a comparison built on
            it would be meaningless.
        """
        packages: Dict[Tuple[str, str], Set[str]] = {}
        for line in text.splitlines():
            if not line.strip():
                continue
            fields = line.split()
            if len(fields) != 3:
                raise PatchError(f"Unexpected rpm output line: {line!r}")
            name, arch, version = fields
            packages.setdefault((name, arch), set()).add(version)
        return cls(packages)

    def versions(self, name: str) -> Set[str]:
        """
        The installed versions of a package, across architectures.

        :param name: Exact package name.
        :return: Its ``epoch:version-release`` strings; empty when it isn't installed.
        """
        found: Set[str] = set()
        for (package, _), versions in self._packages.items():
            if package == name:
                found |= versions
        return found


class System:
    """The build instance: the only class here that runs commands or reads the host."""

    # --- Public methods ---

    @staticmethod
    def releasever() -> str:
        """
        dnf's effective ``$releasever``: the release whose repositories a plain ``dnf`` call reads.

        Asked of dnf itself rather than read from a file, so it is right however it was set.

        :return: The release version.
        """
        import dnf  # pylint: disable=import-outside-toplevel,import-error

        base = dnf.Base()
        try:
            base.conf.read()
            return base.conf.releasever
        finally:
            base.close()

    @staticmethod
    def run(command: Sequence[str], allowed_exit_codes: Tuple[int, ...] = (0,), quiet: bool = False) -> CommandResult:
        """
        Run a command; its stderr goes straight to the build log.

        :param command: The command and its arguments.
        :param allowed_exit_codes: Exit codes that are answers rather than failures.
        :param quiet: Don't copy stdout to the log (for long listings such as ``rpm -qa``).
        :return: The exit code and stdout.
        :raises subprocess.CalledProcessError: On any other exit code.
        """
        LOG.info("Running: %s", " ".join(command))
        result = subprocess.run(list(command), stdout=subprocess.PIPE, universal_newlines=True, check=False)
        if not quiet and result.stdout:
            LOG.info("%s", result.stdout.rstrip())
        if result.returncode not in allowed_exit_codes:
            raise subprocess.CalledProcessError(result.returncode, list(command), output=result.stdout)
        return CommandResult(result.returncode, result.stdout)

    @staticmethod
    def running_kernel() -> str:
        """
        The kernel the instance runs now.

        :return: What ``uname -r`` prints.
        """
        return os.uname().release


class SecurityPatch:
    """
    Apply one release's security updates and prove what the image will be.

    :param system: The host to act on.
    :param facts_path: The JSON file the phases record their findings in.
    """

    def __init__(self, system: System, facts_path: str):
        self._system = system
        self._facts_path = facts_path

    # --- Public methods ---

    def apply(self) -> Dict[str, object]:
        """
        The phase before the reboot: patch to the newest release and check the result.

        :return: The facts written to the facts file.
        :raises PatchError: When the image would not hold the release's security updates, would carry
            changed excluded packages, would report another release, or would not boot the release's kernel.
        """
        base_release = Release(self._system.releasever())
        release = ReleaseSelector(base_release).newest(self._system.run(Dnf.offered_releases()).stdout)
        LOG.info("Base image release: %s. Applying the security updates of %s.", base_release, release)
        dnf = Dnf(release)

        before = self._installed()
        excluded = self._excluded_versions(before)
        self._system.run(dnf.security_upgrade())
        # After the upgrade, not before: a failed upgrade must not leave a host claiming the new release.
        self._system.run(dnf.release_lock())

        self._check_excluded_unchanged(excluded, self._installed())
        self._check_release_lock(release)
        self._check_nothing_pending(dnf, release)
        kernel = self._check_kernel(dnf, release)

        facts: Dict[str, object] = {
            "base_release": str(base_release),
            "al2023_release": str(release),
            "kernel": kernel,
            "excluded_packages": excluded,
            "installed_before": before.as_dict(),
        }
        self._write(facts)
        return facts

    def verify_boot(self) -> Dict[str, object]:
        """
        The phase after the reboot: the patched kernel is what boots, and the only kernel left.

        Old kernels are removed once the patched one is proven to boot: a kernel the image never boots
        still shows up, with its CVEs, to anything that reads the package database.

        :return: The facts, now with the before/after package changes.
        :raises PatchError: When the instance didn't boot the patched kernel, or kernels remain that it
            doesn't run.
        """
        facts = self._read()
        patched = facts["kernel"]
        running = self._system.running_kernel()
        if running != patched:
            raise PatchError(
                f"The instance booted kernel {running}, not the patched {patched}: "
                "the image would not boot the patched kernel by default."
            )
        stale = [kernel for kernel in self._kernels() if kernel != running]
        if stale:
            LOG.info("Removing the kernels the image no longer boots: %s", ", ".join(stale))
            self._system.run(Dnf.remove([f"{KERNEL_PACKAGE}-{kernel}" for kernel in stale]))
        remaining = self._kernels()
        if remaining != [running]:
            raise PatchError(f"Kernels installed after the cleanup: {remaining}; expected only {running}.")

        before = PackageSet.from_dict(facts["installed_before"])
        facts["changes"] = [change.as_dict() for change in before.changes(self._installed())]
        self._write(facts)
        return facts

    # --- Private methods ---

    def _check_excluded_unchanged(self, excluded: Dict[str, str], after: PackageSet) -> None:
        changed = []
        for name, version in excluded.items():
            now = ", ".join(sorted(after.versions(name)))
            if now != version:
                changed.append(f"{name}: {version} -> {now or 'removed'}")
        if changed:
            raise PatchError(
                "The upgrade changed packages it must leave at the base image's versions:\n" + "\n".join(changed)
            )

    def _check_kernel(self, dnf: Dnf, release: Release) -> str:
        newest = self._system.run(dnf.newest_kernel()).stdout.split()
        if len(newest) != 1:
            raise PatchError(f"Expected one newest kernel in release {release}, dnf said: {newest}")
        kernel = newest[0]
        installed = self._kernels()
        if kernel not in installed:
            raise PatchError(
                f"Release {release} ships kernel {kernel}, but the security upgrade left {', '.join(installed)}. "
                "The image would carry an older kernel than the release."
            )
        default = self._system.run(["grubby", "--default-kernel"]).stdout.strip()
        if default != f"/boot/vmlinuz-{kernel}":
            raise PatchError(f"The boot loader's default is {default}, not the patched kernel {kernel}.")
        return kernel

    def _check_nothing_pending(self, dnf: Dnf, release: Release) -> None:
        result = self._system.run(dnf.pending_security_updates(), allowed_exit_codes=(0, UPDATES_AVAILABLE))
        if result.exit_code == UPDATES_AVAILABLE:
            raise PatchError(f"Security updates of {release} are still pending after the upgrade:\n{result.stdout}")

    def _check_release_lock(self, release: Release) -> None:
        lock = self._system.releasever()
        if lock != str(release):
            raise PatchError(
                f"The release lock is {lock}, not {release}: a host from this image would report an older "
                "release than the packages it runs."
            )

    @staticmethod
    def _excluded_versions(installed: PackageSet) -> Dict[str, str]:
        versions = {}
        missing = []
        for name in EXCLUDED_PACKAGES:
            found = installed.versions(name)
            if found:
                versions[name] = ", ".join(sorted(found))
            else:
                missing.append(name)
        if missing:
            raise PatchError(
                f"The base image has no {', '.join(missing)}. The exclude list no longer names the packages AWS "
                "installs, so it would protect nothing: check the base image's package names."
            )
        return versions

    def _installed(self) -> PackageSet:
        return PackageSet.parse(self._system.run(PackageSet.QUERY, quiet=True).stdout)

    def _kernels(self) -> List[str]:
        query = ["rpm", "--query", KERNEL_PACKAGE, "--queryformat", "%{VERSION}-%{RELEASE}.%{ARCH}\\n"]
        return sorted(self._system.run(query, quiet=True).stdout.split())

    def _read(self) -> Dict:
        with open(self._facts_path, encoding="utf-8") as facts_file:
            return json.load(facts_file)

    def _write(self, facts: Dict[str, object]) -> None:
        with open(self._facts_path, "w", encoding="utf-8") as facts_file:
            json.dump(facts, facts_file, indent=2, sort_keys=True)
        # Packer downloads the file as the SSH user, not as root.
        os.chmod(self._facts_path, 0o644)


def main(argv: Optional[Sequence[str]] = None) -> None:
    """
    Run one phase.

    :param argv: Command-line arguments; ``sys.argv[1:]`` when None.
    """
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("phase", choices=("apply", "verify-boot"))
    parser.add_argument("--facts", required=True, help="JSON file to record the findings in")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s", stream=sys.stdout)
    patch = SecurityPatch(System(), args.facts)
    if args.phase == "apply":
        patch.apply()
    else:
        patch.verify_boot()


if __name__ == "__main__":
    main()
