"""
Tests for al2023_ecs.role_id: the role's unique ID is masked before anything can print it, and nothing else leaks.

GitHub's token endpoint and STS are fakes. What matters: the output is the mask command and nothing else, a passing
failure is retried, and a lasting one ends the step, as a job that goes on without the mask would show the ID.
"""

import io
from typing import Any, Dict, List, Optional
from urllib.error import URLError
from urllib.request import Request

import pytest
from botocore.exceptions import ClientError

from al2023_ecs import role_id as role_id_module
from al2023_ecs.role_id import RoleId, main

ROLE_ARN = "arn:aws:iam::123456789012:role/a-role"
ROLE_ID = "AROAABCDEFGHIJKLMNOPQ"
TOKEN = "the.github.token"
SECRETS = [TOKEN, "the-bearer", "the-access-key", "the-secret-key", "the-session-token"]


class FakeGitHub:  # pylint: disable=too-few-public-methods
    """GitHub's token endpoint: fails as many times as it's told, then gives the token."""

    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.requests: List[Request] = []

    def urlopen(self, request: Request, timeout: float) -> io.BytesIO:
        """Stand in for urllib's urlopen."""
        assert timeout > 0
        self.requests.append(request)
        if len(self.requests) <= self.failures:
            raise URLError("timed out")
        return io.BytesIO(f'{{"value": "{TOKEN}"}}'.encode("utf-8"))


class FakeSTS:  # pylint: disable=too-few-public-methods
    """STS that trusts the token, or refuses it."""

    def __init__(self, role_id: str = ROLE_ID, error: Optional[str] = None) -> None:
        self._role_id = role_id
        self._error = error
        self.calls: List[Dict[str, Any]] = []

    def assume_role_with_web_identity(self, **parameters: Any) -> Dict[str, Any]:
        """Return a session, as the STS API shapes it."""
        self.calls.append(parameters)
        if self._error:
            raise ClientError({"Error": {"Code": self._error, "Message": "no"}}, "AssumeRoleWithWebIdentity")
        return {
            "Credentials": {
                "AccessKeyId": "the-access-key",
                "SecretAccessKey": "the-secret-key",
                "SessionToken": "the-session-token",
            },
            "AssumedRoleUser": {"AssumedRoleId": f"{self._role_id}:{parameters['RoleSessionName']}", "Arn": ROLE_ARN},
        }


@pytest.fixture(name="github")
def fixture_github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """GitHub's endpoint, and the environment GitHub gives a step that may ask it for a token."""
    github = FakeGitHub()
    monkeypatch.setattr(role_id_module, "urlopen", github.urlopen)
    monkeypatch.setattr(role_id_module, "sleep", lambda seconds: None)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://token.example/request?api-version=2.0")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "the-bearer")
    monkeypatch.setenv("ROLE_ARN", ROLE_ARN)
    monkeypatch.setenv("AWS_REGION", "us-west-1")
    return github


def _use(monkeypatch: pytest.MonkeyPatch, sts: FakeSTS) -> FakeSTS:
    def client(service: str, region_name: str) -> FakeSTS:
        assert (service, region_name) == ("sts", "us-west-1")
        return sts

    monkeypatch.setattr(role_id_module.boto3, "client", client)
    return sts


def test_output_is_the_mask_and_nothing_else(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The step prints GitHub's mask command with the role's ID, without the session's name."""
    sts = _use(monkeypatch, FakeSTS())
    main()
    output = capsys.readouterr()
    assert output.out == f"::add-mask::{ROLE_ID}\n"
    assert output.err == ""
    (request,) = github.requests
    assert request.full_url == "https://token.example/request?api-version=2.0&audience=sts.amazonaws.com"
    assert request.get_header("Authorization") == "bearer the-bearer"
    assert sts.calls == [
        {
            "RoleArn": ROLE_ARN,
            "RoleSessionName": "packer-role-id",
            "WebIdentityToken": TOKEN,
            "DurationSeconds": 900,
        }
    ]


def test_passing_failure_is_retried(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A hiccup of GitHub's endpoint doesn't cost the run."""
    github.failures = 2
    _use(monkeypatch, FakeSTS())
    main()
    assert capsys.readouterr().out == f"::add-mask::{ROLE_ID}\n"
    assert caplog.text.count("timed out") == 2


def test_lasting_failure_ends_the_step_without_a_secret(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """After the last attempt the error is raised, each with a new token, and no message has a secret in it."""
    sts = _use(monkeypatch, FakeSTS(error="AccessDenied"))
    with pytest.raises(ClientError) as error:
        main()
    assert len(github.requests) == len(sts.calls) == RoleId.ATTEMPTS
    assert capsys.readouterr().out == ""
    assert "AccessDenied" in caplog.text
    for secret in SECRETS:
        assert secret not in caplog.text + str(error.value)


@pytest.mark.parametrize("unexpected", ["", "AIDAABCDEFGHIJKLMNOPQ"])
def test_anything_but_a_role_id_is_an_error(
    unexpected: str, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Masking something else would leave the ID in the log, and nobody would notice. The message doesn't show it."""
    _use(monkeypatch, FakeSTS(role_id=unexpected))
    with pytest.raises(ValueError, match="no role ID"):
        main()
    assert capsys.readouterr().out == ""
    assert len(github.requests) == 1
