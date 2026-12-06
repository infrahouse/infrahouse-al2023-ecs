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

Today the build runs by hand, and the image is private to the build account, in us-west-1 only. Testing the
image before use, publishing it to other accounts and regions, and building on a schedule are still to come
([IH-210](https://linear.app/infrahouse/issue/IH-210)).

## Features

* Starts from AWS's current recommended ECS-optimized AL2023 image (x86_64)
* Applies the security updates of the newest AL2023 release: `dnf upgrade --releasever=<release> --security`
* Keeps Docker, containerd, runc and ecs-init at the versions AWS tested its ECS agent with
* Moves the image's release lock to the release it applied
* Boots the patched kernel, and carries no other
* Stops the build, registering nothing, when the result isn't what this list promises
* Registers a private image in us-west-1, tagged with its base image, AL2023 release and kernel
* Leaves no instance, key pair or security group behind, whether the build succeeds, fails or is cancelled
* GitHub Actions workflow, manual dispatch only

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

The image name is `infrahouse-al2023-ecs-<architecture>-<UTC build time>`, so names sort by build time.
`created_by` and `build_id` are Packer's run tags, which it also puts on the image at `CreateImage`.
The release and kernel are tagged after Packer registers the image, because only the provisioner knows them.
The build role's permission to change or delete an instance, image or snapshot is conditioned on `created_by`.

## Nothing Left Behind

Everything a build launches carries a `build_id` tag: the instance, its volume, and the key pair and security
group Packer creates for a build without the pipeline's own. Packer removes them when a step fails
(`-on-error=cleanup`). After every build, failed or not, `packer-build.py` looks for anything still tagged
with the build's ID and removes it, in case Packer was killed first. The workflow's last steps do the same
with `if: always()`, so they also run when the job is cancelled or times out, and they assume the role again
first, so the cleanup never runs on an expired session. The job's 45-minute timeout stays inside the role's
one-hour session, and each provisioner phase has its own timeout, so a hung build fails inside Packer, which
cleans up as for any other failure.

## AWS Integration

| Resource | Details |
|----------|---------|
| Region | us-west-1, in the CI/CD account |
| Authentication | OIDC (GitHub Actions), role `ih-tf-infrahouse-al2023-ecs-github` |
| SSM: `/infrahouse/al2023-ecs/args` | The build network (SecureString JSON), see below |
| SSM: `/aws/service/ecs/.../recommended/image_id` | AWS's recommended ECS-optimized AL2023 image |

The role, the args parameter and the network it names (subnet, security group, SSH key pair) come from
aws-control-303467602807. The parameter holds `subnet_id`, `security_group_id`, `ssh_keypair_name` and
`ssh_private_key`, like ubuntu-pro's `/infrahouse/ubuntu-pro/args`.

The build role needs `ssm:GetParameter` on both parameters, what Packer needs to launch an instance and
register an image (`ec2:RunInstances`, `ec2:CreateImage`, `ec2:Describe*`, `ec2:CreateTags` on the instance,
volume, image and snapshot), and `ec2:TerminateInstances` and `ec2:StopInstances` on instances tagged
`created_by = infrahouse-al2023-ecs`. A build without the pipeline's network (`--subnet-id`, below) also creates
and deletes a key pair and a security group.

## Key Files

| File | Purpose |
|------|---------|
| `packer.pkr.hcl` | Packer template: build instance, provisioner phases, private image |
| `packer-build.py` | Entry point: `build` and `cleanup` commands |
| `al2023_ecs/build.py` | Runs Packer, tags the image with what was applied, removes what a build left |
| `al2023_ecs/image.py` | The base image lookup, the image name and tags |
| `al2023_ecs/patch.py` | Runs on the build instance: release selection, security upgrade, the checks |
| `provision.sh` | Runs on the build instance: the phases, and the cleanup before imaging |
| `.github/workflows/packer.yml` | The build workflow, manual dispatch only |
| `.github/workflows/python-CI.yml` | Lint and unit tests on pull requests |
| `tests/` | pytest suite: release selection, exclude list, name and tags, leftovers |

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

# Remove what a build left behind (the workflow's last step does this)
python packer-build.py cleanup --build-id <build id>
python packer-build.py cleanup --build-id <build id> --temporary-network   # for a --subnet-id build
```

`build` prints the new image's ID, and logs the package versions before and after.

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
