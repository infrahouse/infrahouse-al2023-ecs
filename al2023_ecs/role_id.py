"""
Mask the unique ID of the workflow's role, before anything prints it in the public job log.

configure-aws-credentials logs "Authenticated as assumedRoleId" with that ID at each of its steps, and has no option
not to. GitHub hides a value from the log once a step has masked it, so a step before the first of them runs::

    python -m al2023_ecs.role_id

It assumes the role as the action does, with the job's OIDC token, only to learn the ID: the session is dropped, and
its output is GitHub's mask command, which the log doesn't show. The ID isn't written down anywhere. The step must
fail if it can't mask the ID, and its output must not go through al2023_ecs.redact, which would hide it from GitHub.

So nothing else hides what the step prints. AWS's errors name roles and accounts: the log gets the kind of an error,
never its text, and no traceback.
"""

import json
import logging
import os
import re
import sys
from http.client import HTTPException
from time import sleep
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from botocore.parsers import ResponseParserError
from infrahouse_core.logging import setup_logging

LOG = logging.getLogger(__name__)


class RoleIdError(RuntimeError):
    """The role's ID couldn't be read. The message is fit for the public log: it has nothing of an answer in it."""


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

    #: STS's codes that the log may show. Any other is part of an answer like its text, and isn't repeated.
    _KNOWN_CODES = frozenset(
        {
            "AccessDenied",
            "ExpiredTokenException",
            "IDPCommunicationError",
            "IDPRejectedClaim",
            "InternalFailure",
            "InvalidIdentityToken",
            "RegionDisabledException",
            "ServiceUnavailable",
            "Throttling",
            "ValidationError",
        }
    )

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
        :raises RoleIdError: When every attempt failed. The log has the kind of each failure.
        """
        for attempt in range(1, self.ATTEMPTS + 1):
            if attempt > 1:
                sleep(2 ** (attempt - 2))
            try:
                return self._role_id(self._token())
            except RoleIdError as error:
                LOG.warning("Attempt %d of %d failed: %s", attempt, self.ATTEMPTS, error)
        raise RoleIdError(f"no answer with the role's ID in {self.ATTEMPTS} attempts")

    # --- Private methods ---

    def _token(self) -> str:
        """
        :return: A new OIDC token of this job, for STS.
        :raises RoleIdError: When GitHub gives none.
        """
        request = Request(
            f"{self._token_url}&audience={self.AUDIENCE}", headers={"Authorization": f"bearer {self._token_bearer}"}
        )
        try:
            with urlopen(request, timeout=self.TIMEOUT) as response:
                return json.load(response)["value"]
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as error:
            raise RoleIdError(f"GitHub's token request: {self._kind(error)}") from None

    def _role_id(self, token: str) -> str:
        """
        :param token: An OIDC token of this job.
        :return: The ID of the role that STS gave a session for it.
        :raises RoleIdError: When STS refuses, or answers without a role ID.
        """
        try:
            session = self._sts.assume_role_with_web_identity(
                RoleArn=self._role_arn,
                RoleSessionName=self.SESSION_NAME,
                WebIdentityToken=token,
                DurationSeconds=900,  # the shortest that STS gives
            )
        except (BotoCoreError, ClientError, ResponseParserError) as error:
            raise RoleIdError(f"AssumeRoleWithWebIdentity: {self._kind(error)}") from None
        role_id = session.get("AssumedRoleUser", {}).get("AssumedRoleId", "").partition(":")[0]
        if not re.fullmatch(r"AROA[0-9A-Z]{16,}", role_id):
            raise RoleIdError("AssumeRoleWithWebIdentity: no role ID in the answer")
        return role_id

    @classmethod
    def _kind(cls, error: Exception) -> str:
        """
        :param error: An error whose text may name roles, accounts or the token's address.
        :return: What the log may show of it: its class, with the HTTP status or a code of STS that's known.
        """
        name = type(error).__name__
        if isinstance(error, HTTPError):
            return f"{name} {error.code}"
        if isinstance(error, ClientError):
            code = error.response.get("Error", {}).get("Code")
            return f"{name} {code}" if code in cls._KNOWN_CODES else f"{name} with another code"
        return name


def main() -> None:
    """Mask the ID of the role in ROLE_ARN for the rest of the job, or exit with 1."""
    # This module's logger only: what libraries log goes nowhere near the unfiltered output.
    setup_logging(LOG)
    role_id = RoleId(
        boto3.client("sts", region_name=os.environ["AWS_REGION"]),
        os.environ["ROLE_ARN"],
        os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"],
        os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"],
    )
    try:
        # Printed, not logged: GitHub takes the command only at the start of a line.
        print(f"::add-mask::{role_id.read()}", flush=True)
    except RoleIdError as error:
        LOG.error("The role's unique ID isn't masked, so the job ends here: %s", error)
        sys.exit(1)


if __name__ == "__main__":
    main()
