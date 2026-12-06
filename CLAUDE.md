# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## First Steps

**Your first tool call in this repository MUST be reading .claude/CODING_STANDARD.md.
Do not read any other files, search, or take any actions until you have read it.**
This contains InfraHouse's comprehensive coding standards for Terraform, Python, and general formatting rules.

## Project Overview

This repository builds AWS's ECS-optimized Amazon Linux 2023 image with the security updates of the newest
AL2023 release, and registers it as a private image in us-west-1. Docker, containerd, runc and ecs-init stay at
the versions in AWS's image. A test gate then boots the image in ECS and records its verdict on it. The build and
the gate run by manual dispatch of a GitHub Actions workflow. It is modeled on infrahouse-ubuntu-pro. The plan
lives in Linear: project P-IH-6, ticket IH-210.

## Architecture

1. **`.github/workflows/packer.yml`** runs on manual dispatch, on a self-hosted runner in the build account
2. **`packer-build.py`** (click: `build`, `gate`, `cleanup`) calls `al2023_ecs/build.py`: base image from AWS's SSM
   parameter, network from `/infrahouse/al2023-ecs/args`, image name and tags (`al2023_ecs/image.py`)
3. **`packer.pkr.hcl`** launches the build instance and runs **`provision.sh`** in phases: `patch`, a reboot,
   `verify`, `cleanup`
4. **`al2023_ecs/patch.py`** runs on the build instance: picks the newest release, runs
   `dnf upgrade --releasever=<release> --security` with the excludes, moves the release lock, checks the result
5. After Packer registers the image, `al2023_ecs/build.py` tags it with the release and kernel, and removes
   anything tagged with the build's `build_id`
6. **`packer-build.py gate`** (`al2023_ecs/gate.py`), a workflow step of its own with a fresh role session: one host
   from the image in the gate's ECS cluster (`/infrahouse/al2023-ecs/gate`), the gate's task on it, pass only on
   exit 0 and one log line equal to the image's `kernel_version` tag. Verdict in the image's `gate_verdict` tag
   (`pending`, then `passed` or `failed`); cleanup and a `build_id` sweep on every path. No SSH to the host

`al2023_ecs/patch.py` runs with the build instance's python3 (3.9): standard library and `dnf` only, no imports
from this repository. Its tests run on 3.9 in CI.

## Commands

```bash
make bootstrap   # in a virtualenv
make lint        # black, pylint, shellcheck, packer fmt and validate
make test        # unit tests
python packer-build.py build --subnet-id subnet-xxx   # real build with a temporary key pair and security group
python packer-build.py gate --image-id ami-xxx          # real gate run on an image
```

A real build needs AWS credentials for the build account. Run it only when the change touches what runs on the
build instance or the template; unit tests cover the rest. The same goes for a real gate run and
`al2023_ecs/gate.py`. The build role trusts only GitHub's OIDC, so a real run with the role is a workflow dispatch
(`gh workflow run packer.yml --ref <branch> [-f image_id=... -f expected_kernel=...]`).
