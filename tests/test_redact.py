"""
Tests for al2023_ecs.redact: what the public job log shows of the pipeline's output.

The repository's job logs are public. A line must lose its AWS identifiers and keep the rest, and the filter must
not hide a failure: the workflow's steps end with the exit status of the command, not the filter's.
"""

import os
import signal
import subprocess
import sys
from typing import Dict, List, Tuple

import pytest

from al2023_ecs.redact import LogRedactor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# How GitHub runs a step with `shell: bash`, which the workflow sets for all of them.
STEP_SHELL = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]
PACKER = "==> infrahouse-al2023-ecs.amazon-ebs.al2023_ecs:"

# Lines of a run that publishes, with made-up identifiers, and what the log shows of them.
SUCCESS: List[Tuple[str, str]] = [
    (
        "INFO: al2023_ecs.detect: Building: AWS recommends ami-0123456789abcdef0, and "
        "infrahouse-al2023-ecs-x86_64-20261222205025 is built from ami-0fedcba9876543210",
        "INFO: al2023_ecs.detect: Building: AWS recommends ami-***, and "
        "infrahouse-al2023-ecs-x86_64-20261222205025 is built from ami-***",
    ),
    (
        f'{PACKER} Adding tag: "base_image_id": "ami-0123456789abcdef0"',
        f'{PACKER} Adding tag: "base_image_id": "ami-***"',
    ),
    (
        f"{PACKER} Waiting for instance (i-0123456789abcdef0) to become ready...",
        f"{PACKER} Waiting for instance (i-***) to become ready...",
    ),
    (
        f'{PACKER} Starting portForwarding session "packer-build-ab2cdefghijklmnopqrstuvwx3".',
        f'{PACKER} Starting portForwarding session "packer-build-***".',
    ),
    (
        f"{PACKER} Port 8017 opened for sessionId packer-build-ab2cdefghijklmnopqrstuvwx3.",
        f"{PACKER} Port 8017 opened for sessionId packer-build-***.",
    ),
    (
        f"{PACKER} Exiting session with sessionId: packer-build-0123456789abcdef0.",
        f"{PACKER} Exiting session with sessionId: packer-build-***.",
    ),
    # A suffix is random: nothing says that it has a digit in it.
    (
        f'{PACKER} Starting portForwarding session "packer-build-abcdefghijklmnopqrstuvwxyz".',
        f'{PACKER} Starting portForwarding session "packer-build-***".',
    ),
    (
        f"{PACKER} Connection accepted for session [packer-build-abcdefghijklmnopqrstuvwxyz]",
        f"{PACKER} Connection accepted for session [packer-build-***]",
    ),
    (
        "Cannot perform start session: packer-gate-zyxwvutsrqponmlkjihgfedcba",
        "Cannot perform start session: packer-gate-***",
    ),
    # Nor that it always has 26 characters: after the word, the length doesn't matter.
    (
        f"{PACKER} Starting session with SessionId: a.name@example-abcdefghijklmnopqrst",
        f"{PACKER} Starting session with SessionId: a.name@example-***",
    ),
    (f"{PACKER} + phase_verify", f"{PACKER} + phase_verify"),
    (
        f"{PACKER} ssm: SSM agent on instance i-0123456789abcdef0 disconnected (e.g. reboot), "
        "restarting PortForwarding session",
        f"{PACKER} ssm: SSM agent on instance i-*** disconnected (e.g. reboot), restarting PortForwarding session",
    ),
    (
        f"{PACKER} + rm -rf /var/tmp/systemd-private-0123456789abcdef0123456789abcdef-chronyd.service-G6nSDb",
        f"{PACKER} + rm -rf /var/tmp/systemd-private-***-chronyd.service-G6nSDb",
    ),
    (f"{PACKER} Tagging snapshot: snap-0123456789abcdef0", f"{PACKER} Tagging snapshot: snap-***"),
    (
        "INFO: al2023_ecs.gate: i-0123456789abcdef0 registered as arn:aws:ecs:us-west-1:123456789012:"
        "container-instance/infrahouse-al2023-ecs-gate/0123456789abcdef0123456789abcdef; running",
        "INFO: al2023_ecs.gate: i-*** registered as arn:***; running",
    ),
    (
        "INFO: al2023_ecs.gate: ami-0123456789abcdef0 passed the gate: it runs 6.1.193-244.422.amzn2023.x86_64",
        "INFO: al2023_ecs.gate: ami-*** passed the gate: it runs 6.1.193-244.422.amzn2023.x86_64",
    ),
    (
        "INFO: al2023_ecs.publish: Published us-west-1: ami-0123456789abcdef0, us-east-1: ami-0fedcba9876543210",
        "INFO: al2023_ecs.publish: Published us-west-1: ami-***, us-east-1: ami-***",
    ),
]

# Lines of runs that fail: refusals name the caller and the resource, and a traceback repeats them.
FAILURE: List[Tuple[str, str]] = [
    (
        f"{PACKER} Error launching source instance: UnauthorizedOperation: User: arn:aws:sts::123456789012:"
        "assumed-role/a-role/packer-build is not authorized to perform: ec2:RunInstances on resource: "
        "arn:aws:ec2:us-west-1:123456789012:instance/* because no identity-based policy allows it",
        f"{PACKER} Error launching source instance: UnauthorizedOperation: User: arn:*** is not authorized to perform: "
        "ec2:RunInstances on resource: arn:*** because no identity-based policy allows it",
    ),
    ("Traceback (most recent call last):", "Traceback (most recent call last):"),
    (
        "botocore.exceptions.ClientError: An error occurred (InvalidAMIID.NotFound) when calling the DescribeImages "
        "operation: The image id '[ami-0123456789abcdef0]' does not exist",
        "botocore.exceptions.ClientError: An error occurred (InvalidAMIID.NotFound) when calling the DescribeImages "
        "operation: The image id '[ami-***]' does not exist",
    ),
    ("Role AROAABCDEFGHIJKLMNOPQ of account 123456789012", "Role *** of account ***"),
    (
        'policy "arn:aws:iam::123456789012:policy/a-policy", key arn:aws-us-gov:kms:us-gov-west-1:123456789012:key/k',
        'policy "arn:***", key arn:***',
    ),
    (
        "Removed i-0123456789abcdef0, sg-0123456789abcdef0, subnet-01234567",
        "Removed i-***, sg-***, subnet-***",
    ),
    (
        "al2023_ecs.build.BuildError: packer build exited with 1",
        "al2023_ecs.build.BuildError: packer build exited with 1",
    ),
]

# What looks a little like an identifier and has to stay: a log without these says nothing.
UNTOUCHED = [
    "ssm: SSM agent disconnected (e.g. reboot), restarting PortForwarding session: session-manager-plugin 1.2.896.0",
    "Running: packer build -color=false -on-error=cleanup -var-file=/tmp/al2023-ecs-abc/build.pkrvars.json .",
    "Building infrahouse-al2023-ecs-x86_64-20270101205935 from al2023-ami-ecs-hvm-2023.0.20261223-kernel-6.1-x86_64",
    "kernel 0:6.1.190-237.442.amzn2023 -> 0:6.1.192-240.417.amzn2023, build 52414604560-1",
    "version 1.2.896.0 53f51fcc67314a4bf85888a38a3967cd41f8d0f28a60a9469a63acf935ba713e",
    "::error::Image retention failed; see the 'Apply image retention' step.",
]


def _step(script: str) -> subprocess.CompletedProcess:
    """Run a command line as a step of the workflow would."""
    environment: Dict[str, str] = {**os.environ, "PYTHON": sys.executable}
    return subprocess.run(
        [*STEP_SHELL, script], cwd=ROOT, env=environment, capture_output=True, text=True, timeout=30, check=False
    )


@pytest.mark.parametrize("line, shown", SUCCESS + FAILURE)
def test_line_loses_its_identifiers_and_keeps_the_rest(line: str, shown: str) -> None:
    """Every identifier is replaced, whatever surrounds it, and nothing else of the line changes."""
    assert LogRedactor().redact(line) == shown


@pytest.mark.parametrize("line", UNTOUCHED)
def test_line_without_identifiers_is_untouched(line: str) -> None:
    """Names, versions, kernels, checksums, the run's build ID and workflow commands stay readable."""
    assert LogRedactor().redact(line) == line


@pytest.mark.parametrize("lines, status", [(SUCCESS, 0), (FAILURE, 3)], ids=["success", "failure"])
def test_step_shows_both_streams_and_keeps_the_exit_status(
    tmp_path: "os.PathLike[str]", lines: List[Tuple[str, str]], status: int
) -> None:
    """Through the workflow's shell: stdout and stderr both pass the filter, and the step ends as the command did."""
    command = os.path.join(tmp_path, "command.py")
    with open(command, "w", encoding="utf-8") as script:
        script.write(
            "import sys\n"
            f"for number, line in enumerate({[line for line, _ in lines]!r}):\n"
            "    print(line, file=sys.stderr if number % 2 else sys.stdout, flush=True)\n"
            f"sys.exit({status})\n"
        )
    result = _step(f'"$PYTHON" \'{command}\' 2>&1 | "$PYTHON" -m al2023_ecs.redact')
    assert result.returncode == status
    assert result.stdout.splitlines() == [shown for _, shown in lines]
    assert result.stderr == ""


def test_filter_outlives_a_cancelled_step() -> None:
    """
    A cancelled job's signals don't end the filter: the command behind it is still cleaning up, and would lose its
    output, and then itself, to a broken pipe.
    """
    with subprocess.Popen(
        [sys.executable, "-m", "al2023_ecs.redact"], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        process.stdin.write(b"Interrupted\n")
        process.stdin.flush()
        # Its first line shows that it's running, and that a line doesn't wait for the next one.
        assert process.stdout.readline() == b"Interrupted\n"
        process.send_signal(signal.SIGINT)
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(b"Terminated i-0123456789abcdef0\n\xff\n", timeout=30)
    assert process.returncode == 0
    assert output.decode("utf-8").splitlines() == ["Terminated i-***", "\ufffd"]
