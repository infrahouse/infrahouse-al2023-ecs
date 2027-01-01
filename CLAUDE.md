# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## First Steps

**Your first tool call in this repository MUST be reading .claude/CODING_STANDARD.md.
Do not read any other files, search, or take any actions until you have read it.**
This contains InfraHouse's comprehensive coding standards for Terraform, Python, and general formatting rules.

## Project Overview

This repository builds AWS's ECS-optimized Amazon Linux 2023 image with the security updates of the newest
AL2023 release, and registers it as a private image in us-west-1, in the image-builder account. Docker,
containerd, runc and ecs-init stay at the versions in AWS's image. A test gate then boots the image in ECS and
records its verdict on it. An image that passed is copied to us-east-1, us-east-2 and us-west-2, made public in
all four regions, and its ID written to each region's `/infrahouse/al2023-ecs/latest/x86_64`. A GitHub Actions
workflow runs every 6 hours and builds only when AWS's recommended ECS image or the newest AL2023 release moved
past the newest published image; age-based retention runs first. It is modeled on infrahouse-ubuntu-pro. The
plan lives in Linear: project P-IH-6, ticket IH-210.

## Architecture

1. **`.github/workflows/packer.yml`** runs every 6 hours (`17 3,9,15,21 * * *`) and by manual dispatch, on any
   self-hosted runner: it needs no route to the build instance. Its role, network and parameters come from
   aws-control-628654596326
2. **`packer-build.py retention`** (`al2023_ecs/retention.py`): age-based retention in the four regions, first,
   `continue-on-error`; the run ends red if it failed. **`packer-build.py detect`** (`al2023_ecs/detect.py`,
   `al2023_ecs/release.py`): build when forced, when nothing is published, or when AWS's recommended image or the
   newest AL2023 release (read from the repositories' metadata over HTTPS) moved past the newest published image.
   A value that can't be read is no signal
3. **`packer-build.py`** (click: `retention`, `detect`, `build`, `gate`, `publish`, `cleanup`) calls
   `al2023_ecs/build.py`: base image from AWS's SSM parameter, network from `/infrahouse/al2023-ecs/args`, image
   name and tags (`al2023_ecs/image.py`)
4. **`packer.pkr.hcl`** launches the build instance, connects to it through Session Manager, and runs
   **`provision.sh`** in phases: `patch`, a reboot, `verify`, `cleanup`. The connection is a session of the
   instance's SSM agent: an agent that is away for 10 seconds other than for the reboot fails the build, so nothing
   may restart or stop it. `cleanup` removes its state from the disk while it runs
5. **`al2023_ecs/patch.py`** runs on the build instance: picks the newest release, runs
   `dnf upgrade --releasever=<release> --security` with the excludes, moves the release lock, checks the result
6. After Packer registers the image, `al2023_ecs/build.py` tags it with the release and kernel, and removes
   anything tagged with the build's `build_id`
7. **`packer-build.py gate`** (`al2023_ecs/gate.py`), a workflow step of its own with a fresh role session: one host
   from the image in the gate's ECS cluster (`/infrahouse/al2023-ecs/gate`), the gate's task on it, pass only on
   exit 0 and one log line equal to the image's `kernel_version` tag. Verdict in the image's `gate_verdict` tag
   (`pending`, then `passed` or `failed`); cleanup and a `build_id` sweep on every path. No SSH to the host
8. **`packer-build.py publish`** (`al2023_ecs/publish.py`), a step with a fresh role session, only after the gate
   passed in the same run, and only on the image carrying this run's `build_id`: copies with `created_by` on the
   image and snapshots at creation, waits for them, then public and "latest" region by region, the build region
   last. No region's "latest" ever names an image that isn't public, passed and available there

`al2023_ecs/patch.py` runs with the build instance's python3 (3.9): standard library and `dnf` only, no imports
from this repository. Its tests run on 3.9 in CI.

## Commands

```bash
make bootstrap   # in a virtualenv
make lint        # black, pylint, shellcheck, packer fmt and validate
make test        # unit tests
# a trial, in the CI/CD account: a private image; needs session-manager-plugin
python packer-build.py build --subnet-id subnet-xxx --iam-instance-profile <name>
python packer-build.py gate --image-id ami-xxx          # real gate run on a trial image
```

A build by hand is a trial. It runs in the CI/CD account, not in image-builder, where a policy of the organization lets
only the two image pipelines' roles make an image. Run it only when the change touches what runs on the build instance
or the template; unit tests cover the rest. The same goes for a real gate run and `al2023_ecs/gate.py`. Never run
`publish`, or `retention` without `--dry-run`, in the CI/CD account: hosts still boot the newest public image there. A
trial's image and snapshot stay until you delete each by its ID; `cleanup` doesn't.

Retention, change detection, the build in the pipeline's network and publishing are the workflow's. The build role
trusts only this repository's `main`, so a real run with the role is a workflow dispatch after the merge
(`gh workflow run packer.yml [-f force_build=true] [-f retention_dry_run=true]
[-f image_id=... -f expected_kernel=...]`).

The repository and its job logs are public. A step that runs `packer-build.py` sends its output through
`al2023_ecs/redact.py`, an image's ID never goes in a step's environment, and `al2023_ecs/role_id.py` masks the role's
unique ID before the first step that assumes the role (`tests/test_workflow.py` checks all three).
