"""
Keep AWS identifiers out of the workflow's log, which is public like the repository.

The workflow's steps send the output of packer-build.py through this filter, with stderr::

    python packer-build.py build 2>&1 | python -m al2023_ecs.redact

``pipefail`` (GitHub's ``shell: bash``) gives the step the exit status of packer-build.py. A build by hand doesn't use
the filter: whoever runs it needs the IDs. The ``build_id`` tag and CloudTrail lead from a run to its resources.
"""

import re
import signal
import sys
from typing import BinaryIO, List, Pattern, Tuple


class LogRedactor:
    """
    Replaces AWS identifiers in a log, and leaves the rest of each line as it is.

    An ID keeps its type (``i-***``), so a line still says what it's about. Too much is better than too little here:
    any number of 12 digits counts as an account ID.
    """

    _RULES: List[Tuple[Pattern[str], str]] = [
        # Before the others: an ARN holds an account ID, and often a resource's.
        (re.compile(r"arn:aws[a-z-]*:[^\s\"'`\\,;<>()\[\]{}]+"), "arn:***"),
        # Resource IDs (i-, ami-, snap-, ...), and session IDs of the older kind: packer-build-0123456789abcdef0.
        (re.compile(r"([A-Za-z]-)[0-9a-f]{17}(?![0-9A-Za-z])"), r"\1***"),
        # Resource IDs of the older, shorter kind: subnet-01234567.
        (re.compile(r"\b(ami|eni|i|igw|r|rtb|sg|snap|subnet|vol|vpc)-[0-9a-f]{8}(?![0-9A-Za-z])"), r"\1-***"),
        # Session Manager's session IDs: the session's name, and 26 letters and digits.
        (re.compile(r"([A-Za-z0-9]-)[0-9a-z]{26}(?![0-9A-Za-z])"), r"\1***"),
        # The same where the log says that it's a session, should their length change: SessionId: a-name-...
        (re.compile(r"((?i:session|sessionid)[\s:\"'\[]+[\w+=,.@-]*-)[0-9a-z]{16,}(?![0-9A-Za-z])"), r"\1***"),
        # IDs of ECS container instances and tasks, and the machine ID.
        (re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{32}(?![0-9A-Za-z])"), "***"),
        # IAM's unique IDs of roles, users and access keys.
        (re.compile(r"\b(?:ABIA|ACCA|AGPA|AIDA|AIPA|AKIA|ANPA|ANVA|AROA|ASIA)[0-9A-Z]{16,17}\b"), "***"),
        # Account IDs.
        (re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])"), "***"),
    ]

    # --- Public methods ---

    def redact(self, line: str) -> str:
        """
        :param line: A line of a log.
        :return: The line without its AWS identifiers.
        """
        for pattern, replacement in self._RULES:
            line = pattern.sub(replacement, line)
        return line

    def copy(self, source: BinaryIO, target: BinaryIO) -> None:
        """
        Copy a log without its AWS identifiers, each line as soon as it's complete, until the source ends.

        :param source: The log. What isn't UTF-8 in it is replaced, rather than ending the copy.
        :param target: Where it goes.
        """
        for line in iter(source.readline, b""):
            target.write(self.redact(line.decode("utf-8", errors="replace")).encode("utf-8"))
            target.flush()


def main() -> None:
    """Filter stdin to stdout."""
    # When a job is cancelled, packer-build.py still cleans up and reports. The filter ends with its output, not
    # before: without a reader, the next line would kill it.
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, signal.SIG_IGN)
    LogRedactor().copy(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
