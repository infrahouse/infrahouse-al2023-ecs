"""
Tests for provision.sh: the ECS agent's container is gone before the image is made, and the build instance's private
keys are overwritten before their files are deleted, or the phase fails.

Sourced, the script only defines its functions. Commands are shell functions here, which bash prefers to programs, or
work on a temporary directory: nothing runs on the host.
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Tuple

import pytest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "provision.sh")
QUERY = "docker container ls --all --quiet --filter name=ecs-agent"
STOP_DOCKER = "systemctl stop docker.socket docker containerd"


def _remove_ecs_state(containers: str = "", query_status: int = 0, removal_status: int = 0) -> Tuple[int, List[str]]:
    """
    Run remove_ecs_state with a Docker that lists *containers*.

    :return: Its exit status, and the commands it ran.
    """
    script = f"""
        source '{SCRIPT}'
        set +x
        log() {{ echo "$*" >&3; }}
        systemctl() {{ log "systemctl $*"; }}
        rm() {{ log "rm $*"; }}
        docker() {{
            log "docker $*"
            case "$1" in
                container) printf '{containers}'; return {query_status} ;;
                rm) return {removal_status} ;;
            esac
        }}
        remove_ecs_state
    """
    result = subprocess.run(
        ["bash", "-c", f"exec 3>&1 1>&2\n{script}"], capture_output=True, text=True, timeout=30, check=False
    )
    return result.returncode, result.stdout.splitlines()


def test_container_is_removed_before_docker_stops() -> None:
    """The agent's container goes, by its ID, while Docker still runs; then the state on the disk."""
    status, commands = _remove_ecs_state(r"0a1b2c3d4e5f\n")
    assert status == 0
    assert commands[:4] == ["systemctl stop ecs", QUERY, "docker rm --force 0a1b2c3d4e5f", STOP_DOCKER]
    assert any(command.startswith("rm -rf /var/lib/ecs/data/") for command in commands[4:])


def test_every_matching_container_is_removed() -> None:
    """More than one match: each of them goes."""
    status, commands = _remove_ecs_state(r"0a1b2c3d4e5f\n1a2b3c4d5e6f\n")
    assert status == 0
    assert commands[2:4] == ["docker rm --force 0a1b2c3d4e5f", "docker rm --force 1a2b3c4d5e6f"]


def test_no_container_is_no_error() -> None:
    """Docker answered, and has no such container: nothing to remove, and the cleanup goes on."""
    status, commands = _remove_ecs_state()
    assert status == 0
    assert commands[:3] == ["systemctl stop ecs", QUERY, STOP_DOCKER]


@pytest.mark.parametrize("containers", ["", r"0a1b2c3d4e5f\n"])
def test_failed_query_fails_the_cleanup(containers: str) -> None:
    """A daemon that doesn't answer says nothing about the container: the phase fails, and nothing more runs."""
    status, commands = _remove_ecs_state(containers, query_status=1)
    assert status != 0
    assert commands == ["systemctl stop ecs", QUERY]


def test_failed_removal_fails_the_cleanup() -> None:
    """A container that can't be removed stays on the disk: the phase fails."""
    status, commands = _remove_ecs_state(r"0a1b2c3d4e5f\n1a2b3c4d5e6f\n", removal_status=1)
    assert status != 0
    assert commands == ["systemctl stop ecs", QUERY, "docker rm --force 0a1b2c3d4e5f"]


def _run(script: str, directory: Path, shred_status: int = 0) -> Tuple[int, List[str]]:
    """
    Run functions of provision.sh with a shred that logs each file, and whether its content was still there.

    :param script: What to run after the script is sourced. Its lines on file descriptor 3 are the log.
    :param directory: A temporary directory, for the stand-in.
    :param shred_status: Exit status of shred.
    :return: The exit status, and the log.
    """
    programs = directory / "programs"
    programs.mkdir()
    shred = programs / "shred"
    shred.write_text(
        f"""#!/usr/bin/env bash
[[ "$1" == --iterations=1 ]] || exit 64
shift
for file in "$@"; do
    echo "shred $file: $(cat "$file")" >&3
    echo overwritten > "$file"
done
exit {shred_status}
"""
    )
    shred.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", f"exec 3>&1 1>&2\nsource '{SCRIPT}'\nset +x\n{script}"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={**os.environ, "PATH": f"{programs}:{os.environ['PATH']}"},
    )
    return result.returncode, result.stdout.splitlines()


def _ssm_state(directory: Path) -> Tuple[Path, str]:
    """
    Lay out a disk with the SSM agent's state.

    :param directory: A temporary directory.
    :return: The disk, and a script that runs remove_ssm_state on it, with stand-ins for what needs root.
    """
    disk = directory / "disk"
    for name, text in {"state/Vault/Store/EC2RegistrationKey": "a key", "logs/agent.log": "a log"}.items():
        path = disk / name
        path.parent.mkdir(parents=True)
        path.write_text(text)
    (directory / "memory").mkdir()
    return (
        disk,
        f"""
        SSM_DIRECTORIES=(/state /logs)
        SSM_UNIT_OVERRIDES='{directory}/overrides'
        mktemp() {{ echo '{disk}'; }}
        mount() {{ echo "mount $*" >&3; }}
        umount() {{ :; }}
        systemctl() {{ :; }}
        mountpoint() {{ return 1; }}
        cp() {{ echo "copy of ${{2#"{disk}"}}: $(find "$2" -type f -exec cat {{}} +)" >&3; }}
        remove_ssm_state
    """,
    )


def test_ssm_state_is_overwritten_on_the_disk_then_deleted(tmp_path: Path) -> None:
    """The agent gets its copy in memory first. Then each file is overwritten under the mounts, and deleted."""
    disk, script = _ssm_state(tmp_path)
    status, log = _run(script, tmp_path)
    assert status == 0
    assert [line for line in log if not line.startswith("mount ")] == [
        "copy of /state/.: a key",
        f"shred {disk}/state/Vault/Store/EC2RegistrationKey: a key",
        "copy of /logs/.: a log",
        f"shred {disk}/logs/agent.log: a log",
    ]
    assert sorted(path.name for path in disk.rglob("*")) == ["logs", "state"]


def test_failed_overwrite_of_the_ssm_state_fails_the_cleanup(tmp_path: Path) -> None:
    """A key that can't be overwritten would be in the image: the phase fails, and doesn't hide it by deleting."""
    disk, script = _ssm_state(tmp_path)
    status, _ = _run(script, tmp_path, shred_status=1)
    assert status != 0
    assert (disk / "state/Vault/Store/EC2RegistrationKey").exists()


def _instance_identity(directory: Path) -> Tuple[Path, str]:
    """
    Lay out a directory with SSH host keys.

    :param directory: A temporary directory.
    :return: It, and a script that runs remove_instance_identity on it. rm only logs: other paths are the host's.
    """
    ssh = directory / "ssh"
    ssh.mkdir()
    for name in ("ssh_host_ed25519_key", "ssh_host_ed25519_key.pub", "ssh_host_ecdsa_key", "sshd_config"):
        (ssh / name).write_text(name)
    return (
        ssh,
        f"""
        SSH_DIRECTORY='{ssh}'
        MACHINE_ID='{directory}/machine-id'
        cloud-init() {{ :; }}
        rm() {{ echo "rm $*" >&3; }}
        remove_instance_identity
    """,
    )


def test_host_keys_are_overwritten_then_deleted(tmp_path: Path) -> None:
    """All that is deleted was overwritten before, and sshd's configuration is neither."""
    ssh, script = _instance_identity(tmp_path)
    status, log = _run(script, tmp_path)
    assert status == 0
    names = ["ssh_host_ecdsa_key", "ssh_host_ed25519_key", "ssh_host_ed25519_key.pub"]
    assert sorted(log[:3]) == sorted(f"shred {ssh}/{name}: {name}" for name in names)
    assert log[3] == "rm -f " + " ".join(f"{ssh}/{name}" for name in names)
    assert (ssh / "sshd_config").read_text() == "sshd_config"


def test_failed_overwrite_of_a_host_key_fails_the_cleanup(tmp_path: Path) -> None:
    """The same for a host key: nothing is deleted after it."""
    _, script = _instance_identity(tmp_path)
    status, log = _run(script, tmp_path, shred_status=1)
    assert status != 0
    assert not [line for line in log if line.startswith("rm ")]


@pytest.mark.skipif(not shutil.which("shred"), reason="no shred here; CI and the build instance have it")
def test_overwrite_with_the_real_shred(tmp_path: Path) -> None:
    """The options are ones that shred takes, and the content is gone from the file, which stays for the deletion."""
    key = tmp_path / "a directory" / "a key"
    key.parent.mkdir()
    key.write_text("the key's text")
    script = f"source '{SCRIPT}'; overwrite_files '{tmp_path}'"
    subprocess.run(["bash", "-c", script], check=True, timeout=30)
    assert key.stat().st_size > 0
    assert b"the key's text" not in key.read_bytes()
