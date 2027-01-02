# How the Image Is Built and Published

For maintainers. To use the image, see the [README](../README.md#usage).

AWS publishes its ECS-optimized image days after Amazon Linux ships a release, and an AL2023 host is locked
to its image's release: `dnf upgrade` on it never sees a newer release's fixes. This repository patches AWS's
image with them, the way [infrahouse-ubuntu-pro](https://github.com/infrahouse/infrahouse-ubuntu-pro) does
for Ubuntu.

Every 6 hours a run checks whether AWS's recommended ECS image or the newest AL2023 release moved past the newest
published image, and if so builds a new one. Every image is tested before it's published: a
[test gate](#the-test-gate) boots it as an ECS container instance and checks its kernel. An image that passed is
copied to us-east-1, us-east-2 and us-west-2, made public in all four regions, and its ID written to
`/infrahouse/al2023-ecs/latest/x86_64` in each, in the build account. Images age out by [retention](#retention)
([IH-210](https://linear.app/infrahouse/issue/IH-210)).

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
* Publishes only an image that passed the gate in the same run: public in us-west-1, us-east-1, us-east-2 and
  us-west-2, with its ID in each region's `/infrahouse/al2023-ecs/latest/x86_64`
* Builds only when upstream moved: AWS's recommended ECS image, or a newer AL2023 release
* Retires images by age, never by count, and never the newest published one or the one "latest" names. A
  replaced image stays public for 7 days after it's replaced
* Leaves no instance, key pair, security group, container instance or task behind, whether the build and the
  gate succeed, fail or are cancelled
* GitHub Actions workflow every 6 hours; by hand it can force a build, dry-run retention, or gate a given image

## Build Flow

1. **GitHub Actions** (`.github/workflows/packer.yml`) runs [every 6 hours](#schedule-and-manual-runs), on any of
   InfraHouse's self-hosted runners: it needs the internet, and no route to the build instance
2. **packer-build.py retention** applies [retention](#retention) in the four regions
3. **packer-build.py detect** decides whether to build ([change detection](#change-detection)). If not, the run
   ends here
4. **packer-build.py** prepares the build:
   - reads AWS's recommended image from `/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id`
   - reads the build's subnet, security group, SSH key and instance profile from `/infrahouse/al2023-ecs/args`
   - names the image and computes its tags
5. **Packer** (`packer.pkr.hcl`) launches a build instance from AWS's image, and connects to it
   [through Session Manager](#the-connection-to-the-build-instance)
6. **provision.sh** `PHASE=patch` runs **al2023_ecs/patch.py** `apply` on the instance:
   - reads the newest AL2023 release from the `latest` repositories
   - applies that release's security updates, holding the excluded packages back
   - moves the release lock to that release
   - checks the result (see [What the build checks](#what-the-build-checks))
7. The instance reboots, and Packer reconnects. `PHASE=verify` checks it runs the patched kernel and removes the old
   one
8. `PHASE=cleanup` removes the files that the instance's life left on disk: the ECS agent's state, cloud-init's
   record of the instance, SSH host keys, `authorized_keys`, logs and caches, the machine ID, and the SSM agent's
   state. It [overwrites the private keys](#what-stays-in-free-blocks) first
9. Packer registers the image, private, in us-west-1
10. **packer-build.py** tags the image and its snapshot with the release and kernel the provisioner applied,
   removes anything the build left behind, and prints the package versions before and after
11. **packer-build.py gate** runs the [test gate](#the-test-gate) on the new image, in a step of its own with a
   fresh session, and records its verdict on the image. A failed gate fails the run
12. **packer-build.py publish** [publishes](#publishing) the image, only if it passed the gate in this run: copies
    in the three other regions, public in all four, and its ID in each region's "latest"
13. The workflow's last steps remove anything the build or the gate left behind, and fail the run if retention or
    change detection didn't complete

## The Connection to the Build Instance

Packer's SSH connection runs inside a Session Manager port-forwarding session to the instance's SSM agent. Packer
opens the session with session-manager-plugin, over HTTPS to the SSM endpoints. So no port is open to anybody: the
build's security group has no inbound rule, and neither has the temporary one of a [build by hand](#manual-build).
The instance has a public address only as its way out, as its network has no NAT gateway.

The instance profile is what lets the agent register with Session Manager. The agent is then part of the build:

* **The reboot.** AWS doesn't resume a session after a reboot. The plugin asks for the agent's connection status every
  5 seconds, and after two "not connected" in a row starts a new session on the same local port
  (`session_manager_reconnect_on_reboot`).
* **An upgrade of the agent.** A release's security updates can include the agent, and its package restarts it. It's
  then away for about 9 seconds (measured), long enough for the plugin to cut the connection in the middle of the
  `dnf` transaction. So `PHASE=patch` masks the agent's unit while it upgrades: the running agent stays, and the
  upgraded one starts with the reboot.
* **The cleanup.** The agent registers the instance, and keeps the registration, its keys, its sessions and its logs
  in `/var/lib/amazon/ssm` and `/var/log/amazon/ssm`. It writes there until the instance stops, and it carries the
  connection that `PHASE=cleanup` reports over, so it can't be stopped first. The cleanup mounts copies in
  memory over the two, so the agent goes on working, then overwrites and empties the ones on the disk underneath,
  and fails if anything is left. At the shutdown, systemd stops the agent before it unmounts them. The agent logs to
  the journal too, so journald also writes to memory from there on.

A host launched from the image finds no registration, and registers under its own ID.

### What stays in free blocks

The image is public, and whoever launches it can read its raw disk. A deleted file's content stays in the file system's
free blocks until something else is written there, and the snapshot has those blocks too. So the cleanup overwrites what
must not be read from them, with `shred`, before it deletes it: the build instance's SSH host keys, and the SSM agent's
directories with its registration key. A failed overwrite fails the build.

The rest is only deleted. Old log lines and directory entries with the build instance's ID, host name and session IDs
can remain in free blocks. None of them opens anything, and the instance is gone before the image is published. A new
secret on the build instance's disk needs an overwrite of its own, and only the content that a file has at the end is
overwritten: a file that is written again may leave its earlier content in other blocks.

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

The gate decides whether an image may ever be published: [publishing](#publishing) takes only the image this run
built, and only once its `gate_verdict` is `passed`. It runs right after Packer registers the image, in the same
workflow run, and needs nothing over SSH (`al2023_ecs/gate.py`):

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
to be checked against its own `kernel_version` tag. Such a run builds nothing, publishes nothing and skips
retention: a gate by hand never makes an image public, even when it passes.

```bash
gh workflow run packer.yml -f image_id=ami-xxx
gh workflow run packer.yml -f image_id=ami-xxx -f expected_kernel=6.1.192-240.417.amzn2023.x86_64
```

Or locally, with credentials that have the gate's rights:

```bash
python packer-build.py gate --image-id ami-xxx [--expected-kernel <uname -r>] [--build-id <id>]
```

## Change Detection

A run builds when one of these holds (`al2023_ecs/detect.py`):

| Trigger | Compared with |
|---------|---------------|
| The run is forced (`force_build`) | Nothing |
| No image is published yet | Nothing |
| AWS recommends another ECS image (`/aws/service/ecs/.../recommended/image_id`) | The published `base_image_id` |
| The `latest` repositories offer a newer AL2023 release | The published `al2023_release` |

"Published" means public and `gate_verdict = passed`, in the build region: the comparison is with what was
published, not with what was last built, so a build, gate or publish that failed is tried again by the next run.

The newest release is found the way the build instance finds it, the newest `system-release` of AL2023 in the
`latest` repositories, but on the runner, without dnf or an instance (`al2023_ecs/release.py`): it reads the
mirror list `/etc/yum.repos.d/amazonlinux.repo` gives dnf on an instance in the build region, the first mirror's
`repodata/repomd.xml`, and the `primary` metadata it names, checked against repomd's sha256 checksum.

A value that can't be read is no signal, never a reason to build: AWS's parameter, the repositories, what's
published, or a tag of the published image. A release older than the published image's is a stale answer and no
signal either. A trigger that could be read still decides. The step logs why it builds or why it doesn't
(`Building: ...` or `Nothing to build: ...`), and when something couldn't be read, the run ends red after doing
everything else.

## Publishing

`packer-build.py publish` (`al2023_ecs/publish.py`) runs only after the gate passed in the same run, and refuses
anything but this run's image: owned by the account, named and tagged `created_by` as this pipeline does, tagged
with this run's `build_id`, `gate_verdict = passed`, available and unencrypted. Then:

1. It copies the image to each region in the build arguments' `ami_regions`: us-east-1, us-east-2 and us-west-2.
   `CopyImage` itself tags each copy `created_by = infrahouse-al2023-ecs`, on the image and on its snapshots, and
   copies the source's other tags (`gate_verdict` among them) onto the image. The role can only publish, deregister
   and delete what carries `created_by`, and can't add it afterwards
2. It waits until every copy is available, up to 20 minutes for all of them together, and logs each copy's time.
   Each copy must still be tagged `created_by` and `passed`, and unencrypted
3. Region by region, the copy regions first and the build region last, it makes the image public (the group
   `all`, nothing else) and then writes its ID to the region's `/infrahouse/al2023-ecs/latest/x86_64`

So no region's "latest" ever names an image that isn't public, passed and available there. And since the build
region's image goes public last, a run that fails anywhere before leaves nothing new published in the build
region: change detection sees no new published image, and the next run builds and publishes again. The regions
published before the failure keep the new image, public and in "latest"; the others keep their previous one. If
the very last step, the build region's "latest", fails, the build region's image is made private again, for the
same reason. A copy a failed run left private is deleted by retention after 3 days.

The first real publish (run 47689708223, 2026-12-06) measured the copies of the 30 GiB image from us-west-1:

| Region | Copy available after |
|--------|----------------------|
| us-east-1 | 1 min 05 s |
| us-east-2 | 1 min 05 s |
| us-west-2 | 1 min 04 s |

They run at once, so publishing took 70 seconds from the first `CopyImage` to the build region's "latest". AWS
gives standard copies no completion bound, so the wait is bounded at 20 minutes, about 18 times the measurement,
and the publish step at 30, inside its one-hour session. A copy slower than that fails the run before anything is
public, and the next run tries again.

## Retention

`packer-build.py retention` (`al2023_ecs/retention.py`) runs first in every run, those that build nothing
included, so images age out by the clock. Modeled on ubuntu-pro's `ami_retention.py`, it goes by age, never by
count, in each of the four regions on its own:

| Image | Public until | Deregistered, with its snapshots, at |
|-------|--------------|--------------------------------------|
| Published (public and passed) | 7 days after it's replaced | 90 days old, once it's private |
| Never published: gate failed, `pending` or never run; a copy a failed run left private | Never public | 3 days old |

An image is replaced when the next newer image is published in its region. The 7 days count from when that image
was created; for a copy, that's when it was copied, a minute or so before it was made public. They don't count from
the image's own age: an image that was the newest for a month still stays public for 7 days after a new one comes
out, so a launch template that names it keeps launching until its owner applies again. Only a published image
replaces another; a newer one that failed the gate, or a copy a failed run left private, doesn't.

In each region, the newest published image and the one "latest" names are kept, public, at any age. A private
image that passed and is younger than 7 days was never published (only retention makes a published image
private, and only 7 days after a newer image was created, so when it's older than that); one older than that was,
and is kept until 90 days for rollback.

Before deregistering an image, retention checks with a dry run that every snapshot can be deleted, and leaves the
image alone if one can't: a snapshot is orphaned once its image is gone. A public image is made private before
it's deregistered. Only this account's images, tagged `created_by = infrahouse-al2023-ecs` and named
`infrahouse-al2023-ecs-x86_64-<build time>`, are touched; never ubuntu-pro's. A region that fails is reported and
the others still run; the run then ends red, after building and publishing.

Each region reports its public images, every pipeline's, against the "Public AMIs" quota, and warns within two of
it. It counts them before it changes anything and subtracts what it made private: EC2 goes on listing an image as
public for a moment after. The windows are sized from that quota:

* The quota is 20 public images per region in the four regions (Service Quotas `L-0E3CBAB9`, January 2027), for all
  the public images of the account. This pipeline's are the only ones there until ubuntu-pro's pipeline moves in
  too. The windows leave it room: in the CI/CD account, where both published until January 2027, the images that
  weren't ours took 11 or 12 per region on 2026-12-18.
* In the 90 days to 2026-12-06, AWS's recommended ECS image changed 17 times and AL2023 shipped 23 releases: at most
  40 builds, 0.44 a day; 0.47 a day in the busiest 60 days. The pipeline's first weeks ran faster: 8 images
  published from 2026-12-06 to 2026-12-17, about 0.7 a day.
* 7 days public after the replacement: each public image of ours but the newest is matched to the one that
  replaced it, a different one for each, published in the last 7 days. So 7 x 0.7 + 1 (the newest, exempt) = 5.9,
  at most 6 of ours, and 18 of 20 with ubuntu-pro's. The first value, 14 days, gave 14 x 0.7 + 1 = 10.8: in the
  CI/CD account, us-east-1 was full on 2026-12-17, with 8 of ours, and every publish from then on was refused (run
  50266594098 is one).
* 3 days for images never published: time to look into a failed gate or publish, and shorter than the 7, as the
  rule above needs, with days to spare for the 6-hourly runs. 90 days to deregister: ubuntu-pro's rollback depth,
  at the cost of snapshot storage.

Each region logs every image that isn't exempt with what happens to it (kept, unpublished or deleted) and when its
next stage comes, then a summary line. A dry run (`retention_dry_run`, or `--dry-run`) logs the same as "would
keep", "would unpublish" and "would delete", checks the real run would be allowed to, and changes nothing.

## Schedule and Manual Runs

The workflow runs at 03:17, 09:17, 15:17 and 21:17 UTC: three hours from ubuntu-pro's runs (every 6 hours at :00)
on the same runners, and off the top of the hour. Runs never overlap (`concurrency`). By hand:

```bash
gh workflow run packer.yml                               # what a scheduled run does
gh workflow run packer.yml -f force_build=true           # build, gate and publish even with nothing new
gh workflow run packer.yml -f retention_dry_run=true     # only say what retention would do
gh workflow run packer.yml -f image_id=ami-xxx           # gate an image by hand; nothing is published
```

### What the job's log shows

The job's log is public, like the repository. Each step sends the output of `packer-build.py`, Packer's and its errors
included, through `al2023_ecs/redact.py`, which replaces AWS identifiers: resource and session IDs (`i-***`), ARNs and
account IDs. The rest of each line stays, and the step still fails when the command does. An image's ID passes from step
to step in a file, as the log shows each step's environment.

configure-aws-credentials prints the role's unique ID and has no option not to. So the job first runs
`al2023_ecs/role_id.py`, which assumes the role once to learn that ID, drops the session, and has GitHub mask the ID
for the rest of the job. If it can't, the job ends there: nothing is built, and the next scheduled run tries again.

To get from a run to its resources, in the account: everything a run launches, and the image it builds, is tagged
`build_id = <run ID>-<attempt>`, and CloudTrail has its calls under the session names `packer-retention`,
`packer-build`, `packer-gate`, `packer-publish` and `packer-build-cleanup`; `packer-role-id` makes none. Put
identifiers and unfiltered logs in Linear, not in a pull request. Commands run by hand aren't filtered.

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

A copy in another region carries the same tags on the image, copied with it, and `created_by` on its snapshots.

The image name is `infrahouse-al2023-ecs-<architecture>-<UTC build time>`, so names sort by build time; a copy
has its source's name.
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

Each phase assumes the role for its own one-hour session: retention and change detection together (15 and 5
minutes), the build (45), the gate (30) and publishing (30); the step timeouts keep each inside its session, and the
job's timeout is 140 minutes. Each provisioner phase has its own timeout, so a hung build fails inside Packer,
which cleans up as for any other failure, and each of the gate's waits has its bound (10 minutes for the
registration, 5 for the task, 1 for its log line, 5 for the termination).

## AWS Integration

| Resource | Details |
|----------|---------|
| Account | image-builder, which only the image pipelines use |
| Regions | Build and gate in us-west-1; published in us-west-1, us-east-1, us-east-2, us-west-2 |
| Authentication | OIDC (GitHub Actions), role `ih-tf-infrahouse-al2023-ecs-github`; it trusts only `main` here |
| SSM: `/infrahouse/al2023-ecs/args` | The build's network and profile, and the copy regions (SecureString JSON) |
| SSM: `/infrahouse/al2023-ecs/gate` | The test gate's resources (String JSON), see below |
| SSM: `/infrahouse/al2023-ecs/latest/x86_64` | In each of the four regions: the image published there |
| SSM: `/aws/service/ecs/.../recommended/image_id` | AWS's recommended ECS-optimized AL2023 image |

The role, the args parameter and what it names (subnet, security group, SSH key pair, instance profile) come from
aws-control-628654596326. The parameter holds `region`, `subnet_id`, `security_group_id`, `ssh_keypair_name`,
`ssh_private_key`, `iam_instance_profile` and `ami_regions` (the copy regions, without the build region), like
ubuntu-pro's `/infrahouse/ubuntu-pro/args`. Terraform creates each region's "latest" with the value `none` and ignores
changes to it; the pipeline writes it. A policy of the organization lets only the two image pipelines' roles make or
share an image in the account, and locks `args` and `gate`: changing either starts with a pull request in aws-control
(aws-control-628654596326's `CLAUDE.md`, "The Publishing Policy").

The build role needs `ssm:GetParameter` on both parameters, what Packer needs to launch an instance and
register an image (`ec2:RunInstances`, `ec2:CreateImage`, `ec2:Describe*`, `ec2:CreateTags` on the instance,
volume, image and snapshot), and `ec2:TerminateInstances` and `ec2:StopInstances` on instances tagged
`created_by = infrahouse-al2023-ecs`. For the [connection](#the-connection-to-the-build-instance) it needs
`iam:GetInstanceProfile` on the build instance's profile and `iam:PassRole` on its role (to EC2 only),
`ssm:StartSession` on the instances tagged `created_by = infrahouse-al2023-ecs` and on the document
`AWS-StartPortForwardingSession`, `ssm:GetConnectionStatus` on those instances, `ec2:DescribeInstanceStatus`, and
`ssm:TerminateSession` and `ssmmessages:OpenDataChannel` on its own sessions. The build instance's own role allows
what its SSM agent needs for Session Manager, and nothing in ECS. A build without the pipeline's network
(`--subnet-id`, below) also creates and deletes a key pair and a security group.

The test gate's cluster (`infrahouse-al2023-ecs-gate`), task definition, log group, security group and the host's
instance profile also come from aws-control-628654596326, which writes them to `/infrahouse/al2023-ecs/gate`.
For the gate, the build role needs `iam:PassRole` on the host's role (to EC2 only), `ecs:ListContainerInstances`,
`ecs:DescribeContainerInstances` and `ecs:DeregisterContainerInstance` in the gate's cluster, `ecs:RunTask` of the
gate's task definition in that cluster, `ecs:DescribeTasks` and `ecs:StopTask` there, read access to the gate's
log group, and `ec2:CreateTags` on its own images for the verdict. The account has `tagResourceAuthorization` on
and the role has no `ecs:TagResource`, so the gate never tags a task.

To publish and retire images, in the four regions and only on what it created: `ec2:CopyImage` from its own images
in us-west-1, with `created_by` on the copy and its snapshots at creation; the launch permission for the group
`all`, added and removed, only while an image is tagged `created_by` and `gate_verdict = passed`;
`ec2:DeregisterImage` and `ec2:DeleteSnapshot` on what's tagged `created_by`; and `ssm:GetParameter` and
`ssm:PutParameter` on the four "latest" parameters. aws-control-628654596326 allows public images in the four
regions and keeps EBS encryption by default off in each: a copy made with it on would be encrypted, and couldn't be
public.

## Key Files

| File | Purpose |
|------|---------|
| `packer.pkr.hcl` | Packer template: build instance, provisioner phases, private image |
| `packer-build.py` | Entry point: `retention`, `detect`, `build`, `gate`, `publish` and `cleanup` commands |
| `al2023_ecs/build.py` | Runs Packer, tags the image with what was applied, removes what a build left |
| `al2023_ecs/catalog.py` | This pipeline's images in a region; which are published |
| `al2023_ecs/detect.py` | Change detection: whether a run builds |
| `al2023_ecs/gate.py` | The test gate: boots the image in ECS, checks its kernel, records the verdict |
| `al2023_ecs/image.py` | The base image lookup, the image name and tags |
| `al2023_ecs/patch.py` | Runs on the build instance: release selection, security upgrade, the checks |
| `al2023_ecs/publish.py` | Copies, makes public and advertises an image that passed the gate |
| `al2023_ecs/redact.py` | Keeps AWS identifiers out of the workflow's public log |
| `al2023_ecs/release.py` | The newest AL2023 release, read on the runner from the repositories' metadata |
| `al2023_ecs/retention.py` | Age-based retention in the four regions |
| `al2023_ecs/role_id.py` | Masks the role's unique ID in the workflow's public log |
| `provision.sh` | Runs on the build instance: the phases, and the cleanup before imaging |
| `.github/workflows/packer.yml` | The workflow: every 6 hours, and by hand |
| `.github/workflows/python-CI.yml` | Lint and unit tests on pull requests |
| `tests/` | pytest suite: the build, the gate, change detection, publishing, retention, the cleanup, the log |

`al2023_ecs/patch.py` runs on the build instance with its own `python3` (3.9 on AL2023), so it uses only the
standard library and `dnf`. CI runs its tests on 3.9 too.

## Manual Build

A build by hand is a trial: a private image, to try a change to the template or to what runs on the build instance,
and to be deleted afterwards. It can't run in image-builder, where only the workflow can make an image (see
[AWS Integration](#aws-integration)). It runs in another account, such as the CI/CD account, with a network and an
instance profile given by hand.

Requires Packer, session-manager-plugin, Python 3 with `requirements.txt`, and AWS credentials. The gate also needs its
resources and the parameter that names them, which the CI/CD account still has.

```bash
packer init .

# Packer creates a temporary key pair, and a security group without an inbound rule. The subnet must give the
# instance a public IP and a route to the internet. The profile's role must let the instance's SSM agent register
# with Session Manager.
python packer-build.py build --subnet-id subnet-xxx --iam-instance-profile <name> --build-id <build id>

# Gate the image the build printed
python packer-build.py gate --image-id ami-xxx --build-id <build id>

# Remove what a build or a gate that was killed left behind: instances, the temporary key pair and security group
python packer-build.py cleanup --build-id <build id> --temporary-network
```

`build` prints the new image's ID, and logs the package versions before and after. It doesn't gate the image.

**Keep a trial image private.** It carries the pipeline's name and tags, so in the CI/CD account it stands next to the
images that hosts still look up there, as the newest public one:

* Never run `publish` there. A trial that passed the gate would become the newest public image, and those hosts would
  boot it.
* Never run `retention` there without `--dry-run`. It would make private, or delete, images that hosts still use.

`cleanup` leaves the trial's image and its snapshot: they are what a build is for. Delete each by its ID, the image
first:

```bash
aws ec2 describe-images --image-ids ami-xxx --query 'Images[0].BlockDeviceMappings[].Ebs.SnapshotId'
aws ec2 deregister-image --image-id ami-xxx
aws ec2 delete-snapshot --snapshot-id snap-xxx
```

### What only the workflow runs

These take the network, the profile and the regions from `/infrahouse/al2023-ecs/args` in image-builder, and the
pipeline's role there. Start them with a [manual run of the workflow](#schedule-and-manual-runs), not by hand:

| Command | What it does |
|---------|--------------|
| `retention` | Makes images private and deletes them, by age, in the four regions |
| `detect` | Decides whether to build |
| `build`, without `--subnet-id` | Builds in the pipeline's network |
| `publish` | Copies an image with the given `--build-id` and `gate_verdict = passed`, makes it public and "latest" |

## Development

```bash
make bootstrap   # in a virtualenv: dependencies and the pre-commit hook
make lint        # black, pylint, shellcheck, packer fmt and validate
make test        # unit tests
```

## Requirements

* [Packer](https://www.packer.io/) >= 1.10.0, with the
  [Amazon plugin](https://github.com/hashicorp/packer-plugin-amazon) 1.8.4 (`packer init .`)
* [session-manager-plugin](https://github.com/aws/session-manager-plugin), which Packer runs to reach the build
  instance; the workflow fetches its own, 1.2.936.0
* Python 3 with `requirements.txt` (`requirements-dev.txt` for development)
* [ShellCheck](https://www.shellcheck.net/) for `make lint`
