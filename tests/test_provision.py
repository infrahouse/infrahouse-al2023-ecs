"""
Tests for provision.sh: the ECS agent's container is gone before the image is made, or the phase fails.

Sourced, the script only defines its functions. Commands are shell functions here, which bash prefers to programs:
nothing runs on the host.
"""

import os
import subprocess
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
