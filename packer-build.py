#!/usr/bin/env python3
# pylint: disable=invalid-name
# The name mirrors infrahouse-ubuntu-pro's packer-build.py; nothing imports it.
"""
Build AWS's ECS-optimized Amazon Linux 2023 image with the newest AL2023 release's security updates.

``python packer-build.py build`` registers a private image in the build region. ``gate`` runs the test gate
on an image and records its verdict on it. ``cleanup`` removes what a build or a gate left behind, for the
workflow's last step. See README.md.
"""
import logging
import os
import uuid
from typing import List, Optional

import boto3
import click
from infrahouse_core.logging import setup_logging

from al2023_ecs.build import ARGS_PARAMETER, BuildLeftovers, BuildNetwork, ImageBuild
from al2023_ecs.gate import GATE_PARAMETER, GateLeftovers, GateResources, ImageGate
from al2023_ecs.image import BaseImage

LOG = logging.getLogger()


@click.group()
@click.option("--debug", is_flag=True, help="Log at debug level.")
def cli(debug: bool) -> None:
    """Build the patched ECS-optimized AL2023 image."""
    setup_logging(LOG, debug=debug)


@cli.command()
@click.option("--region", default="us-west-1", show_default=True, help="Region to build and register the image in.")
@click.option(
    "--architecture",
    type=click.Choice(sorted(BaseImage.PARAMETERS)),
    default="x86_64",
    show_default=True,
    help="Architecture to build.",
)
@click.option(
    "--args-parameter",
    default=ARGS_PARAMETER,
    show_default=True,
    help="SSM parameter with the build's subnet, security group and SSH key.",
)
@click.option(
    "--subnet-id",
    help="Build in this subnet with a temporary key pair and a temporary security group open to this host's "
    "public IP only, instead of what --args-parameter holds. For builds outside CI.",
)
@click.option(
    "--build-id",
    default=lambda: uuid.uuid4().hex[:12],
    help="Tag for everything the build launches; `cleanup` takes the same value. Random when not given.",
)
@click.option("--instance-type", default="t3.small", show_default=True, help="Build instance type.")
@click.option(
    "--image-id-file",
    type=click.Path(dir_okay=False, writable=True),
    help="Also write the new image's ID to this file, for the workflow's gate step.",
)
def build(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    region: str,
    architecture: str,
    args_parameter: str,
    subnet_id: str,
    build_id: str,
    instance_type: str,
    image_id_file: Optional[str],
) -> None:
    """Build and register the image; print its ID. The gate isn't run: `gate` does that."""
    ec2 = boto3.client("ec2", region_name=region)
    ssm = boto3.client("ssm", region_name=region)
    network = BuildNetwork(subnet_id) if subnet_id else BuildNetwork.from_parameter(ssm, args_parameter)
    image_id = ImageBuild(
        ec2_client=ec2,
        ssm_client=ssm,
        region=region,
        architecture=architecture,
        network=network,
        build_id=build_id,
        workdir=os.path.dirname(os.path.abspath(__file__)),
        instance_type=instance_type,
    ).run()
    if image_id_file:
        with open(image_id_file, "w", encoding="utf-8") as output:
            output.write(f"{image_id}\n")
    click.echo(image_id)


@cli.command()
@click.option("--region", default="us-west-1", show_default=True, help="Region the image and the gate are in.")
@click.option("--image-id", required=True, help="The image to gate.")
@click.option(
    "--expected-kernel",
    help="The kernel the image must run, as uname -r prints it. Default: the image's kernel_version tag. "
    "The verdict is recorded only when this is the image's own tag.",
)
@click.option(
    "--gate-parameter",
    default=GATE_PARAMETER,
    show_default=True,
    help="SSM parameter with the gate's cluster, task definition, log group, network and instance profile.",
)
@click.option(
    "--build-id",
    default=lambda: uuid.uuid4().hex[:12],
    help="Tag for the host the gate launches; `cleanup` takes the same value. Random when not given.",
)
@click.option("--instance-type", default="t3.small", show_default=True, help="The gate host's instance type.")
def gate(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    region: str,
    image_id: str,
    expected_kernel: Optional[str],
    gate_parameter: str,
    build_id: str,
    instance_type: str,
) -> None:
    """Boot the image in the gate's ECS cluster and check its kernel; fail unless it passes."""
    LOG.info("Gating %s, build %s", image_id, build_id)
    ImageGate(
        ec2_client=boto3.client("ec2", region_name=region),
        ecs_client=boto3.client("ecs", region_name=region),
        logs_client=boto3.client("logs", region_name=region),
        sts_client=boto3.client("sts", region_name=region),
        resources=GateResources.from_parameter(boto3.client("ssm", region_name=region), gate_parameter),
        image_id=image_id,
        build_id=build_id,
        expected_kernel=expected_kernel,
        instance_type=instance_type,
    ).run()


@cli.command()
@click.option("--region", default="us-west-1", show_default=True, help="Region the build ran in.")
@click.option("--build-id", required=True, help="The build's or the gate's --build-id.")
@click.option(
    "--temporary-network",
    is_flag=True,
    help="The build ran with --subnet-id: also delete its temporary key pair and security group.",
)
@click.option(
    "--gate-parameter",
    default=GATE_PARAMETER,
    show_default=True,
    help="SSM parameter with the gate's cluster.",
)
def cleanup(region: str, build_id: str, temporary_network: bool, gate_parameter: str) -> None:
    """
    Remove whatever a build or a gate left behind: container instances in the gate's cluster, instances, and
    with --temporary-network the build's key pair and group.
    """
    ec2 = boto3.client("ec2", region_name=region)
    removed: List[str] = []
    try:
        resources = GateResources.from_parameter(boto3.client("ssm", region_name=region), gate_parameter)
        removed += GateLeftovers(ec2, boto3.client("ecs", region_name=region), resources, build_id).remove()
    finally:
        # Whatever happened in the gate's cluster, the instances still go.
        removed += BuildLeftovers(ec2, build_id, temporary_network).remove()
    LOG.info("Build %s: %s", build_id, f"removed {', '.join(removed)}" if removed else "nothing left behind")


if __name__ == "__main__":
    cli()  # pylint: disable=no-value-for-parameter
