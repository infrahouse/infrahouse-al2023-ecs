"""
The test gate: boot an image as an ECS container instance, and prove it runs the kernel it claims.

:class:`ImageGate` launches one host from the image in the gate's cluster, waits for its container instance to
register, runs the gate's task (``uname -r``) on it, and passes only if the container exited 0 and printed
exactly one line: the expected kernel. Whatever happens, it then stops the task, deregisters the container
instance, terminates the host and sweeps by the run's ``build_id``. Nothing goes over SSH.

The gate's cluster, task definition, log group, network and instance profile come from aws-control-303467602807,
through the parameter :data:`GATE_PARAMETER`. The verdict goes on the image, in :data:`VERDICT_TAG`, so that
publishing can tell an image that passed from one that failed or was never gated.
"""

import json
import logging
import time
from typing import Any, Callable, Dict, List, Mapping, Optional

from botocore.exceptions import BotoCoreError, ClientError

from al2023_ecs.build import BUILD_ID_TAG, BuildLeftovers
from al2023_ecs.image import CREATED_BY

LOG = logging.getLogger(__name__)

#: SSM parameter (String JSON) with the gate's cluster, task definition, log group, network and instance
#: profile, from aws-control-303467602807.
GATE_PARAMETER = "/infrahouse/al2023-ecs/gate"

#: Image tag with the gate's verdict. An image without it was never gated.
VERDICT_TAG = "gate_verdict"

#: A gate run started and hasn't finished: it was killed, or is still running. Not a pass.
VERDICT_PENDING = "pending"

#: The image booted, registered to ECS, ran a task, and runs the kernel its ``kernel_version`` tag names.
VERDICT_PASSED = "passed"

#: The last gate run on the image didn't pass, for whatever reason.
VERDICT_FAILED = "failed"


class GateFailure(RuntimeError):
    """The image didn't pass the gate, or the gate couldn't test it."""


class GateCleanupError(RuntimeError):
    """Something the gate launched couldn't be removed."""


class Poller:
    """
    Repeats a check until it answers or a time bound passes.

    :param clock: Seconds from an arbitrary start; :func:`time.monotonic` when None.
    :param sleep: Sleeps for the given seconds; :func:`time.sleep` when None.
    """

    def __init__(
        self, clock: Optional[Callable[[], float]] = None, sleep: Optional[Callable[[float], None]] = None
    ) -> None:
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep

    def until(self, check: Callable[[], Any], timeout: float, interval: float) -> Any:
        """
        Call *check* every *interval* seconds until it returns something other than None.

        :param check: The check. It's called once more at the bound, so a bound is never cut short.
        :param timeout: The bound, in seconds.
        :param interval: Seconds between calls.
        :return: The check's answer, or None when the bound passed without one.
        """
        deadline = self._clock() + timeout
        while True:
            result = check()
            if result is not None:
                return result
            remaining = deadline - self._clock()
            if remaining <= 0:
                return None
            self._sleep(min(interval, remaining))


class GateResources:
    """
    The gate's resources in AWS, as :data:`GATE_PARAMETER` names them.

    :param values: The parameter's value.
    :raises ValueError: When a key the gate uses is missing or empty.
    """

    _KEYS = (
        "cluster_name",
        "container_name",
        "instance_profile_name",
        "log_group_name",
        "log_stream_prefix",
        "security_group_id",
        "subnet_id",
        "task_definition_arn",
    )

    def __init__(self, values: Mapping[str, str]):
        missing = [key for key in self._KEYS if not values.get(key)]
        if missing:
            raise ValueError(f"The gate's resources have no {', '.join(missing)}")
        self._values = {key: values[key] for key in self._KEYS}

    # --- Public properties ---

    @property
    def cluster_name(self) -> str:
        """
        :return: The ECS cluster the host registers to. Nothing runs in it between gates.
        """
        return self._values["cluster_name"]

    @property
    def container_name(self) -> str:
        """
        :return: The gate task's one container, which prints ``uname -r``.
        """
        return self._values["container_name"]

    @property
    def instance_profile_name(self) -> str:
        """
        :return: The host's instance profile: ECS rights in the gate's cluster and log group only.
        """
        return self._values["instance_profile_name"]

    @property
    def log_group_name(self) -> str:
        """
        :return: The log group the task's container writes to.
        """
        return self._values["log_group_name"]

    @property
    def security_group_id(self) -> str:
        """
        :return: The host's security group: no ingress.
        """
        return self._values["security_group_id"]

    @property
    def subnet_id(self) -> str:
        """
        :return: The subnet the host launches in. It gives the host a public IP and a route to the internet.
        """
        return self._values["subnet_id"]

    @property
    def task_definition_arn(self) -> str:
        """
        :return: The gate's task definition.
        """
        return self._values["task_definition_arn"]

    # --- Public methods ---

    @classmethod
    def from_parameter(cls, ssm_client: Any, name: str) -> "GateResources":
        """
        Read the resources from the gate's SSM parameter.

        :param ssm_client: boto3 SSM client in the gate's region.
        :param name: The parameter, usually :data:`GATE_PARAMETER`.
        :return: The resources it names.
        :raises ValueError: When the parameter lacks a key.
        """
        value = json.loads(ssm_client.get_parameter(Name=name)["Parameter"]["Value"])
        try:
            return cls(value)
        except ValueError as error:
            raise ValueError(f"{name}: {error}") from error

    def log_stream(self, task_arn: str) -> str:
        """
        The log stream a task's container writes to: awslogs names it ``<prefix>/<container>/<task ID>``.

        :param task_arn: The task.
        :return: The stream's name.
        """
        task_id = task_arn.rsplit("/", 1)[1]
        return f"{self._values['log_stream_prefix']}/{self.container_name}/{task_id}"


class GatedImage:
    """
    The image under test, and whether a gate run may record its verdict on it.

    :param ec2_client: boto3 EC2 client in the image's region.
    :param image: The image, as ``DescribeImages`` returns it.
    """

    def __init__(self, ec2_client: Any, image: Dict[str, Any]):
        self._ec2 = ec2_client
        self._image = image
        self._tags = {tag["Key"]: tag["Value"] for tag in image.get("Tags", [])}

    # --- Public properties ---

    @property
    def image_id(self) -> str:
        """
        :return: The image ID.
        """
        return self._image["ImageId"]

    @property
    def kernel_version(self) -> Optional[str]:
        """
        :return: The image's ``kernel_version`` tag: the kernel the build says it boots. None when untagged.
        """
        return self._tags.get("kernel_version")

    # --- Public methods ---

    @classmethod
    def describe(cls, ec2_client: Any, image_id: str) -> "GatedImage":
        """
        Look up an image that can launch.

        :param ec2_client: boto3 EC2 client in the image's region.
        :param image_id: The image.
        :return: The image.
        :raises GateFailure: When EC2 doesn't know the image, or it isn't available.
        :raises botocore.exceptions.ClientError: When EC2 fails for another reason.
        """
        try:
            images = ec2_client.describe_images(ImageIds=[image_id])["Images"]
        except ClientError as error:
            if not error.response["Error"]["Code"].startswith("InvalidAMIID"):
                raise
            raise GateFailure(f"EC2 knows no image {image_id}: {error}") from error
        if len(images) != 1:
            raise GateFailure(f"EC2 knows no image {image_id}")
        image = images[0]
        if image["State"] != "available":
            raise GateFailure(f"{image_id} is {image['State']}, not available")
        return cls(ec2_client, image)

    def expected_kernel(self, given: Optional[str]) -> str:
        """
        The kernel the image must run.

        :param given: A kernel given by hand, as ``uname -r`` prints it. Empty or None: none given.
        :return: *given*, or else the image's ``kernel_version`` tag.
        :raises GateFailure: When there is neither: with nothing to compare, the gate can't pass.
        """
        kernel = given or self.kernel_version
        if not kernel:
            raise GateFailure(
                f"No expected kernel for {self.image_id}: it has no kernel_version tag, and none was given"
            )
        return kernel

    def record_verdict(self, verdict: str) -> None:
        """
        Write a verdict on the image.

        :param verdict: :data:`VERDICT_PENDING`, :data:`VERDICT_PASSED` or :data:`VERDICT_FAILED`.
        """
        self._ec2.create_tags(Resources=[self.image_id], Tags=[{"Key": VERDICT_TAG, "Value": verdict}])
        LOG.info("%s: %s = %s", self.image_id, VERDICT_TAG, verdict)

    def refusal_to_record(self, account_id: str, expected_kernel: str) -> Optional[str]:
        """
        Why a gate run can't record its verdict on this image.

        A verdict says the image runs the kernel its ``kernel_version`` tag names, and only this pipeline's
        images are this pipeline's to judge. Tags on a public image are per account, so ``created_by`` alone
        doesn't make an image ours: the account must own it too.

        :param account_id: The account the gate runs in.
        :param expected_kernel: The kernel the run checks the image against.
        :return: The reason, or None when the run may record its verdict.
        """
        if self._image["OwnerId"] != account_id:
            return "another account owns it"
        if self._tags.get("created_by") != CREATED_BY:
            return f"it isn't tagged created_by = {CREATED_BY}"
        if expected_kernel != self.kernel_version:
            return f"the expected kernel {expected_kernel} isn't its kernel_version tag ({self.kernel_version})"
        return None


class GateCluster:
    """
    The gate's ECS cluster: the container instances of one EC2 instance.

    :param ecs_client: boto3 ECS client in the gate's region.
    :param resources: The gate's resources.
    """

    # Statuses of a container instance already on its way out of the cluster.
    _GONE = ("INACTIVE", "DEREGISTERING")

    def __init__(self, ecs_client: Any, resources: GateResources):
        self._ecs = ecs_client
        self._resources = resources

    # --- Public methods ---

    def connected_container_instance(self, instance_id: str) -> Optional[str]:
        """
        The instance's container instance, once it's active and its agent connected.

        :param instance_id: The EC2 instance.
        :return: The container instance's ARN, or None while there is none.
        """
        for item in self._container_instances(instance_id):
            if item["status"] == "ACTIVE" and item["agentConnected"]:
                return item["containerInstanceArn"]
        return None

    def deregister(self, instance_id: str) -> List[str]:
        """
        Deregister every container instance of an EC2 instance, connected or not.

        ``force`` deregisters it even with a task on it: the task stops when the host is terminated.

        :param instance_id: The EC2 instance.
        :return: The ARNs deregistered.
        """
        deregistered = []
        for item in self._container_instances(instance_id):
            if item["status"] in self._GONE:
                continue
            self._ecs.deregister_container_instance(
                cluster=self._resources.cluster_name, containerInstance=item["containerInstanceArn"], force=True
            )
            deregistered.append(item["containerInstanceArn"])
        return deregistered

    # --- Private methods ---

    def _container_instances(self, instance_id: str) -> List[Dict[str, Any]]:
        # The cluster query language matches the EC2 instance; without a status filter, INACTIVE ones are left out.
        arns = self._ecs.list_container_instances(
            cluster=self._resources.cluster_name, filter=f"ec2InstanceId == {instance_id}"
        )["containerInstanceArns"]
        if not arns:
            return []
        return self._ecs.describe_container_instances(cluster=self._resources.cluster_name, containerInstances=arns)[
            "containerInstances"
        ]


class GateHost:
    """
    The one host a gate run launches from the image under test, and its container instance.

    :param ec2_client: boto3 EC2 client in the gate's region.
    :param cluster: The gate's cluster, which the host registers to.
    :param resources: The gate's resources.
    :param build_id: Tags the host, so a sweep finds it whatever happened.
    :param instance_type: The host's instance type.
    """

    # Bounds waiting for the termination: 15 s x 20 = 5 minutes.
    _TERMINATION_WAIT = {"Delay": 15, "MaxAttempts": 20}

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, ec2_client: Any, cluster: GateCluster, resources: GateResources, build_id: str, instance_type: str
    ):
        self._ec2 = ec2_client
        self._cluster = cluster
        self._resources = resources
        self._build_id = build_id
        self._instance_type = instance_type
        self._instance_id: Optional[str] = None

    # --- Public properties ---

    @property
    def instance_id(self) -> Optional[str]:
        """
        :return: The host's instance ID; None before :meth:`launch`.
        """
        return self._instance_id

    # --- Public methods ---

    def container_instance(self) -> Optional[str]:
        """
        The host's container instance, once it's active and its agent connected.

        :return: Its ARN, or None while there is none.
        """
        return self._cluster.connected_container_instance(self._instance_id)

    def deregister(self) -> List[str]:
        """
        Deregister the host's container instance, if it has one, connected or not.

        :return: The ARNs deregistered.
        """
        if self._instance_id is None:
            return []
        deregistered = self._cluster.deregister(self._instance_id)
        for arn in deregistered:
            LOG.info("Deregistered %s of %s", arn, self._instance_id)
        return deregistered

    def launch(self, image_id: str) -> str:
        """
        Launch the host: the gate's subnet, security group and instance profile, ``ECS_CLUSTER`` set to the
        gate's cluster, IMDSv2 required, and no key pair.

        It's tagged ``created_by`` at launch, because the build role may only terminate instances tagged so.

        :param image_id: The image under test.
        :return: The instance ID.
        """
        tags = [
            {"Key": "Name", "Value": f"{CREATED_BY}-gate"},
            {"Key": "created_by", "Value": CREATED_BY},
            {"Key": BUILD_ID_TAG, "Value": self._build_id},
        ]
        response = self._ec2.run_instances(
            ImageId=image_id,
            InstanceType=self._instance_type,
            MinCount=1,
            MaxCount=1,
            SubnetId=self._resources.subnet_id,
            SecurityGroupIds=[self._resources.security_group_id],
            IamInstanceProfile={"Name": self._resources.instance_profile_name},
            UserData=f"#!/bin/bash\necho ECS_CLUSTER={self._resources.cluster_name} >> /etc/ecs/ecs.config\n",
            MetadataOptions={"HttpTokens": "required", "HttpEndpoint": "enabled"},
            # A host that shuts itself down is gone, not stopped and billed for its volume.
            InstanceInitiatedShutdownBehavior="terminate",
            TagSpecifications=[
                {"ResourceType": "instance", "Tags": tags},
                {"ResourceType": "volume", "Tags": tags},
            ],
        )
        self._instance_id = response["Instances"][0]["InstanceId"]
        return self._instance_id

    def terminate(self) -> None:
        """
        Terminate the host, if it was launched, and wait until it's gone.

        :raises botocore.exceptions.WaiterError: When it's still there after five minutes.
        """
        if self._instance_id is None:
            return
        self._ec2.terminate_instances(InstanceIds=[self._instance_id])
        self._ec2.get_waiter("instance_terminated").wait(
            InstanceIds=[self._instance_id], WaiterConfig=self._TERMINATION_WAIT
        )
        LOG.info("Terminated %s", self._instance_id)


class GateTask:
    """
    The gate's task on one host: run it, wait for it, read what it printed, and stop it.

    :param ecs_client: boto3 ECS client in the gate's region.
    :param logs_client: boto3 CloudWatch Logs client in the gate's region.
    :param resources: The gate's resources.
    """

    def __init__(self, ecs_client: Any, logs_client: Any, resources: GateResources):
        self._ecs = ecs_client
        self._logs = logs_client
        self._resources = resources
        self._arn: Optional[str] = None
        self._stopped = False

    # --- Public properties ---

    @property
    def arn(self) -> Optional[str]:
        """
        :return: The task's ARN; None until it's placed.
        """
        return self._arn

    # --- Public methods ---

    def check_exit(self, task: Dict[str, Any]) -> None:
        """
        Check the task's container ran and exited 0.

        :param task: The stopped task, as :meth:`stopped` returned it.
        :raises GateFailure: When it didn't.
        """
        name = self._resources.container_name
        containers = [container for container in task["containers"] if container["name"] == name]
        if not containers:
            raise GateFailure(f"Task {self._arn} has no container {name}")
        exit_code = containers[0].get("exitCode")
        if exit_code is None:
            raise GateFailure(f"The container {name} never ran: {task.get('stoppedReason', 'no reason given')}")
        if exit_code != 0:
            raise GateFailure(f"The container {name} exited with {exit_code}: {task.get('stoppedReason', '')}")

    def log_lines(self) -> Optional[List[str]]:
        """
        What the task's container printed.

        :return: The lines, or None while there are none: the stream doesn't exist or is empty.
        """
        request = {
            "logGroupName": self._resources.log_group_name,
            "logStreamName": self._resources.log_stream(self._arn),
            "startFromHead": True,
        }
        lines: List[str] = []
        while True:
            try:
                response = self._logs.get_log_events(**request)
            except ClientError as error:
                if error.response["Error"]["Code"] != "ResourceNotFoundException":
                    raise
                return None
            lines.extend(event["message"] for event in response["events"])
            # GetLogEvents ends a stream by returning the token it was given.
            token = response.get("nextForwardToken")
            if token is None or token == request.get("nextToken"):
                return lines or None
            request["nextToken"] = token

    def run(self, instance_id: str) -> str:
        """
        Run the gate's task on the host.

        ``cluster`` is set, because the build role may only run the task in the gate's cluster. There are no
        ``tags`` and no ``propagateTags``: tagging a task needs ``ecs:TagResource``, which the role doesn't have.

        :param instance_id: The host. The placement constraint keeps the task off any other.
        :return: The task's ARN.
        :raises GateFailure: When ECS places no task.
        """
        response = self._ecs.run_task(
            cluster=self._resources.cluster_name,
            taskDefinition=self._resources.task_definition_arn,
            launchType="EC2",
            count=1,
            placementConstraints=[{"type": "memberOf", "expression": f"ec2InstanceId == {instance_id}"}],
        )
        if response["failures"] or not response["tasks"]:
            reasons = ", ".join(failure.get("reason", "unknown") for failure in response["failures"])
            raise GateFailure(f"RunTask placed no task on {instance_id}: {reasons or 'no reason given'}")
        self._arn = response["tasks"][0]["taskArn"]
        return self._arn

    def stop(self) -> None:
        """
        Stop the task, unless it's already stopped or was never placed.
        """
        if self._arn is None or self._stopped:
            return
        self._ecs.stop_task(cluster=self._resources.cluster_name, task=self._arn, reason="Stopped by the test gate")
        self._stopped = True
        LOG.info("Stopped task %s", self._arn)

    def stopped(self) -> Optional[Dict[str, Any]]:
        """
        The task, once it has stopped.

        :return: The task as ``DescribeTasks`` returns it, or None while it hasn't stopped.
        :raises GateFailure: When ECS doesn't know the task.
        """
        response = self._ecs.describe_tasks(cluster=self._resources.cluster_name, tasks=[self._arn])
        if response["failures"] or not response["tasks"]:
            raise GateFailure(f"ECS doesn't know task {self._arn}: {response['failures']}")
        task = response["tasks"][0]
        if task["lastStatus"] != "STOPPED":
            return None
        self._stopped = True
        return task


class GateLeftovers:
    """
    Container instances a gate run left registered in the gate's cluster: those of the instances tagged with its
    ``build_id``, terminated ones included, since a host terminated while stopped keeps its registration.

    Tasks aren't looked for: the build role can't list them. A task stops when its host is terminated.

    :param ec2_client: boto3 EC2 client in the gate's region.
    :param ecs_client: boto3 ECS client in the gate's region.
    :param resources: The gate's resources.
    :param build_id: The run's ID.
    """

    def __init__(self, ec2_client: Any, ecs_client: Any, resources: GateResources, build_id: str):
        self._build = BuildLeftovers(ec2_client, build_id, temporary_network=False)
        self._cluster = GateCluster(ecs_client, resources)
        self._build_id = build_id

    # --- Public methods ---

    def remove(self) -> List[str]:
        """
        Deregister them.

        :return: The ARNs deregistered; empty when the gate had cleaned up.
        """
        removed = []
        for instance_id in self._build.instances(include_terminated=True):
            deregistered = self._cluster.deregister(instance_id)
            if deregistered:
                LOG.warning("Deregistered what build %s left: %s", self._build_id, ", ".join(deregistered))
            removed.extend(deregistered)
        return removed


class ImageGate:  # pylint: disable=too-many-instance-attributes
    """
    Gate one image: boot it as a container instance of the gate's cluster, run the gate's task, and check it
    printed the expected kernel. The verdict goes on the image, when it's this pipeline's image and the
    expected kernel is its own ``kernel_version`` tag.

    :param ec2_client: boto3 EC2 client in the gate's region.
    :param ecs_client: boto3 ECS client in the gate's region.
    :param logs_client: boto3 CloudWatch Logs client in the gate's region.
    :param sts_client: boto3 STS client: which account the gate runs in.
    :param resources: The gate's resources.
    :param image_id: The image under test.
    :param build_id: Tags the host, so a sweep finds it; the pipeline passes its build's ID.
    :param expected_kernel: The kernel the image must run, as ``uname -r`` prints it. The image's
        ``kernel_version`` tag when None or empty.
    :param instance_type: The host's instance type.
    :param poller: Waits for the host and the task; a real-time :class:`Poller` when None.
    """

    #: Seconds a host gets to boot and register its container instance. One normally does in about a minute.
    REGISTRATION_TIMEOUT = 600
    #: Seconds the task gets to be placed, pull its image, run and stop. It normally takes under a minute.
    TASK_TIMEOUT = 300
    #: Seconds the task's log line gets to show up in CloudWatch Logs after the task stopped.
    LOG_TIMEOUT = 60

    _REGISTRATION_INTERVAL = 10
    _TASK_INTERVAL = 5
    _LOG_INTERVAL = 5

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        ec2_client: Any,
        ecs_client: Any,
        logs_client: Any,
        sts_client: Any,
        resources: GateResources,
        image_id: str,
        build_id: str,
        expected_kernel: Optional[str] = None,
        instance_type: str = "t3.small",
        poller: Optional[Poller] = None,
    ):
        self._ec2 = ec2_client
        self._ecs = ecs_client
        self._logs = logs_client
        self._sts = sts_client
        self._resources = resources
        self._image_id = image_id
        self._build_id = build_id
        self._expected_kernel = expected_kernel
        self._instance_type = instance_type
        self._poller = poller or Poller()

    # --- Public methods ---

    def run(self) -> None:
        """
        Gate the image.

        The verdict is :data:`VERDICT_PENDING` while the run lasts, then :data:`VERDICT_PASSED` only if the test
        passed and everything it launched is gone; :data:`VERDICT_FAILED` on any other end, an interruption
        included.

        :raises GateFailure: When the image fails the gate, or the gate can't test it.
        :raises GateCleanupError: When something the gate launched couldn't be removed.
        """
        image = GatedImage.describe(self._ec2, self._image_id)
        expected_kernel = image.expected_kernel(self._expected_kernel)
        refusal = image.refusal_to_record(self._sts.get_caller_identity()["Account"], expected_kernel)
        if refusal:
            LOG.warning("Recording no verdict on %s: %s", image.image_id, refusal)
        else:
            image.record_verdict(VERDICT_PENDING)

        verdict = VERDICT_FAILED
        try:
            cluster = GateCluster(self._ecs, self._resources)
            host = GateHost(self._ec2, cluster, self._resources, self._build_id, self._instance_type)
            task = GateTask(self._ecs, self._logs, self._resources)
            try:
                self._test(image, expected_kernel, host, task)
            finally:
                self._clean_up(host, task)
            verdict = VERDICT_PASSED
            LOG.info("%s passed the gate: it runs %s", image.image_id, expected_kernel)
        finally:
            if not refusal:
                image.record_verdict(verdict)

    # --- Private methods ---

    def _clean_up(self, host: GateHost, task: GateTask) -> None:
        steps = [
            ("stop the gate's task", task.stop),
            ("deregister the host", host.deregister),
            ("terminate the host", host.terminate),
            (
                f"deregister what build {self._build_id} left",
                GateLeftovers(self._ec2, self._ecs, self._resources, self._build_id).remove,
            ),
            (
                f"terminate what build {self._build_id} left",
                BuildLeftovers(self._ec2, self._build_id, temporary_network=False).remove,
            ),
        ]
        failures = []
        # Each step runs whatever happened to the one before: a host that can't be deregistered is still
        # terminated, and the sweep by build_id catches what a failed step missed. BotoCoreError covers a call
        # that never reached AWS (no connection, a timeout) and the termination waiter giving up; ClientError,
        # one AWS refused.
        for description, step in steps:
            try:
                step()
            except (BotoCoreError, ClientError) as error:
                LOG.error("Couldn't %s: %s", description, error)
                failures.append(f"couldn't {description}: {error}")
        if failures:
            raise GateCleanupError("; ".join(failures))

    def _test(self, image: GatedImage, expected_kernel: str, host: GateHost, task: GateTask) -> None:
        cluster_name = self._resources.cluster_name
        instance_id = host.launch(image.image_id)
        LOG.info("Launched %s from %s; waiting for it to register to %s", instance_id, image.image_id, cluster_name)
        container_instance = self._poller.until(
            host.container_instance, self.REGISTRATION_TIMEOUT, self._REGISTRATION_INTERVAL
        )
        if container_instance is None:
            raise GateFailure(f"{instance_id} didn't register to {cluster_name} within {self.REGISTRATION_TIMEOUT} s")

        LOG.info("%s registered as %s; running the gate's task", instance_id, container_instance)
        task_arn = task.run(instance_id)
        stopped = self._poller.until(task.stopped, self.TASK_TIMEOUT, self._TASK_INTERVAL)
        if stopped is None:
            raise GateFailure(f"Task {task_arn} didn't stop within {self.TASK_TIMEOUT} s")
        task.check_exit(stopped)

        lines = self._poller.until(task.log_lines, self.LOG_TIMEOUT, self._LOG_INTERVAL)
        if not lines:
            raise GateFailure(f"Task {task_arn} left no log line in {self._resources.log_group_name}")
        if len(lines) != 1:
            raise GateFailure(f"Task {task_arn} left {len(lines)} log lines, not one: {lines!r}")
        if lines[0] != expected_kernel:
            raise GateFailure(f"{image.image_id} runs kernel {lines[0]!r}, expected {expected_kernel!r}")
