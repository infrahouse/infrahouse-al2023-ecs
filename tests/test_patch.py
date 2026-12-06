"""
Tests for al2023_ecs.patch, the code that runs on the build instance.

The cases worth most here are the ones where the build must stop: an image that quietly carries the wrong
release, an upgraded Docker, a stale kernel or a pending security update is the failure this pipeline exists
to prevent. Each of those has a test that the build refuses to go on.

Packer runs this module with the build instance's python3 (3.9), so these tests also run on 3.9 in CI.
"""

import json
import os
import shlex
from typing import Dict, List, Optional, Sequence, Set, Tuple

import pytest

from al2023_ecs.patch import (
    EXCLUDED_PACKAGES,
    CommandResult,
    Dnf,
    PackageSet,
    PatchError,
    Release,
    ReleaseSelector,
    SecurityPatch,
    main,
)

BASE_RELEASE = "2023.12.20261119"
NEWEST_RELEASE = "2023.12.20261204"
OLD_KERNEL = "6.1.190-237.442.amzn2023.x86_64"
NEW_KERNEL = "6.1.192-240.417.amzn2023.x86_64"

# What `dnf --releasever=latest repoquery --queryformat %{version} system-release` printed on the base image.
OFFERED_RELEASES = "\n".join(
    ["2023.12.20261118", "2023.12.20261119", "2023.12.20261120", "2023.12.20261127", NEWEST_RELEASE]
)


# --- Release and ReleaseSelector ---


def test_release_orders_numerically():
    """A later date sorts later, and the minor version counts as a number, not text."""
    assert Release("2023.12.20261204") > Release("2023.12.20261127")
    assert Release("2023.10.20260101") > Release("2023.9.20261231")
    assert Release(BASE_RELEASE) == Release(BASE_RELEASE)
    assert str(Release(NEWEST_RELEASE)) == NEWEST_RELEASE


@pytest.mark.parametrize(
    "version", ["", "2023", "2023.12", "2023.12.2026120", "latest", " 2023.12.20261204", "2023.x.20261204"]
)
def test_release_rejects_what_is_not_a_release(version):
    """Anything but MAJOR.MINOR.YYYYMMDD is refused, so it can't reach --releasever."""
    with pytest.raises(ValueError, match="not an Amazon Linux release"):
        Release(version)


def test_selector_picks_the_newest_offered_release():
    """The newest release the latest repository offers wins, whatever order dnf prints them in."""
    shuffled = "\n".join(reversed(OFFERED_RELEASES.splitlines()))
    assert ReleaseSelector(Release(BASE_RELEASE)).newest(shuffled) == Release(NEWEST_RELEASE)


def test_selector_ignores_lines_that_are_not_releases():
    """dnf may print notices between the versions; they are skipped, not parsed."""
    output = "\n".join(
        [
            "Waiting for process with pid 1838 to finish.",
            "2023.12.20261127",
            "",
            "Last metadata expiration check: 0:00:08 ago on Sun Dec  6 01:01:16 2026.",
            NEWEST_RELEASE,
            NEWEST_RELEASE,
        ]
    )
    assert ReleaseSelector(Release(BASE_RELEASE)).newest(output) == Release(NEWEST_RELEASE)


def test_selector_stays_within_the_major_version():
    """A release of another major version (a future Amazon Linux) is an upgrade, never a security update."""
    output = OFFERED_RELEASES + "\n2025.0.20270101"
    assert ReleaseSelector(Release(BASE_RELEASE)).newest(output) == Release(NEWEST_RELEASE)


def test_selector_keeps_the_current_release_when_it_is_the_newest():
    """An up-to-date base image is patched with its own release's updates, not refused."""
    output = "\n".join(["2023.12.20261118", BASE_RELEASE])
    assert ReleaseSelector(Release(BASE_RELEASE)).newest(output) == Release(BASE_RELEASE)


def test_selector_refuses_an_empty_answer():
    """No release at all means the repository wasn't read; patching to "nothing" must not pass as up to date."""
    with pytest.raises(PatchError, match="offered no Amazon Linux 2023 release"):
        ReleaseSelector(Release(BASE_RELEASE)).newest("Error: Failed to download metadata for repo\n")


def test_selector_refuses_an_answer_older_than_the_base_image():
    """A repository that knows only older releases than the image's own is stale; the build must not trust it."""
    with pytest.raises(PatchError, match="older than the base image's release"):
        ReleaseSelector(Release(BASE_RELEASE)).newest("2023.12.20261118\n2023.11.20261231\n")


# --- Dnf command lines ---


def test_upgrade_is_security_only_for_the_selected_release():
    """The upgrade reads the selected release's repositories and takes only security updates."""
    command = Dnf(Release(NEWEST_RELEASE)).security_upgrade()
    assert command[0] == "dnf"
    assert f"--releasever={NEWEST_RELEASE}" in command
    assert "upgrade" in command
    assert "--security" in command


def test_upgrade_excludes_what_aws_tested_the_agent_with():
    """Docker, containerd, runc and ecs-init stay at the base image's versions: they are excluded by exact name."""
    assert EXCLUDED_PACKAGES == ("docker", "containerd", "runc", "ecs-init")
    command = Dnf(Release(NEWEST_RELEASE)).security_upgrade()
    for name in EXCLUDED_PACKAGES:
        assert f"--exclude={name}" in command
    # Exact names, not globs: a glob like docker* would also hold back any unrelated package that happens to match.
    assert not [arg for arg in command if arg.startswith("--exclude=") and "*" in arg]


def test_pending_check_excludes_the_same_packages():
    """The check that nothing is left pending must not count the packages held back on purpose."""
    dnf = Dnf(Release(NEWEST_RELEASE))
    upgrade_excludes = [arg for arg in dnf.security_upgrade() if arg.startswith("--exclude=")]
    check = dnf.pending_security_updates()
    assert "check-update" in check and "--security" in check
    assert [arg for arg in check if arg.startswith("--exclude=")] == upgrade_excludes


def test_release_lock_moves_system_release_only():
    """The release lock is the system-release package of the selected release, and nothing else."""
    command = Dnf(Release(NEWEST_RELEASE)).release_lock()
    assert command[-2:] == ["upgrade", "system-release"]
    assert f"--releasever={NEWEST_RELEASE}" in command
    assert "--security" not in command


@pytest.mark.parametrize(
    "command",
    [
        Dnf.offered_releases(),
        Dnf(Release(NEWEST_RELEASE)).security_upgrade(),
        Dnf(Release(NEWEST_RELEASE)).release_lock(),
        Dnf(Release(NEWEST_RELEASE)).pending_security_updates(),
        Dnf(Release(NEWEST_RELEASE)).newest_kernel(),
        Dnf.remove([f"kernel-{OLD_KERNEL}"]),
    ],
)
def test_every_dnf_call_fails_on_an_unreachable_repository(command):
    """
    AL2023's dnf.conf sets skip_if_unavailable=True: an unreachable repository is skipped and dnf exits 0.

    For this build that would be an upgrade that silently does nothing, then a check that finds nothing
    pending. Every call turns it off.
    """
    assert "--setopt=skip_if_unavailable=False" in command
    assert "--assumeyes" in command


def test_offered_releases_asks_the_latest_repository():
    """The newest release is read from the 'latest' repositories, which always carry the newest release."""
    command = Dnf.offered_releases()
    assert "--releasever=latest" in command
    assert command[-1] == "system-release"


# --- PackageSet ---


RPM_BEFORE = f"""\
docker x86_64 0:25.0.18-1.amzn2023.0.4
containerd x86_64 0:2.3.7-1.amzn2023.0.4
runc x86_64 0:1.4.3-1.amzn2023.0.3
ecs-init x86_64 0:1.108.3-1.amzn2023
glibc x86_64 0:2.34-231.amzn2023.0.5
openssl-libs x86_64 1:3.5.8-1.amzn2023.0.3
kernel x86_64 0:{OLD_KERNEL.rsplit('.', 1)[0]}
gpg-pubkey (none) 0:d832c631-6515c85e
"""


def test_package_set_parses_rpm_output():
    """Each line is name, arch and epoch:version-release; an installonly package may appear more than once."""
    packages = PackageSet.parse(RPM_BEFORE + "kernel x86_64 0:6.1.192-240.417.amzn2023\n")
    assert packages.versions("docker") == {"0:25.0.18-1.amzn2023.0.4"}
    assert packages.versions("kernel") == {"0:6.1.190-237.442.amzn2023", "0:6.1.192-240.417.amzn2023"}
    assert packages.versions("not-installed") == set()


def test_package_set_refuses_a_line_it_does_not_understand():
    """An rpm line in another shape means the query format broke; comparing on it would be meaningless."""
    with pytest.raises(PatchError, match="Unexpected rpm output"):
        PackageSet.parse("docker 25.0.18\n")


def test_package_set_reports_upgrades_additions_and_removals():
    """The before/after report shows each changed package once, with both versions."""
    before = PackageSet.parse(RPM_BEFORE)
    after = PackageSet.parse(
        RPM_BEFORE.replace("glibc x86_64 0:2.34-231.amzn2023.0.5", "glibc x86_64 0:2.34-231.amzn2023.0.7").replace(
            "kernel x86_64 0:6.1.190-237.442.amzn2023", "kernel x86_64 0:6.1.192-240.417.amzn2023"
        )
        + "libnew x86_64 0:1.0-1.amzn2023\n"
    )
    changes = {change.name: change for change in before.changes(after)}
    assert set(changes) == {"glibc", "kernel", "libnew"}
    assert changes["glibc"].before == ("0:2.34-231.amzn2023.0.5",)
    assert changes["glibc"].after == ("0:2.34-231.amzn2023.0.7",)
    assert changes["libnew"].before == ()
    assert changes["kernel"].as_dict() == {
        "package": "kernel",
        "arch": "x86_64",
        "before": "0:6.1.190-237.442.amzn2023",
        "after": "0:6.1.192-240.417.amzn2023",
    }


def test_package_set_round_trips_through_the_facts_file():
    """The verify phase rebuilds the 'before' snapshot from the JSON the apply phase wrote."""
    packages = PackageSet.parse(RPM_BEFORE)
    restored = PackageSet.from_dict(json.loads(json.dumps(packages.as_dict())))
    assert not packages.changes(restored)


# --- SecurityPatch ---


class FakeHost:  # pylint: disable=too-many-instance-attributes
    """
    A build instance, as far as SecurityPatch can see it.

    It answers the commands SecurityPatch runs from a small model of the host: installed packages, the
    release lock, the kernels and the boot loader's default. Tests break one part of the model at a time
    to show the build stops.
    """

    def __init__(self) -> None:
        self.commands: List[List[str]] = []
        self.installed: Dict[Tuple[str, str], Set[str]] = {}
        for line in RPM_BEFORE.splitlines():
            name, arch, evr = line.split()
            self.installed.setdefault((name, arch), set()).add(evr)
        self.releasever_value = BASE_RELEASE
        self.offered = OFFERED_RELEASES
        # What `dnf upgrade --security` does to the model: (name, arch) -> version it installs.
        self.security_updates: Dict[Tuple[str, str], str] = {
            ("glibc", "x86_64"): "0:2.34-231.amzn2023.0.7",
            ("openssl-libs", "x86_64"): "1:3.5.8-1.amzn2023.0.5",
        }
        self.kernel_update: Optional[str] = NEW_KERNEL
        self.newest_kernel_in_release = NEW_KERNEL
        self.default_kernel: Optional[str] = None  # set by the kernel install, as grubby would
        self.lock_moves = True
        self.pending_after_upgrade = ""
        self.running = OLD_KERNEL

    # --- the interface SecurityPatch uses ---

    def run(self, command: Sequence[str], allowed_exit_codes: Tuple[int, ...] = (0,), quiet: bool = False):
        """Answer one command from the model. *quiet* only affects logging on a real host."""
        del quiet
        command = list(command)
        self.commands.append(command)
        line = shlex.join(command)
        if command[:2] == ["rpm", "--query"] and "--all" in command:
            return CommandResult(0, self._rpm_qa())
        if command[:3] == ["rpm", "--query", "kernel"]:
            return CommandResult(0, "".join(f"{kernel}\n" for kernel in self._kernels()))
        if command == ["grubby", "--default-kernel"]:
            return CommandResult(0, f"/boot/vmlinuz-{self.default_kernel or OLD_KERNEL}\n")
        if command[0] == "dnf":
            return self._dnf(command, line, allowed_exit_codes)
        raise AssertionError(f"FakeHost doesn't know {line}")

    def releasever(self) -> str:
        """dnf's effective $releasever."""
        return self.releasever_value

    def running_kernel(self) -> str:
        """uname -r."""
        return self.running

    # --- the model ---

    def _dnf(self, command: List[str], line: str, allowed_exit_codes: Tuple[int, ...]) -> CommandResult:
        if "--releasever=latest" in command and "repoquery" in command:
            return CommandResult(0, self.offered + "\n")
        if "repoquery" in command and command[-1] == "kernel":
            return CommandResult(0, self.newest_kernel_in_release + "\n")
        if "upgrade" in command and "--security" in command:
            self._security_upgrade(command)
            return CommandResult(0, "Complete!\n")
        if command[-2:] == ["upgrade", "system-release"]:
            if self.lock_moves:
                self.releasever_value = _releasever(command)
            return CommandResult(0, "Complete!\n")
        if "check-update" in command:
            code = 100 if self.pending_after_upgrade else 0
            assert code in allowed_exit_codes, "SecurityPatch must accept check-update's 100 as data, not failure"
            return CommandResult(code, self.pending_after_upgrade)
        if "remove" in command:
            for spec in command[command.index("remove") + 1 :]:
                version = spec[len("kernel-") :].rsplit(".", 1)[0]
                self.installed[("kernel", "x86_64")].discard(f"0:{version}")
            return CommandResult(0, "Complete!\n")
        raise AssertionError(f"FakeHost doesn't know {line}")

    def _security_upgrade(self, command: List[str]) -> None:
        excluded = {arg.split("=", 1)[1] for arg in command if arg.startswith("--exclude=")}
        for (name, arch), version in self.security_updates.items():
            if name not in excluded:
                self.installed[(name, arch)] = {version}
        if self.kernel_update:
            self.installed[("kernel", "x86_64")].add("0:" + self.kernel_update.rsplit(".", 1)[0])
            self.default_kernel = self.kernel_update

    def _kernels(self) -> List[str]:
        return sorted(f"{evr.split(':', 1)[1]}.x86_64" for evr in self.installed[("kernel", "x86_64")])

    def _rpm_qa(self) -> str:
        return "".join(
            f"{name} {arch} {evr}\n" for (name, arch), versions in sorted(self.installed.items()) for evr in versions
        )


@pytest.fixture(name="host")
def fixture_host() -> FakeHost:
    """A base ECS image one release behind, whose newest release has a kernel and two security updates."""
    return FakeHost()


@pytest.fixture(name="facts_path")
def fixture_facts_path(tmp_path) -> str:
    """Where the phases write their facts."""
    return str(tmp_path / "facts.json")


def test_apply_patches_to_the_newest_release(host, facts_path):
    """The happy path: newest release selected, security updates applied, lock moved, kernel set as default."""
    facts = SecurityPatch(host, facts_path).apply()

    assert facts["base_release"] == BASE_RELEASE
    assert facts["al2023_release"] == NEWEST_RELEASE
    assert facts["kernel"] == NEW_KERNEL
    assert facts["excluded_packages"] == {
        "docker": "0:25.0.18-1.amzn2023.0.4",
        "containerd": "0:2.3.7-1.amzn2023.0.4",
        "runc": "0:1.4.3-1.amzn2023.0.3",
        "ecs-init": "0:1.108.3-1.amzn2023",
    }
    with open(facts_path, encoding="utf-8") as facts_file:
        assert json.load(facts_file) == facts
    # Packer downloads the facts as the SSH user, not as root.
    assert os.stat(facts_path).st_mode & 0o777 == 0o644

    upgrades = [command for command in host.commands if "upgrade" in command and "--security" in command]
    assert len(upgrades) == 1
    assert f"--releasever={NEWEST_RELEASE}" in upgrades[0]
    assert all(f"--exclude={name}" in upgrades[0] for name in EXCLUDED_PACKAGES)


def test_apply_moves_the_release_lock_after_the_upgrade(host, facts_path):
    """The lock moves once the updates are in, so a failed upgrade never leaves a host claiming the new release."""
    SecurityPatch(host, facts_path).apply()
    dnf_steps = [command for command in host.commands if command[0] == "dnf" and "upgrade" in command]
    assert "--security" in dnf_steps[0]
    assert dnf_steps[1][-1] == "system-release"


def test_apply_stops_when_an_excluded_package_is_missing(host, facts_path):
    """If AWS renames or drops one of them, the exclude list protects nothing; the build must say so."""
    del host.installed[("containerd", "x86_64")]
    with pytest.raises(PatchError, match="containerd"):
        SecurityPatch(host, facts_path).apply()
    assert not [command for command in host.commands if "upgrade" in command]
    assert not os.path.exists(facts_path)


def test_apply_stops_when_an_excluded_package_changed(host, facts_path):
    """Whatever made dnf replace Docker anyway, an image with a Docker AWS didn't test is not published."""
    host.security_updates[("docker", "x86_64")] = "0:25.0.20-1.amzn2023.0.1"
    host.run = _ignoring_excludes(host.run)
    with pytest.raises(PatchError, match="docker: 0:25.0.18-1.amzn2023.0.4 -> 0:25.0.20-1.amzn2023.0.1"):
        SecurityPatch(host, facts_path).apply()


def test_apply_stops_when_the_release_lock_did_not_move(host, facts_path):
    """A host must not report the base release while it runs the newer release's packages."""
    host.lock_moves = False
    with pytest.raises(PatchError, match=f"release lock is {BASE_RELEASE}, not {NEWEST_RELEASE}"):
        SecurityPatch(host, facts_path).apply()


def test_apply_stops_when_security_updates_are_still_pending(host, facts_path):
    """After the upgrade, the selected release must have no security update left for this image."""
    host.pending_after_upgrade = "sqlite-libs.x86_64  3.40.0-1.amzn2023.0.10  amazonlinux\n"
    with pytest.raises(PatchError, match="sqlite-libs"):
        SecurityPatch(host, facts_path).apply()


def test_apply_stops_when_the_release_kernel_was_not_installed(host, facts_path):
    """A release kernel without a security advisory isn't taken by --security; the build refuses a stale kernel."""
    host.kernel_update = None
    with pytest.raises(PatchError, match=f"ships kernel {NEW_KERNEL}"):
        SecurityPatch(host, facts_path).apply()


def test_apply_stops_when_the_boot_loader_default_is_not_the_patched_kernel(host, facts_path):
    """The image must boot the patched kernel by default, not merely carry it."""
    original = host._security_upgrade  # pylint: disable=protected-access

    def upgrade_without_default(command):
        original(command)
        host.default_kernel = OLD_KERNEL

    host._security_upgrade = upgrade_without_default  # pylint: disable=protected-access
    with pytest.raises(PatchError, match="default"):
        SecurityPatch(host, facts_path).apply()


def test_apply_on_an_up_to_date_base_image(host, facts_path):
    """When the base image is already on the newest release, the build still runs and checks everything."""
    host.offered = BASE_RELEASE
    host.security_updates = {}
    host.kernel_update = None
    host.newest_kernel_in_release = OLD_KERNEL
    host.default_kernel = OLD_KERNEL

    facts = SecurityPatch(host, facts_path).apply()

    assert facts["al2023_release"] == BASE_RELEASE
    assert facts["kernel"] == OLD_KERNEL
    assert host.releasever() == BASE_RELEASE


def test_verify_boot_removes_the_kernels_the_image_no_longer_boots(host, facts_path):
    """After the reboot into the patched kernel, the old one goes, and the report shows the kernel change."""
    SecurityPatch(host, facts_path).apply()
    host.running = NEW_KERNEL

    facts = SecurityPatch(host, facts_path).verify_boot()

    assert host._kernels() == [NEW_KERNEL]  # pylint: disable=protected-access
    removals = [command for command in host.commands if "remove" in command]
    assert removals[0][-1] == f"kernel-{OLD_KERNEL}"
    changes = {change["package"]: change for change in facts["changes"]}
    assert changes["kernel"]["before"] == "0:6.1.190-237.442.amzn2023"
    assert changes["kernel"]["after"] == "0:6.1.192-240.417.amzn2023"
    assert changes["glibc"]["after"] == "0:2.34-231.amzn2023.0.7"
    assert not set(changes) & set(EXCLUDED_PACKAGES)


def test_verify_boot_stops_when_the_instance_runs_the_old_kernel(host, facts_path):
    """Booting the base image's kernel after the reboot means the image wouldn't boot the patched one either."""
    SecurityPatch(host, facts_path).apply()
    host.running = OLD_KERNEL
    with pytest.raises(PatchError, match=f"booted kernel {OLD_KERNEL}, not the patched {NEW_KERNEL}"):
        SecurityPatch(host, facts_path).verify_boot()
    assert not [command for command in host.commands if "remove" in command]


def test_verify_boot_keeps_the_only_kernel(host, facts_path):
    """With no kernel update, there is nothing to remove."""
    host.kernel_update = None
    host.newest_kernel_in_release = OLD_KERNEL
    host.default_kernel = OLD_KERNEL
    SecurityPatch(host, facts_path).apply()
    SecurityPatch(host, facts_path).verify_boot()
    assert not [command for command in host.commands if "remove" in command]


def test_main_rejects_an_unknown_phase(facts_path):
    """The command line takes only the two phases Packer runs."""
    with pytest.raises(SystemExit):
        main(["upgrade", "--facts", facts_path])


def _releasever(command: List[str]) -> str:
    """The --releasever a dnf command line asks for."""
    (value,) = [arg.split("=", 1)[1] for arg in command if arg.startswith("--releasever=")]
    return value


def _ignoring_excludes(run):
    """Make the fake dnf ignore --exclude, as a broken dnf or a renamed package would."""

    def wrapper(command, allowed_exit_codes=(0,), quiet=False):
        return run([arg for arg in command if not arg.startswith("--exclude=")], allowed_exit_codes, quiet)

    return wrapper
