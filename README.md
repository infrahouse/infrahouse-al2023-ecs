# infrahouse-al2023-ecs

[![Need Help?](https://img.shields.io/badge/Need%20Help%3F-Contact%20Us-0066CC)](https://infrahouse.com/contact)
[![AWS EC2](https://img.shields.io/badge/AWS-EC2-orange?logo=amazonec2)](https://aws.amazon.com/ec2/)
[![AWS ECS](https://img.shields.io/badge/AWS-ECS-orange?logo=amazonecs)](https://aws.amazon.com/ecs/)
[![Packer](https://img.shields.io/badge/Packer-02A8EF?logo=packer)](https://www.packer.io/)

Builds AWS's ECS-optimized Amazon Linux 2023 image with the security updates of the newest AL2023 release.

AWS publishes its ECS-optimized image days after Amazon Linux ships a release, and an AL2023 host is locked
to its image's release: `dnf upgrade` on it never sees a newer release's fixes. This repository patches AWS's
image with them, the way [infrahouse-ubuntu-pro](https://github.com/infrahouse/infrahouse-ubuntu-pro) does
for Ubuntu.

Today the build runs by hand, and the image is private to the build account, in us-west-1 only. Every image is
tested before it can be used: a [test gate](#the-test-gate) boots it as an ECS container instance and checks its
kernel. Publishing images that passed to other accounts and regions, and building on a schedule, are still to
come ([IH-210](https://linear.app/infrahouse/issue/IH-210)).

## Features

* Starts from AWS's current recommended ECS-optimized AL2023 image (x86_64)
* Applies the security updates of the newest AL2023 release: `dnf upgrade --releasever=<release> --security`
* Keeps Docker, containerd, runc and ecs-init at the versions AWS tested its ECS agent with
* Moves the image's release lock to the release it applied
* Boots the patched kernel, and carries no other
* Stops the build, registering nothing, when the result isn't what this list promises
* Registers a private image in us-west-1, tagged with its base image, AL2023 release and kernel
* Gates the image: boots it, registers its ECS agent to a test cluster, runs a task, and checks the kernel the
  task sees is the one the image is tagged with. The verdict goes on the image; a failed gate fails the run
* Leaves no instance, key pair, security group, container instance or task behind, whether the build and the
  gate succeed, fail or are cancelled
* GitHub Actions workflow, manual dispatch only; it can also gate a given image by hand

## Build Flow

1. **GitHub Actions** (`.github/workflows/packer.yml`) runs on manual dispatch, on a runner in the build account
2. **packer-build.py** prepares the build:
   - reads AWS's recommended image from `/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id`
   - reads the build's subnet, security group and SSH key from `/infrahouse/al2023-ecs/args`
   - names the image and computes its tags
3. **Packer** (`packer.pkr.hcl`) launches a build instance from AWS's image
4. **provision.sh** `PHASE=patch` runs **al2023_ecs/patch.py** `apply` on the instance:
   - reads the newest AL2023 release from the `latest` repositories
   - applies that release's security updates, holding the excluded packages back
   - moves the release lock to that release
   - checks the result (see [What the build checks](#what-the-build-checks))
5. The instance reboots. `PHASE=verify` checks it runs the patched kernel and removes the old one
6. `PHASE=cleanup` removes what the instance's life left on disk: the ECS agent's state, cloud-init's record
   of the instance, SSH host keys, `authorized_keys`, logs and caches, the machine ID
7. Packer registers the image, private, in us-west-1
8. **packer-build.py** tags the image and its snapshot with the release and kernel the provisioner applied,
   removes anything the build left behind, and prints the package versions before and after
9. **packer-build.py gate** runs the [test gate](#the-test-gate) on the new image, in a step of its own with a
   fresh session, and records its verdict on the image. A failed gate fails the run
10. The workflow's last steps remove anything the build or the gate left behind

## What the Build Changes

### Security updates of the newest release

The build reads the newest release from the `latest` repositories: they always serve the newest release,
and carry the `system-release` package of every release, versioned as the release. Only releases of the
image's own major version (2023) count. It then runs, with the repositories of that release:

```bash
dnf upgrade --releasever=<release> --security \
    --exclude=docker --exclude=containerd --exclude=runc --exclude=ecs-init
```

Every `dnf` call sets `skip_if_unavailable=False`. AL2023's `/etc/dnf/dnf.conf` sets it to `True`, which turns
an unreachable repository into an upgrade that silently does nothing.

### Packages held back

| Package | Why |
|---------|-----|
| `docker` | AWS tests its ECS agent against this version of the container runtime |
| `containerd` | Same |
| `runc` | Same |
| `ecs-init` | Starts and supervises the ECS agent; AWS ships the version each image release tested |

These are the exact package names AWS's image installs. The build fails if any of them is missing from the
base image, because then the exclude list protects nothing, or if any of them changed.

### The release lock

AL2023 locks a host to the release of its `system-release` package: dnf reads that release's repositories,
and `/etc/amazon-linux-release` names it. After the security updates, the build upgrades `system-release` to
the release it applied, and nothing else. A host launched from the image reports the release its newest
packages come from. It doesn't upgrade anything by itself: AWS's image sets cloud-init's `repo_upgrade: none`.
`dnf upgrade --security` on it finds nothing pending; a plain `dnf upgrade` would bring the rest of that
release.

### The kernel

The security upgrade installs the release's newest kernel next to the base image's. The build checks the boot
loader defaults to it, reboots, checks the instance runs it, and only then removes the old kernel, so the image
carries only the kernel it boots.

## What the Build Checks

The build stops, and registers no image, when:

| Check | Why |
|-------|-----|
| An excluded package is missing from the base image | The exclude list would protect nothing |
| An excluded package changed | The image would run a container runtime AWS didn't test |
| The release lock isn't the applied release | Hosts would report an older release than the packages they run |
| `dnf check-update --security` still finds updates | The image would miss a security update of the release |
| The release's newest kernel isn't installed | `--security` skipped it: the image would lag the release |
| The boot loader's default isn't the patched kernel | The image would carry the fix without booting it |
| The rebooted instance runs another kernel | Same, proven by booting |
| The latest repositories offer no release, or only older ones | The answer can't be trusted |

## The Test Gate

The gate decides whether an image may ever be published: the publishing step (slice 5 of IH-210) takes only
images whose `gate_verdict` is `passed`. It runs right after Packer registers the image, in the same workflow run,
and needs nothing over SSH (`al2023_ecs/gate.py`):

1. Read the gate's resources from `/infrahouse/al2023-ecs/gate`: cluster, task definition, container name, log
   group and stream prefix, subnet, security group and instance profile
2. Write `gate_verdict = pending` on the image
3. Launch one host from the image: the gate's subnet, security group and instance profile; user data that sets
   `ECS_CLUSTER` to the gate's cluster; IMDSv2 required; no key pair. The host and its volume are tagged
   `created_by = infrahouse-al2023-ecs` and the run's `build_id` at launch
4. Wait, up to 10 minutes, for the host's container instance to be `ACTIVE` with its agent connected
5. Run the gate's task (`uname -r` in busybox) on that host: `RunTask` with the cluster set, a placement
   constraint that names the host, and no tags
6. Wait, up to 5 minutes, for the task to stop
7. Read the task's log stream (`<prefix>/<container>/<task ID>`), waiting up to a minute for it
8. Whatever happened: stop the task if it still runs, deregister the container instance, terminate the host and
   wait until it's gone, then sweep by `build_id`
9. Write `gate_verdict = passed` or `failed` on the image

The image passes only if all of these hold:

| Check | Fails when |
|-------|-----------|
| An expected kernel exists | No `kernel_version` tag, and none given by hand: the gate doesn't start |
| The image is available | EC2 doesn't know it, or it's pending, failed or deregistered |
| The host registers | No active, connected container instance in 10 minutes: no boot, or no ECS agent |
| ECS places the task | `RunTask` reports a failure, such as not enough memory |
| The task stops | It still runs after 5 minutes |
| The container ran and exited 0 | No exit code (it never ran), or a non-zero one |
| It printed one line | No log stream, an empty stream, or more than one line |
| That line is the expected kernel | Anything else, compared exactly, an empty line included |
| The gate cleaned up | The task, container instance or host couldn't be removed |

### The verdict

`gate_verdict` on the image:

| Value | Means |
|-------|-------|
| (no tag) | Never gated |
| `pending` | A gate run started and didn't finish: it was killed, or still runs. Gate the image again by hand |
| `passed` | The last gate run proved the image boots, registers to ECS, runs a task, and runs its `kernel_version` |
| `failed` | The last gate run didn't pass, whatever the reason, an AWS error or a cleanup failure included |

A run writes the verdict only on an image this account owns, tagged `created_by = infrahouse-al2023-ecs`, and only
when the expected kernel is the image's own `kernel_version` tag. Otherwise it runs the same test, logs why it
records nothing, and leaves the image's tags alone. Tags on a public image are per account, so `created_by`
alone doesn't make an image ours. A run that checks an image against another kernel tests something else, so it
neither passes nor fails the image. The build role can only tag images tagged `created_by` anyway.

### Gating an image by hand

From the workflow, with the build role: dispatch it with `image_id`, and `expected_kernel` if the image isn't
to be checked against its own `kernel_version` tag. Such a run builds nothing.

```bash
gh workflow run packer.yml -f image_id=ami-xxx
gh workflow run packer.yml -f image_id=ami-xxx -f expected_kernel=6.1.192-240.417.amzn2023.x86_64
```

Or locally, with credentials that have the gate's rights:

```bash
python packer-build.py gate --image-id ami-xxx [--expected-kernel <uname -r>] [--build-id <id>]
```

## Image Tags

The image and its snapshot carry:

| Tag | Example | Set |
|-----|---------|-----|
| `Name` | `infrahouse-al2023-ecs-x86_64-20261206013005` | At registration |
| `created_by` | `infrahouse-al2023-ecs` | At registration |
| `build_id` | The workflow run, `<run id>-<attempt>` | At registration |
| `architecture` | `x86_64` | At registration |
| `base_image_id` | AWS's image ID | At registration |
| `base_image_name` | `al2023-ami-ecs-hvm-2023.0.20261119-kernel-6.1-x86_64` | At registration |
| `al2023_release` | `2023.12.20261204` | After registration |
| `kernel_version` | `6.1.192-240.417.amzn2023.x86_64` | After registration |
| `gate_verdict` | `passed`; on the image only | By the [test gate](#the-test-gate) |

The image name is `infrahouse-al2023-ecs-<architecture>-<UTC build time>`, so names sort by build time.
`created_by` and `build_id` are Packer's run tags, which it also puts on the image at `CreateImage`.
The release and kernel are tagged after Packer registers the image, because only the provisioner knows them.
The build role's permission to change or delete an instance, image or snapshot is conditioned on `created_by`.

## Nothing Left Behind

Everything a build launches carries a `build_id` tag: the instance, its volume, and the key pair and security
group Packer creates for a build without the pipeline's own. Packer removes them when a step fails
(`-on-error=cleanup`). After every build, failed or not, `packer-build.py` looks for anything still tagged
with the build's ID and removes it, in case Packer was killed first.

The gate's host carries the same `build_id`. The gate stops its task, deregisters the host's container instance
and terminates the host whatever happened, each step even if the one before failed, then sweeps by `build_id`.

The workflow's last steps do the same with `if: always()`, so they also run when the job is cancelled or times
out: they deregister the container instances of the run's hosts from the gate's cluster, then terminate the
hosts. A task the gate couldn't stop ends with its host (the role can't list tasks). They assume the role again
first, so the cleanup never runs on an expired session.

The build and the gate each assume the role for their own one-hour session. The build step's 45-minute timeout
and the gate step's 30-minute timeout keep each inside its session; the job's timeout is 90 minutes. Each
provisioner phase has its own timeout, so a hung build fails inside Packer, which cleans up as for any other
failure, and each of the gate's waits has its bound (10 minutes for the registration, 5 for the task, 1 for its
log line, 5 for the termination).

## AWS Integration

| Resource | Details |
|----------|---------|
| Region | us-west-1, in the CI/CD account |
| Authentication | OIDC (GitHub Actions), role `ih-tf-infrahouse-al2023-ecs-github` |
| SSM: `/infrahouse/al2023-ecs/args` | The build network (SecureString JSON), see below |
| SSM: `/infrahouse/al2023-ecs/gate` | The test gate's resources (String JSON), see below |
| SSM: `/aws/service/ecs/.../recommended/image_id` | AWS's recommended ECS-optimized AL2023 image |

The role, the args parameter and the network it names (subnet, security group, SSH key pair) come from
aws-control-303467602807. The parameter holds `subnet_id`, `security_group_id`, `ssh_keypair_name` and
`ssh_private_key`, like ubuntu-pro's `/infrahouse/ubuntu-pro/args`.

The build role needs `ssm:GetParameter` on both parameters, what Packer needs to launch an instance and
register an image (`ec2:RunInstances`, `ec2:CreateImage`, `ec2:Describe*`, `ec2:CreateTags` on the instance,
volume, image and snapshot), and `ec2:TerminateInstances` and `ec2:StopInstances` on instances tagged
`created_by = infrahouse-al2023-ecs`. A build without the pipeline's network (`--subnet-id`, below) also creates
and deletes a key pair and a security group.

The test gate's cluster (`infrahouse-al2023-ecs-gate`), task definition, log group, security group and the host's
instance profile also come from aws-control-303467602807, which writes them to `/infrahouse/al2023-ecs/gate`.
For the gate, the build role needs `iam:PassRole` on the host's role (to EC2 only), `ecs:ListContainerInstances`,
`ecs:DescribeContainerInstances` and `ecs:DeregisterContainerInstance` in the gate's cluster, `ecs:RunTask` of the
gate's task definition in that cluster, `ecs:DescribeTasks` and `ecs:StopTask` there, read access to the gate's
log group, and `ec2:CreateTags` on its own images for the verdict. The account has `tagResourceAuthorization` on
and the role has no `ecs:TagResource`, so the gate never tags a task.

## Key Files

| File | Purpose |
|------|---------|
| `packer.pkr.hcl` | Packer template: build instance, provisioner phases, private image |
| `packer-build.py` | Entry point: `build`, `gate` and `cleanup` commands |
| `al2023_ecs/build.py` | Runs Packer, tags the image with what was applied, removes what a build left |
| `al2023_ecs/gate.py` | The test gate: boots the image in ECS, checks its kernel, records the verdict |
| `al2023_ecs/image.py` | The base image lookup, the image name and tags |
| `al2023_ecs/patch.py` | Runs on the build instance: release selection, security upgrade, the checks |
| `provision.sh` | Runs on the build instance: the phases, and the cleanup before imaging |
| `.github/workflows/packer.yml` | The build and gate workflow, manual dispatch only |
| `.github/workflows/python-CI.yml` | Lint and unit tests on pull requests |
| `tests/` | pytest suite: release selection, exclude list, name and tags, leftovers, the gate |

`al2023_ecs/patch.py` runs on the build instance with its own `python3` (3.9 on AL2023), so it uses only the
standard library and `dnf`. CI runs its tests on 3.9 too.

## Manual Build

Requires Packer, Python 3 with `requirements.txt`, and AWS credentials for the build account.

```bash
packer init .

# With the pipeline's network from /infrahouse/al2023-ecs/args, as the workflow does
python packer-build.py build

# Without it: Packer creates a temporary key pair, and a security group open to this host's public IP only.
# The subnet must give the instance a public IP and a route to the internet.
python packer-build.py build --subnet-id subnet-xxx

# Gate the image the build printed (the workflow does this right after the build)
python packer-build.py gate --image-id ami-xxx --build-id <build id>

# Remove what a build or a gate left behind (the workflow's last step does this)
python packer-build.py cleanup --build-id <build id>
python packer-build.py cleanup --build-id <build id> --temporary-network   # for a --subnet-id build
```

`build` prints the new image's ID, and logs the package versions before and after. It doesn't gate the image:
`gate` does, and the image isn't to be used until its `gate_verdict` is `passed`.

## Development

```bash
make bootstrap   # in a virtualenv: dependencies and the pre-commit hook
make lint        # black, pylint, shellcheck, packer fmt and validate
make test        # unit tests
```

## Requirements

* [Packer](https://www.packer.io/) >= 1.10.0, with the
  [Amazon plugin](https://github.com/hashicorp/packer-plugin-amazon) 1.3.10 (`packer init .`)
* Python 3 with `requirements.txt` (`requirements-dev.txt` for development)
* [ShellCheck](https://www.shellcheck.net/) for `make lint`
