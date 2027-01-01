"""
Mask the unique ID of the workflow's role, before anything prints it in the public job log.

configure-aws-credentials logs "Authenticated as assumedRoleId" with that ID at each of its steps, and has no option
not to. GitHub hides a value from the log once a step has masked it, so a step before the first of them runs::

    python -m al2023_ecs.role_id

It assumes the role as the action does, with the job's OIDC token, only to learn the ID: the session is dropped, and
its output is GitHub's mask command, which the log doesn't show. The ID isn't written down anywhere. The step must
fail if it can't mask the ID, and its output must not go through al2023_ecs.redact, which would hide it from GitHub.
"""

import json
import logging
import os
import re
import sys
from time import sleep
from typing import Any
from urllib.request import Request, urlopen

import boto3
from botocore.exceptions import BotoCoreError, ClientError

LOG = logging.getLogger(__name__)


class RoleId:
    """
    The unique ID of a role that trusts this job.

    :param sts_client: boto3 STS client. The call needs no credentials: the job's token is the proof.
    :param role_arn: The role.
    :param token_url: Where GitHub gives the job a token (``ACTIONS_ID_TOKEN_REQUEST_URL``).
    :param token_bearer: What the job shows for it (``ACTIONS_ID_TOKEN_REQUEST_TOKEN``).
    """

    ATTEMPTS = 5
    AUDIENCE = "sts.amazonaws.com"
    SESSION_NAME = "packer-role-id"
    TIMEOUT = 10

    def __init__(self, sts_client: Any, role_arn: str, token_url: str, token_bearer: str) -> None:
        self._sts = sts_client
        self._role_arn = role_arn
        self._token_url = token_url
        self._token_bearer = token_bearer

    # --- Public methods ---

    def read(self) -> str:
        """
        Assume the role and read its ID from the answer. A failed attempt is repeated, after 1, 2, 4 and 8 seconds.

        :return: The ID, ``AROA...``.
        :raises OSError: When GitHub gives no token.
        :raises botocore.exceptions.ClientError: When STS refuses the role.
        :raises ValueError: When the answer has no role ID where it should be. The message doesn't show what it has.
        """
        for attempt in range(1, self.ATTEMPTS):
            try:
                return self._read_once()
            except (OSError, BotoCoreError, ClientError) as error:
                LOG.warning("Attempt %d of %d to read the role's ID failed: %s", attempt, self.ATTEMPTS, error)
                sleep(2 ** (attempt - 1))
        return self._read_once()

    # --- Private methods ---

    def _read_once(self) -> str:
        session = self._sts.assume_role_with_web_identity(
            RoleArn=self._role_arn,
            RoleSessionName=self.SESSION_NAME,
            WebIdentityToken=self._token(),
            DurationSeconds=900,  # the shortest that STS gives
        )
        role_id = session["AssumedRoleUser"]["AssumedRoleId"].partition(":")[0]
        if not re.fullmatch(r"AROA[0-9A-Z]{16,}", role_id):
            raise ValueError("STS answered with no role ID: the log would show it at the next steps")
        return role_id

    def _token(self) -> str:
        request = Request(
            f"{self._token_url}&audience={self.AUDIENCE}", headers={"Authorization": f"bearer {self._token_bearer}"}
        )
        with urlopen(request, timeout=self.TIMEOUT) as response:
            return json.load(response)["value"]


def main() -> None:
    """Mask the ID of the role in ROLE_ARN for the rest of the job."""
    logging.basicConfig(stream=sys.stderr, format="%(levelname)s: %(message)s")
    role_id = RoleId(
        boto3.client("sts", region_name=os.environ["AWS_REGION"]),
        os.environ["ROLE_ARN"],
        os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"],
        os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"],
    )
    print(f"::add-mask::{role_id.read()}", flush=True)


if __name__ == "__main__":
    main()
