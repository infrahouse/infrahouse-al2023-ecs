# infrahouse-al2023-ecs

[![Need Help?](https://img.shields.io/badge/Need%20Help%3F-Contact%20Us-0066CC)](https://infrahouse.com/contact)
[![AWS EC2](https://img.shields.io/badge/AWS-EC2-orange?logo=amazonec2)](https://aws.amazon.com/ec2/)
[![AWS ECS](https://img.shields.io/badge/AWS-ECS-orange?logo=amazonecs)](https://aws.amazon.com/ecs/)
[![Packer](https://img.shields.io/badge/Packer-02A8EF?logo=packer)](https://www.packer.io/)

AWS's ECS-optimized Amazon Linux 2023 image, with the security updates of the newest Amazon Linux 2023 release.

Use it wherever you'd use AWS's own ECS-optimized image. It runs the same ECS agent, Docker, containerd and runc,
with a newer kernel and newer security packages. AWS's image lags Amazon Linux by days, and a host can't catch
up by itself, because each image is locked to its Amazon Linux release.

The image is public and free to use, x86_64, in us-west-1, us-east-1, us-east-2 and us-west-2.

## Usage

Look up the newest image by owner and name. This works from any AWS account.

**If you used this image before January 2027:** its owner was `303467602807` until then. Images of that owner get no
more updates. Change the owner in your lookup to `628654596326`, as in the examples below, and apply.

### Terraform

```hcl
data "aws_ami" "al2023_ecs" {
  most_recent = true
  owners      = ["628654596326"] # InfraHouse

  filter {
    name   = "name"
    values = ["infrahouse-al2023-ecs-x86_64-*"]
  }

  filter {
    name   = "is-public"
    values = ["true"]
  }

  filter {
    name   = "state"
    values = ["available"]
  }
}
```

With the [InfraHouse ECS module](https://github.com/infrahouse/terraform-aws-ecs), pass it as `ami_id`:

```hcl
module "ecs" {
  source  = "registry.infrahouse.com/infrahouse/ecs/aws"
  version = "8.5.1"
  # ...
  ami_id = data.aws_ami.al2023_ecs.id
}
```

In your own launch template, give the host the same user data as AWS's image:

```hcl
resource "aws_launch_template" "ecs" {
  image_id  = data.aws_ami.al2023_ecs.id
  user_data = base64encode("#!/bin/bash\necho ECS_CLUSTER=${aws_ecs_cluster.this.name} >> /etc/ecs/ecs.config\n")
  # ...
}
```

### AWS CLI

```bash
aws ec2 describe-images --owners 628654596326 \
    --filters "Name=name,Values=infrahouse-al2023-ecs-x86_64-*" "Name=is-public,Values=true" \
    --query 'sort_by(Images, &CreationDate)[-1].ImageId' --output text
```

### Why there's no SSM parameter

AWS's `/aws/service/...` parameters are readable from any account because AWS publishes them. Nobody else can
publish a parameter like that. This pipeline's own parameter, `/infrahouse/al2023-ecs/latest/x86_64`, exists only in
the account that builds the image. Look the image up by owner and name instead, as shown above.

## Good to Know

* **Apply within 7 days of a new image.** An image stays public while it's the newest one, and for 7 days after
  a newer one comes out. After that, other accounts can't launch new instances from it. Instances that are already
  running keep running, but an Auto Scaling group whose launch template still names the image can't launch new
  ones. So don't pin an image ID: look it up at plan time, as shown above, and apply at least once a week. If
  you need to keep one image for longer, copy it into your own account with `aws ec2 copy-image`.
* **How often a new image comes out:** whenever AWS updates its ECS-optimized image or Amazon Linux ships a release.
  In the 90 days to December 2026, that would have been up to about three times a week; in the pipeline's first
  weeks it was about five times a week. A run checks every 6 hours.
* **Every image is tested before it's published.** It has to boot, register with an ECS cluster, run a task, and
  run the patched kernel.
* **What's different from AWS's image:** the kernel and the security updates come from the newest Amazon Linux 2023
  release, and `/etc/amazon-linux-release` names that release. Docker, containerd, runc and ecs-init stay at AWS's
  versions.

## How It's Built

A GitHub Actions workflow in this repository builds, tests and publishes the image:

1. It starts from AWS's recommended ECS-optimized image.
2. It applies the newest Amazon Linux release's security updates with `dnf`.
3. It tests the image in a real ECS cluster.
4. Only if the test passes, it makes the image public in the four regions.
5. It retires old images by age.

[docs/pipeline.md](docs/pipeline.md) covers the details: what the build changes and checks, the test gate, change
detection, publishing, retention, the schedule, the AWS resources, and how to run the build by hand.
