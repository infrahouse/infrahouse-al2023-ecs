"""
Tests for al2023_ecs.role_id: the role's unique ID is masked before anything can print it, and nothing else leaks.

GitHub's token endpoint and STS are fakes, and every error they give names identifiers, as AWS's do. What matters:
stdout has the mask command and nothing else, no stream ever has the text of an error, a passing failure is
retried, and a lasting one ends the step, as a job that goes on without the mask would show the ID.
"""

import io
from email.message import Message
from http.client import BadStatusLine
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.parsers import ResponseParserError

from al2023_ecs import role_id as role_id_module
from al2023_ecs.role_id import RoleId, main

ROLE_ARN = "arn:aws:iam::123456789012:role/a-role"
ROLE_ID = "AROAABCDEFGHIJKLMNOPQ"
TOKEN = "the.github.token"
TOKEN_URL = "https://token.example/a-request-id?api-version=2.0"
ERROR_TEXT = f"User: {ROLE_ARN} ({ROLE_ID}) is not authorized on arn:aws:iam::123456789012:role/another with {TOKEN}"
# No stream may have any of these, whatever happens.
SECRETS = [
    "arn:",
    "123456789012",
    "AROA",
    "not authorized",
    "token.example",
    TOKEN,
    "the-bearer",
    "the-access-key",
    "the-secret-key",
    "the-session-token",
]


class FakeGitHub:  # pylint: disable=too-few-public-methods
    """GitHub's token endpoint: gives the errors it's told, one a request, then its answer."""

    def __init__(self) -> None:
        self.errors: List[Exception] = []
        self.answer = f'{{"value": "{TOKEN}"}}'
        self.requests: List[Request] = []

    def urlopen(self, request: Request, timeout: float) -> io.BytesIO:
        """Stand in for urllib's urlopen."""
        assert timeout > 0
        self.requests.append(request)
        if self.errors:
            raise self.errors.pop(0)
        return io.BytesIO(self.answer.encode("utf-8"))


class FakeSTS:  # pylint: disable=too-few-public-methods
    """STS that trusts the token, or always gives the same error."""

    def __init__(self, role_id: str = ROLE_ID, error: Optional[Exception] = None) -> None:
        self._role_id = role_id
        self._error = error
        self.calls: List[Dict[str, Any]] = []

    def assume_role_with_web_identity(self, **parameters: Any) -> Dict[str, Any]:
        """Return a session, as the STS API shapes it."""
        self.calls.append(parameters)
        if self._error:
            raise self._error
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
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", TOKEN_URL)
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


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": ERROR_TEXT}}, "AssumeRoleWithWebIdentity")


def _fails(capsys: pytest.CaptureFixture) -> List[str]:
    """
    Run a step that can't mask the ID: it exits with 1, prints no mask, and no secret on either stream.

    :return: The lines of its stderr.
    """
    with pytest.raises(SystemExit) as stop:
        main()
    assert stop.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    for secret in SECRETS:
        assert secret not in output.err
    assert "Traceback" not in output.err
    return output.err.splitlines()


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
    assert request.full_url == f"{TOKEN_URL}&audience=sts.amazonaws.com"
    assert request.get_header("Authorization") == "bearer the-bearer"
    assert sts.calls == [
        {
            "RoleArn": ROLE_ARN,
            "RoleSessionName": "packer-role-id",
            "WebIdentityToken": TOKEN,
            "DurationSeconds": 900,
        }
    ]


def test_passing_failures_are_retried(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Hiccups of GitHub's endpoint don't cost the run. Each is logged by its kind, and the mask stays as it is."""
    github.errors = [
        URLError(ConnectionResetError(ERROR_TEXT)),
        HTTPError(TOKEN_URL, 503, ERROR_TEXT, Message(), None),
        BadStatusLine(ERROR_TEXT),
        TimeoutError(ERROR_TEXT),
    ]
    _use(monkeypatch, FakeSTS())
    main()
    output = capsys.readouterr()
    assert output.out == f"::add-mask::{ROLE_ID}\n"
    for secret in SECRETS:
        assert secret not in output.err
    lines = output.err.splitlines()
    assert len(lines) == 4
    for attempt, (line, kind) in enumerate(zip(lines, ["URLError", "HTTPError 503", "BadStatusLine", "TimeoutError"])):
        assert line.endswith(f"Attempt {attempt + 1} of 5 failed: GitHub's token request: {kind}")


@pytest.mark.parametrize(
    "error, kind",
    [
        (_client_error("AccessDenied"), "ClientError AccessDenied"),
        (_client_error(ERROR_TEXT), "ClientError with another code"),
        (EndpointConnectionError(endpoint_url=ERROR_TEXT), "EndpointConnectionError"),
        (ResponseParserError(ERROR_TEXT), "ResponseParserError"),
    ],
    ids=["refused", "unknown code", "no connection", "unreadable answer"],
)
def test_lasting_failure_of_sts_ends_the_step(
    error: Exception,
    kind: str,
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """Every attempt gets a new token. The log has the operation, the attempt and the kind of error, never its text."""
    sts = _use(monkeypatch, FakeSTS(error=error))
    lines = _fails(capsys)
    assert len(github.requests) == len(sts.calls) == RoleId.ATTEMPTS
    assert len(lines) == RoleId.ATTEMPTS + 1
    for attempt, line in enumerate(lines[:-1]):
        assert line.endswith(f"Attempt {attempt + 1} of 5 failed: AssumeRoleWithWebIdentity: {kind}")
    assert "ERROR" in lines[-1]


@pytest.mark.parametrize(
    "answer",
    ["", ERROR_TEXT, "{}", "[]", f'"{ERROR_TEXT}"'],
    ids=["empty", "text", "no value", "a list", "a string"],
)
def test_token_answer_without_a_token_ends_the_step(
    answer: str, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Whatever GitHub's endpoint says instead of a token, STS isn't asked and the log doesn't repeat it."""
    github.answer = answer
    sts = _use(monkeypatch, FakeSTS())
    assert "GitHub's token request" in _fails(capsys)[0]
    assert not sts.calls


@pytest.mark.parametrize("unexpected", ["", "AIDAABCDEFGHIJKLMNOPQ", ERROR_TEXT], ids=["empty", "a user's ID", "text"])
def test_anything_but_a_role_id_ends_the_step(
    unexpected: str, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Masking something else would leave the ID in the log, and nobody would notice."""
    _use(monkeypatch, FakeSTS(role_id=unexpected))
    assert _fails(capsys)[0].endswith("AssumeRoleWithWebIdentity: no role ID in the answer")
    assert len(github.requests) == RoleId.ATTEMPTS
