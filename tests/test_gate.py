"""
Tests for al2023_ecs.gate: the test gate that decides whether an image may ever be published.

The gate must not pass by accident: a host that never registers, a task that never stops or exits non-zero,
a missing, empty or wrong log line, and a missing expected kernel all fail it. Whatever happens, the run
ends with no host, no container instance and no task of its own, and the image's verdict is never "passed"
unless this run proved it. The fakes below play EC2, ECS and CloudWatch Logs on one simulated clock, so the
gate's time bounds are tested without waiting.
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional

import pytest
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
    WaiterError,
)

from al2023_ecs.gate import (
    VERDICT_FAILED,
    VERDICT_PASSED,
    VERDICT_PENDING,
    VERDICT_TAG,
    GateCleanupError,
    GateFailure,
    GateLeftovers,
    GateResources,
    ImageGate,
    Poller,
)

REGION = "us-west-1"
BUILD_ID = "1234567890-1"
# Placeholders, not real accounts.
ACCOUNT = "000000000000"
OTHER_ACCOUNT = "999999999999"

IMAGE_ID = "ami-0123456789abcdef0"
AWS_IMAGE_ID = "ami-0b0b0b0b0b0b0b0b0"
KERNEL = "6.1.192-240.417.amzn2023.x86_64"
OLD_KERNEL = "6.1.190-237.442.amzn2023.x86_64"

CLUSTER = "infrahouse-al2023-ecs-gate"
CONTAINER = "uname"
LOG_GROUP = "/infrahouse/al2023-ecs/gate"
GATE = {
    "cluster_name": CLUSTER,
    "container_name": CONTAINER,
    "instance_profile_name": "infrahouse-al2023-ecs-gate",
    "log_group_name": LOG_GROUP,
    "log_stream_prefix": "gate",
    "region": REGION,
    "security_group_id": "sg-0123456789abcdef0",
    "subnet_id": "subnet-0a0a0a0a0a0a0a0a0",
    "task_definition_arn": f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/infrahouse-al2023-ecs-gate:1",
}

OUR_TAGS = {"created_by": "infrahouse-al2023-ecs", "kernel_version": KERNEL}


def _client_error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class FakeClock:
    """Simulated time: sleeping advances it. *interrupt_at* raises KeyboardInterrupt in a sleep past it."""

    # No wait of the gate's comes near a day: one that gets there has no bound, and would hang the test.
    UNBOUNDED = 24 * 3600

    def __init__(self):
        self.time = 0.0
        self.interrupt_at: Optional[float] = None

    def now(self) -> float:
        """The current simulated time, in seconds."""
        return self.time

    def sleep(self, seconds: float) -> None:
        """Advance the clock, as Ctrl-C would arrive during a real sleep."""
        self.time += seconds
        assert self.time < self.UNBOUNDED, "a wait has no bound"
        if self.interrupt_at is not None and self.time >= self.interrupt_at:
            raise KeyboardInterrupt


class Scenario:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """
    How the image and AWS behave in one test.

    The defaults are an image that passes: its host registers a minute after launch, and the task prints
    the image's kernel and exits 0 after 20 seconds.
    """

    def __init__(self, **overrides):
        self.registration_delay: Optional[float] = 60
        self.agent_connected = True
        self.stop_delay: Optional[float] = 20
        self.exit_code: Optional[int] = 0
        self.log_lines: Optional[List[str]] = [KERNEL]
        self.placement_failures: List[Dict[str, str]] = []
        self.describe_tasks_error: Optional[str] = None
        self.fail_deregister = False
        self.fail_terminate = False
        # Botocore errors of a call that doesn't reach AWS: StopTask's, and every ECS call's once the gate has
        # read the task's log, which is when the test is over and only the cleanup calls ECS.
        self.stop_task_error: Optional[BotoCoreError] = None
        self.ecs_lost_after_log: Optional[BotoCoreError] = None
        for key, value in overrides.items():
            assert hasattr(self, key), key
            setattr(self, key, value)


class FakeWaiter:  # pylint: disable=too-few-public-methods
    """instance_terminated waiter."""

    def __init__(self, ec2: "FakeEC2"):
        self._ec2 = ec2

    def wait(self, InstanceIds, WaiterConfig=None):  # pylint: disable=invalid-name,unused-argument
        """Mark the instances terminated, as EC2 would once they are."""
        for instance in self._ec2.instances:
            if instance["InstanceId"] in InstanceIds:
                if instance["State"]["Name"] != "shutting-down":
                    raise WaiterError("InstanceTerminated", "not terminating", {})
                instance["State"]["Name"] = "terminated"


class FakeEC2:
    """EC2: the images under test, the hosts the gate launches, and the tags it writes."""

    def __init__(self, clock: FakeClock, scenario: Scenario):
        self._clock = clock
        self._scenario = scenario
        self.images: Dict[str, Dict] = {}
        self.instances: List[Dict] = []
        self.launches: List[Dict] = []
        self.created_tags: List[Dict] = []
        self.timeline: List[str] = []

    def add_image(self, image_id: str, owner: str, tags: Dict[str, str], state: str = "available") -> None:
        """An image the account can see."""
        self.images[image_id] = {
            "ImageId": image_id,
            "Name": f"image-{image_id}",
            "OwnerId": owner,
            "State": state,
            "Tags": _tag_list(tags),
        }

    def add_instance(self, instance_id: str, build_id: str, state: str = "running") -> None:
        """A host some gate run launched."""
        self.instances.append(
            {
                "InstanceId": instance_id,
                "State": {"Name": state},
                "Tags": _tag_list({"build_id": build_id, "created_by": "infrahouse-al2023-ecs"}),
                "LaunchedAt": self._clock.now(),
            }
        )

    def live_instances(self) -> List[str]:
        """Instances not terminated."""
        return [instance["InstanceId"] for instance in self.instances if instance["State"]["Name"] != "terminated"]

    def verdicts(self, image_id: str) -> List[str]:
        """The verdicts written on *image_id*, in order."""
        return [
            tag["Value"]
            for call in self.created_tags
            if image_id in call["Resources"]
            for tag in call["Tags"]
            if tag["Key"] == VERDICT_TAG
        ]

    # --- The EC2 API the gate calls ---

    def create_tags(self, Resources, Tags):  # pylint: disable=invalid-name
        """Record tags."""
        self.created_tags.append({"Resources": Resources, "Tags": Tags})

    def describe_images(self, ImageIds):  # pylint: disable=invalid-name
        """The images asked for that exist."""
        return {"Images": [self.images[image_id] for image_id in ImageIds if image_id in self.images]}

    def get_paginator(self, name):
        """Only describe_instances is paginated here; the fake is its own paginator."""
        assert name == "describe_instances"
        return self

    def get_waiter(self, name):
        """Only instance_terminated is waited on."""
        assert name == "instance_terminated"
        return FakeWaiter(self)

    def paginate(self, Filters):  # pylint: disable=invalid-name
        """describe_instances, one page: the build_id tag filter, and the state filter when there is one."""
        wanted = {flt["Name"]: flt["Values"] for flt in Filters}
        states = wanted.get("instance-state-name")
        instances = [
            instance
            for instance in self.instances
            if (states is None or instance["State"]["Name"] in states)
            and _tags(instance).get("build_id") in wanted["tag:build_id"]
        ]
        return [{"Reservations": [{"Instances": instances}]}]

    def run_instances(self, **kwargs):
        """Launch a host, tagged as the launch asks."""
        self.launches.append(kwargs)
        instance_id = f"i-{len(self.instances) + 1:017x}"
        instance_tags = _only(
            [spec["Tags"] for spec in kwargs["TagSpecifications"] if spec["ResourceType"] == "instance"]
        )
        self.instances.append(
            {
                "InstanceId": instance_id,
                "ImageId": kwargs["ImageId"],
                "State": {"Name": "pending"},
                "Tags": instance_tags,
                "LaunchedAt": self._clock.now(),
            }
        )
        return {"Instances": [{"InstanceId": instance_id, "State": {"Name": "pending"}}]}

    def terminate_instances(self, InstanceIds):  # pylint: disable=invalid-name
        """Start terminating, or refuse as a role without the right would."""
        if self._scenario.fail_terminate:
            raise _client_error("UnauthorizedOperation", "TerminateInstances")
        self.timeline.extend(f"terminate {instance_id}" for instance_id in InstanceIds)
        for instance in self.instances:
            if instance["InstanceId"] in InstanceIds and instance["State"]["Name"] != "terminated":
                instance["State"]["Name"] = "shutting-down"


class FakeLogs:  # pylint: disable=too-few-public-methods
    """CloudWatch Logs: the gate's log group, one stream per task."""

    def __init__(self):
        self.streams: Dict[str, List[str]] = {}
        self.reads = 0

    def get_log_events(self, logGroupName, logStreamName, startFromHead):  # pylint: disable=invalid-name
        """The stream's events, or ResourceNotFoundException as AWS answers for a stream never written."""
        assert logGroupName == LOG_GROUP
        assert startFromHead
        self.reads += 1
        if logStreamName not in self.streams:
            raise _client_error("ResourceNotFoundException", "GetLogEvents")
        return {"events": [{"timestamp": 0, "message": line} for line in self.streams[logStreamName]]}


class FakeECS:
    """ECS: the gate's cluster, with the hosts that register to it and the tasks run on them."""

    def __init__(self, clock: FakeClock, scenario: Scenario, ec2: FakeEC2, logs: FakeLogs):
        self._clock = clock
        self._scenario = scenario
        self._ec2 = ec2
        self._logs = logs
        self.container_instances: Dict[str, Dict] = {}
        self.tasks: Dict[str, Dict] = {}
        self.run_task_calls: List[Dict] = []
        self.deregistered: List[Dict] = []
        self.stopped: List[str] = []

    def add_container_instance(self, instance_id: str, status: str = "ACTIVE") -> str:
        """A host registered to the gate's cluster."""
        arn = f"arn:aws:ecs:{REGION}:{ACCOUNT}:container-instance/{CLUSTER}/{len(self.container_instances) + 1:032x}"
        self.container_instances[arn] = {
            "containerInstanceArn": arn,
            "ec2InstanceId": instance_id,
            "status": status,
            "agentConnected": self._scenario.agent_connected,
        }
        return arn

    def active_container_instances(self) -> List[str]:
        """Container instances still registered."""
        return [arn for arn, item in self.container_instances.items() if item["status"] != "INACTIVE"]

    def unstopped_tasks(self) -> List[str]:
        """Tasks ECS doesn't report stopped."""
        return [arn for arn, task in self.tasks.items() if task["lastStatus"] != "STOPPED"]

    # --- The ECS API the gate calls ---

    def deregister_container_instance(self, cluster, containerInstance, force):  # pylint: disable=invalid-name
        """Deregister, or refuse as a role without the right would."""
        self._reach()
        assert cluster == CLUSTER
        if self._scenario.fail_deregister:
            raise _client_error("AccessDeniedException", "DeregisterContainerInstance")
        self.deregistered.append({"containerInstance": containerInstance, "force": force})
        self._ec2.timeline.append(f"deregister {self.container_instances[containerInstance]['ec2InstanceId']}")
        self.container_instances[containerInstance]["status"] = "INACTIVE"

    def describe_container_instances(self, cluster, containerInstances):  # pylint: disable=invalid-name
        """The container instances asked for."""
        self._reach()
        assert cluster == CLUSTER
        return {"containerInstances": [self.container_instances[arn] for arn in containerInstances], "failures": []}

    def describe_tasks(self, cluster, tasks):
        """The tasks asked for, as their hosts' agents last reported them."""
        self._reach()
        assert cluster == CLUSTER
        if self._scenario.describe_tasks_error:
            raise _client_error(self._scenario.describe_tasks_error, "DescribeTasks")
        for arn in tasks:
            self._finish(self.tasks[arn])
        return {"tasks": [self.tasks[arn] for arn in tasks], "failures": []}

    def list_container_instances(self, cluster, filter):  # pylint: disable=redefined-builtin
        """Container instances matching the cluster query ``ec2InstanceId == <id>``."""
        self._reach()
        assert cluster == CLUSTER
        match = re.fullmatch(r"ec2InstanceId == (i-[0-9a-f]+)", filter)
        assert match, filter
        self._register_due_hosts()
        return {
            "containerInstanceArns": [
                arn
                for arn, item in self.container_instances.items()
                if item["ec2InstanceId"] == match.group(1) and item["status"] != "INACTIVE"
            ]
        }

    def run_task(self, **kwargs):
        """Place the task on the host its placement constraint names, or fail to place it."""
        self._reach()
        self.run_task_calls.append(kwargs)
        if self._scenario.placement_failures:
            return {"tasks": [], "failures": self._scenario.placement_failures}
        arn = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/{CLUSTER}/{len(self.tasks) + 1:032x}"
        self.tasks[arn] = {
            "taskArn": arn,
            "lastStatus": "PENDING",
            "desiredStatus": "RUNNING",
            "containers": [{"name": CONTAINER, "lastStatus": "PENDING"}],
            "startedAt": self._clock.now(),
        }
        return {"tasks": [dict(self.tasks[arn])], "failures": []}

    def stop_task(self, cluster, task, reason):
        """Stop a task: its container is killed, so it has no exit code of its own."""
        self._reach()
        assert cluster == CLUSTER
        assert reason
        if self._scenario.stop_task_error is not None:
            raise self._scenario.stop_task_error
        self.stopped.append(task)
        self._ec2.timeline.append(f"stop {task}")
        self.tasks[task].update(lastStatus="STOPPED", desiredStatus="STOPPED", stoppedReason=reason)

    # --- How the fake world moves on ---

    def _reach(self) -> None:
        if self._scenario.ecs_lost_after_log is not None and self._logs.reads:
            raise self._scenario.ecs_lost_after_log

    def _finish(self, task: Dict) -> None:
        if task["lastStatus"] == "STOPPED" or self._scenario.stop_delay is None:
            return
        if self._clock.now() < task["startedAt"] + self._scenario.stop_delay:
            task["lastStatus"] = "RUNNING"
            return
        container = task["containers"][0]
        container["lastStatus"] = "STOPPED"
        if self._scenario.exit_code is not None:
            container["exitCode"] = self._scenario.exit_code
        task.update(lastStatus="STOPPED", desiredStatus="STOPPED", stoppedReason="Essential container in task exited")
        if self._scenario.log_lines is not None:
            self._logs.streams[f"gate/{CONTAINER}/{task['taskArn'].rsplit('/', 1)[1]}"] = self._scenario.log_lines

    def _register_due_hosts(self) -> None:
        if self._scenario.registration_delay is None:
            return
        registered = {item["ec2InstanceId"] for item in self.container_instances.values()}
        for instance in self._ec2.instances:
            if instance["InstanceId"] in registered or instance["State"]["Name"] not in ("pending", "running"):
                continue
            if self._clock.now() >= instance["LaunchedAt"] + self._scenario.registration_delay:
                instance["State"]["Name"] = "running"
                self.add_container_instance(instance["InstanceId"])


class FakeSTS:  # pylint: disable=too-few-public-methods
    """STS: who the gate runs as."""

    @staticmethod
    def get_caller_identity():
        """The account the gate runs in."""
        return {"Account": ACCOUNT}


class World:  # pylint: disable=too-few-public-methods
    """One test's AWS, on one clock."""

    def __init__(self, scenario: Scenario):
        self.clock = FakeClock()
        self.ec2 = FakeEC2(self.clock, scenario)
        self.logs = FakeLogs()
        self.ecs = FakeECS(self.clock, scenario, self.ec2, self.logs)
        self.ec2.add_image(IMAGE_ID, ACCOUNT, OUR_TAGS)
        self.ec2.add_image(AWS_IMAGE_ID, OTHER_ACCOUNT, {})

    def gate(self, image_id: str = IMAGE_ID, expected_kernel: Optional[str] = None) -> ImageGate:
        """A gate on *image_id*, in this world."""
        return ImageGate(
            ec2_client=self.ec2,
            ecs_client=self.ecs,
            logs_client=self.logs,
            sts_client=FakeSTS(),
            resources=GateResources(GATE),
            image_id=image_id,
            build_id=BUILD_ID,
            expected_kernel=expected_kernel,
            poller=Poller(self.clock.now, self.clock.sleep),
        )

    def assert_nothing_left(self) -> None:
        """No host, container instance or task of the run is left."""
        assert self.ec2.live_instances() == []
        assert self.ecs.active_container_instances() == []
        assert self.ecs.unstopped_tasks() == []


def _tags(resource: Dict) -> Dict[str, str]:
    return {tag["Key"]: tag["Value"] for tag in resource.get("Tags", [])}


def _only(items: List) -> Any:
    assert len(items) == 1, items
    return items[0]


def _tag_list(tags: Dict[str, str]) -> List[Dict[str, str]]:
    return [{"Key": key, "Value": value} for key, value in tags.items()]


# --- A passing image ---


def test_gate_passes_an_image_that_runs_its_kernel():
    """The host registers, the task prints the image's kernel and exits 0: passed, and nothing is left."""
    world = World(Scenario())
    world.gate().run()
    assert world.ec2.verdicts(IMAGE_ID) == [VERDICT_PENDING, VERDICT_PASSED]
    assert len(world.ec2.launches) == 1
    assert [item["force"] for item in world.ecs.deregistered] == [True]
    world.assert_nothing_left()


def test_gate_launches_one_host_without_ssh_and_with_imdsv2():
    """The host: the gate's network and profile, ECS_CLUSTER in user data, IMDSv2 required, no key pair."""
    world = World(Scenario())
    world.gate().run()
    launch = _only(world.ec2.launches)
    assert launch["ImageId"] == IMAGE_ID
    assert (launch["MinCount"], launch["MaxCount"]) == (1, 1)
    assert launch["SubnetId"] == GATE["subnet_id"]
    assert launch["SecurityGroupIds"] == [GATE["security_group_id"]]
    assert launch["IamInstanceProfile"] == {"Name": GATE["instance_profile_name"]}
    assert launch["MetadataOptions"]["HttpTokens"] == "required"
    assert "KeyName" not in launch
    assert f"ECS_CLUSTER={CLUSTER}" in launch["UserData"]
    assert launch["UserData"].startswith("#!/bin/bash\n")


def test_gate_tags_the_host_and_its_volume_at_launch():
    """created_by at launch is what lets the build role terminate the host; build_id is how a sweep finds it."""
    world = World(Scenario())
    world.gate().run()
    launch = _only(world.ec2.launches)
    specs = {spec["ResourceType"]: _tags(spec) for spec in launch["TagSpecifications"]}
    assert set(specs) == {"instance", "volume"}
    for tags in specs.values():
        assert tags["created_by"] == "infrahouse-al2023-ecs"
        assert tags["build_id"] == BUILD_ID


def test_gate_runs_the_task_on_its_own_host_in_the_gate_cluster_without_tags():
    """RunTask names the cluster, pins the task to this run's host, and never asks for tags."""
    world = World(Scenario())
    world.gate().run()
    call = _only(world.ecs.run_task_calls)
    host = _only(world.ec2.instances)
    assert call["cluster"] == CLUSTER
    assert call["taskDefinition"] == GATE["task_definition_arn"]
    assert call["launchType"] == "EC2"
    assert call["count"] == 1
    assert call["placementConstraints"] == [
        {"type": "memberOf", "expression": f"ec2InstanceId == {host['InstanceId']}"}
    ]
    assert "tags" not in call
    assert "propagateTags" not in call


# --- Each way the gate fails, and the cleanup on each ---

FAILURES = {
    "no registration in time": ({"registration_delay": None}, "didn't register"),
    "agent registers but never connects": ({"agent_connected": False}, "didn't register"),
    "task never stops": ({"stop_delay": None}, "didn't stop"),
    "non-zero exit": ({"exit_code": 1}, "exited with 1"),
    "container never ran": ({"exit_code": None}, "never ran"),
    "wrong kernel": ({"log_lines": [OLD_KERNEL]}, f"runs kernel '{re.escape(OLD_KERNEL)}'"),
    "no log line": ({"log_lines": []}, "no log line"),
    "no log stream": ({"log_lines": None}, "no log line"),
    "empty log line": ({"log_lines": [""]}, "runs kernel ''"),
    "more than one log line": ({"log_lines": [KERNEL, KERNEL]}, "2 log lines"),
    "task not placed": ({"placement_failures": [{"reason": "RESOURCE:MEMORY"}]}, "RESOURCE:MEMORY"),
}


@pytest.mark.parametrize("overrides, message", FAILURES.values(), ids=FAILURES.keys())
def test_gate_fails_and_cleans_up(overrides, message):
    """Each failure fails the gate, records "failed", and leaves no host, container instance or task."""
    world = World(Scenario(**overrides))
    with pytest.raises(GateFailure, match=message):
        world.gate().run()
    assert world.ec2.verdicts(IMAGE_ID) == [VERDICT_PENDING, VERDICT_FAILED]
    world.assert_nothing_left()


def test_gate_gives_up_on_registration_at_its_bound():
    """A host that never registers fails the gate once the bound passes, and no task is run."""
    world = World(Scenario(registration_delay=None))
    with pytest.raises(GateFailure, match="didn't register"):
        world.gate().run()
    assert ImageGate.REGISTRATION_TIMEOUT <= world.clock.now() < ImageGate.REGISTRATION_TIMEOUT + 60
    assert not world.ecs.run_task_calls
    assert world.ec2.instances[0]["State"]["Name"] == "terminated"


def test_gate_registration_bound_allows_a_slow_host():
    """A host that registers within the bound passes; the bound isn't a race against a normal boot."""
    world = World(Scenario(registration_delay=ImageGate.REGISTRATION_TIMEOUT - 30))
    world.gate().run()
    assert world.ec2.verdicts(IMAGE_ID)[-1] == VERDICT_PASSED


def test_gate_stops_a_task_that_never_stops():
    """A task still running at the bound is stopped by the gate, not left to the host's termination."""
    world = World(Scenario(stop_delay=None))
    with pytest.raises(GateFailure, match="didn't stop"):
        world.gate().run()
    assert world.ecs.stopped == list(world.ecs.tasks)
    task_bound = 60 + ImageGate.TASK_TIMEOUT
    assert task_bound <= world.clock.now() < task_bound + 60


def test_gate_stops_the_task_and_deregisters_before_terminating():
    """The task stops first, then the container instance leaves the cluster, then the host goes."""
    world = World(Scenario(stop_delay=None))
    with pytest.raises(GateFailure):
        world.gate().run()
    (host,) = [instance["InstanceId"] for instance in world.ec2.instances]
    task = _only(list(world.ecs.tasks))
    assert world.ec2.timeline == [f"stop {task}", f"deregister {host}", f"terminate {host}"]


def test_gate_logs_each_cleanup_step(caplog):
    """The run's log says the task stopped, the container instance left the cluster and the host is gone."""
    world = World(Scenario(stop_delay=None))
    with caplog.at_level(logging.INFO, logger="al2023_ecs.gate"), pytest.raises(GateFailure):
        world.gate().run()
    (host,) = [instance["InstanceId"] for instance in world.ec2.instances]
    task = _only(list(world.ecs.tasks))
    container_instance = _only(world.ecs.deregistered)["containerInstance"]
    messages = [record.getMessage() for record in caplog.records]
    assert f"Stopped task {task}" in messages
    assert f"Deregistered {container_instance} of {host}" in messages
    assert f"Terminated {host}" in messages


def test_gate_logs_no_stop_for_a_task_that_stopped_by_itself(caplog):
    """A task that exited on its own isn't reported stopped by the gate."""
    world = World(Scenario())
    with caplog.at_level(logging.INFO, logger="al2023_ecs.gate"):
        world.gate().run()
    assert not [record for record in caplog.records if record.getMessage().startswith("Stopped task")]


def test_gate_deregisters_a_container_instance_whose_agent_never_connected():
    """The cleanup finds the host's container instance itself, not only one the wait returned."""
    world = World(Scenario(agent_connected=False))
    with pytest.raises(GateFailure):
        world.gate().run()
    assert len(world.ecs.deregistered) == 1
    world.assert_nothing_left()


def test_gate_cleans_up_after_an_aws_error():
    """An API error mid-gate propagates, and the cleanup and the "failed" verdict still happen."""
    world = World(Scenario(describe_tasks_error="ThrottlingException"))
    with pytest.raises(ClientError, match="ThrottlingException"):
        world.gate().run()
    assert world.ec2.verdicts(IMAGE_ID) == [VERDICT_PENDING, VERDICT_FAILED]
    world.assert_nothing_left()


def test_gate_cleans_up_when_interrupted():
    """Ctrl-C (or the workflow's cancellation) during a wait still removes the host and records "failed"."""
    world = World(Scenario(registration_delay=None))
    world.clock.interrupt_at = 30
    with pytest.raises(KeyboardInterrupt):
        world.gate().run()
    assert world.ec2.verdicts(IMAGE_ID) == [VERDICT_PENDING, VERDICT_FAILED]
    world.assert_nothing_left()


def test_gate_that_cannot_deregister_still_terminates_and_fails():
    """A cleanup step that fails doesn't stop the next one, and fails the gate even though the image passed."""
    world = World(Scenario(fail_deregister=True))
    with pytest.raises(GateCleanupError, match="AccessDeniedException"):
        world.gate().run()
    assert world.ec2.live_instances() == []
    assert world.ec2.verdicts(IMAGE_ID) == [VERDICT_PENDING, VERDICT_FAILED]


ECS_ENDPOINT = f"https://ecs.{REGION}.amazonaws.com/"
UNREACHABLE = {
    "endpoint connection error": EndpointConnectionError(endpoint_url=ECS_ENDPOINT),
    "read timeout": ReadTimeoutError(endpoint_url=ECS_ENDPOINT),
    "connect timeout": ConnectTimeoutError(endpoint_url=ECS_ENDPOINT),
}


@pytest.mark.parametrize("error", UNREACHABLE.values(), ids=UNREACHABLE.keys())
def test_gate_that_cannot_reach_ecs_to_stop_the_task_still_deregisters_and_terminates(error):
    """StopTask that doesn't reach AWS is a cleanup failure, not the end of the cleanup."""
    world = World(Scenario(stop_delay=None, stop_task_error=error))
    with pytest.raises(GateCleanupError, match="couldn't stop the gate's task") as raised:
        world.gate().run()
    assert isinstance(raised.value.__context__, GateFailure)
    (host,) = [instance["InstanceId"] for instance in world.ec2.instances]
    assert world.ec2.timeline == [f"deregister {host}", f"terminate {host}"]
    assert world.ec2.live_instances() == []
    assert world.ecs.active_container_instances() == []
    assert world.ec2.verdicts(IMAGE_ID) == [VERDICT_PENDING, VERDICT_FAILED]


@pytest.mark.parametrize("error", UNREACHABLE.values(), ids=UNREACHABLE.keys())
def test_gate_that_loses_ecs_during_the_cleanup_still_terminates_the_host(error):
    """ECS out of reach, EC2 not: the host can't be deregistered, so it's still terminated, and the gate fails."""
    world = World(Scenario(ecs_lost_after_log=error))
    with pytest.raises(GateCleanupError, match="couldn't deregister the host") as raised:
        world.gate().run()
    assert f"couldn't deregister what build {BUILD_ID} left" in str(raised.value)
    (host,) = [instance["InstanceId"] for instance in world.ec2.instances]
    assert world.ec2.timeline == [f"terminate {host}"]
    assert world.ec2.live_instances() == []
    assert world.ec2.verdicts(IMAGE_ID) == [VERDICT_PENDING, VERDICT_FAILED]


def test_gate_that_cannot_terminate_fails():
    """A host that can't be terminated is an error, never a warning."""
    world = World(Scenario(fail_terminate=True))
    with pytest.raises(GateCleanupError, match="UnauthorizedOperation"):
        world.gate().run()
    assert world.ecs.active_container_instances() == []
    assert world.ec2.verdicts(IMAGE_ID) == [VERDICT_PENDING, VERDICT_FAILED]


def test_gate_cleanup_failure_keeps_the_gates_own_failure():
    """When the image failed and the cleanup failed too, both reasons reach the log of the run."""
    world = World(Scenario(exit_code=1, fail_deregister=True))
    with pytest.raises(GateCleanupError) as error:
        world.gate().run()
    assert isinstance(error.value.__context__, GateFailure)
    assert "exited with 1" in str(error.value.__context__)


# --- The expected kernel, and where the verdict may be recorded ---


def test_gate_without_an_expected_kernel_fails_before_launching():
    """No kernel_version tag and none given: the gate can't pass, so it doesn't start."""
    world = World(Scenario())
    world.ec2.add_image(IMAGE_ID, ACCOUNT, {"created_by": "infrahouse-al2023-ecs"})
    with pytest.raises(GateFailure, match="expected kernel"):
        world.gate().run()
    assert not world.ec2.launches
    assert not world.ec2.created_tags


def test_gate_treats_an_empty_expected_kernel_as_none_given():
    """An empty --expected-kernel doesn't make an untagged image testable."""
    world = World(Scenario())
    world.ec2.add_image(IMAGE_ID, ACCOUNT, {"created_by": "infrahouse-al2023-ecs"})
    with pytest.raises(GateFailure, match="expected kernel"):
        world.gate(expected_kernel="").run()
    assert not world.ec2.launches


def test_gate_on_awss_image_fails_on_the_kernel_and_records_nothing():
    """AWS's image checked against our kernel fails on the kernel check, and nothing is written on it."""
    world = World(Scenario(log_lines=[OLD_KERNEL]))
    with pytest.raises(GateFailure, match=f"runs kernel '{re.escape(OLD_KERNEL)}'"):
        world.gate(AWS_IMAGE_ID, expected_kernel=KERNEL).run()
    assert not world.ec2.created_tags
    world.assert_nothing_left()


def test_gate_records_nothing_on_an_image_of_another_account_tagged_as_ours():
    """Tags on a public image are per account: created_by alone doesn't make an image ours."""
    world = World(Scenario())
    world.ec2.add_image(AWS_IMAGE_ID, OTHER_ACCOUNT, OUR_TAGS)
    world.gate(AWS_IMAGE_ID).run()
    assert not world.ec2.created_tags


def test_gate_records_nothing_on_an_image_this_pipeline_did_not_build():
    """An image of this account that isn't created_by this pipeline isn't the pipeline's to judge."""
    world = World(Scenario())
    world.ec2.add_image(IMAGE_ID, ACCOUNT, {"kernel_version": KERNEL})
    world.gate().run()
    assert not world.ec2.created_tags


def test_gate_by_hand_with_another_kernel_records_nothing():
    """A kernel given by hand that isn't the image's tag tests something else: it can't set the verdict."""
    world = World(Scenario(log_lines=[OLD_KERNEL]))
    world.gate(expected_kernel=OLD_KERNEL).run()
    assert world.ec2.verdicts(IMAGE_ID) == []


def test_gate_by_hand_with_a_wrong_kernel_fails_and_leaves_the_verdict_alone():
    """A deliberately wrong kernel fails the gate without marking a good image failed."""
    world = World(Scenario())
    with pytest.raises(GateFailure, match="runs kernel"):
        world.gate(expected_kernel=OLD_KERNEL).run()
    assert world.ec2.verdicts(IMAGE_ID) == []
    world.assert_nothing_left()


def test_gate_by_hand_with_the_images_own_kernel_records_the_verdict():
    """Giving the image's own kernel by hand is the same test as the pipeline's, so it records."""
    world = World(Scenario())
    world.gate(expected_kernel=KERNEL).run()
    assert world.ec2.verdicts(IMAGE_ID) == [VERDICT_PENDING, VERDICT_PASSED]


def test_gate_writes_the_verdict_on_the_image_only():
    """The verdict goes on the image the gate tested, nothing else."""
    world = World(Scenario())
    world.gate().run()
    assert {tuple(call["Resources"]) for call in world.ec2.created_tags} == {(IMAGE_ID,)}


@pytest.mark.parametrize("state", ["pending", "failed", "deregistered"])
def test_gate_refuses_an_image_that_is_not_available(state):
    """An image that can't launch fails the gate before anything is launched or tagged."""
    world = World(Scenario())
    world.ec2.add_image(IMAGE_ID, ACCOUNT, OUR_TAGS, state=state)
    with pytest.raises(GateFailure, match=state):
        world.gate().run()
    assert not world.ec2.launches
    assert not world.ec2.created_tags


def test_gate_refuses_an_image_that_does_not_exist():
    """An unknown image ID fails the gate before anything is launched."""
    world = World(Scenario())
    with pytest.raises(GateFailure, match="ami-0ffffffffffffffff"):
        world.gate("ami-0ffffffffffffffff").run()
    assert not world.ec2.launches


# --- What a killed gate leaves, swept by build_id ---


def test_leftovers_deregister_the_container_instances_of_the_runs_hosts():
    """After a killed gate, the sweep deregisters the run's container instances, and only those."""
    world = World(Scenario())
    world.ec2.add_instance("i-0aaaaaaaaaaaaaaaa", BUILD_ID)
    world.ec2.add_instance("i-0bbbbbbbbbbbbbbbb", "another-build")
    ours = world.ecs.add_container_instance("i-0aaaaaaaaaaaaaaaa")
    theirs = world.ecs.add_container_instance("i-0bbbbbbbbbbbbbbbb")

    removed = GateLeftovers(world.ec2, world.ecs, GateResources(GATE), BUILD_ID).remove()

    assert removed == [ours]
    assert world.ecs.active_container_instances() == [theirs]
    assert world.ecs.deregistered == [{"containerInstance": ours, "force": True}]


def test_leftovers_include_hosts_already_terminated():
    """A host terminated while stopped keeps its container instance: the sweep still deregisters it."""
    world = World(Scenario())
    world.ec2.add_instance("i-0aaaaaaaaaaaaaaaa", BUILD_ID, state="terminated")
    ours = world.ecs.add_container_instance("i-0aaaaaaaaaaaaaaaa")
    assert GateLeftovers(world.ec2, world.ecs, GateResources(GATE), BUILD_ID).remove() == [ours]


def test_leftovers_with_nothing_left():
    """The usual case: the gate cleaned up after itself."""
    world = World(Scenario())
    world.ec2.add_instance("i-0aaaaaaaaaaaaaaaa", BUILD_ID, state="terminated")
    assert not GateLeftovers(world.ec2, world.ecs, GateResources(GATE), BUILD_ID).remove()


# --- The gate's resources ---


class FakeSSM:  # pylint: disable=too-few-public-methods
    """SSM with the gate's parameter."""

    def __init__(self, value: Dict[str, str]):
        self._value = value

    def get_parameter(self, Name):  # pylint: disable=invalid-name
        """The parameter, as the SSM API shapes it."""
        return {"Parameter": {"Name": Name, "Value": json.dumps(self._value)}}


def test_resources_from_the_parameter():
    """The gate reads everything it uses from /infrahouse/al2023-ecs/gate."""
    resources = GateResources.from_parameter(FakeSSM(GATE), "/infrahouse/al2023-ecs/gate")
    assert resources.cluster_name == CLUSTER
    assert resources.log_stream(f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/{CLUSTER}/{'f' * 32}") == f"gate/uname/{'f' * 32}"


def test_resources_missing_a_key_name_it():
    """A parameter without a key the gate needs fails before anything is launched."""
    value = {key: value for key, value in GATE.items() if key != "security_group_id"}
    with pytest.raises(ValueError, match="security_group_id"):
        GateResources.from_parameter(FakeSSM(value), "/infrahouse/al2023-ecs/gate")
