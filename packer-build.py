#!/usr/bin/env python3
# pylint: disable=invalid-name
# The name mirrors infrahouse-ubuntu-pro's packer-build.py; nothing imports it.
"""
Build AWS's ECS-optimized Amazon Linux 2023 image with the newest AL2023 release's security updates.

``python packer-build.py build`` registers a private image in the build region. ``cleanup`` removes what a
build left behind, for the workflow's last step. See README.md.
"""
import logging
import os
import uuid

import boto3
import click
from infrahouse_core.logging import setup_logging

from al2023_ecs.build import ARGS_PARAMETER, BuildLeftovers, BuildNetwork, ImageBuild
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
def build(
    region: str, architecture: str, args_parameter: str, subnet_id: str, build_id: str, instance_type: str
) -> None:
    """Build and register the image; print its ID."""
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
    click.echo(image_id)


@cli.command()
@click.option("--region", default="us-west-1", show_default=True, help="Region the build ran in.")
@click.option("--build-id", required=True, help="The build's --build-id.")
@click.option(
    "--temporary-network",
    is_flag=True,
    help="The build ran with --subnet-id: also delete its temporary key pair and security group.",
)
def cleanup(region: str, build_id: str, temporary_network: bool) -> None:
    """Remove whatever a build left behind: its instance, and with --temporary-network its key pair and group."""
    removed = BuildLeftovers(boto3.client("ec2", region_name=region), build_id, temporary_network).remove()
    LOG.info("Build %s: %s", build_id, f"removed {', '.join(removed)}" if removed else "nothing left behind")


if __name__ == "__main__":
    cli()  # pylint: disable=no-value-for-parameter
