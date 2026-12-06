// packer.pkr.hcl
//
// packer-build.py picks the base image and computes the name and tags; this template takes them as
// variables. Run it through packer-build.py, which also tags the image with what the provisioner applied
// and removes anything the build leaves behind.
packer {
  required_version = ">= 1.10.0"
  required_plugins {
    amazon = {
      source = "github.com/hashicorp/amazon"
      // Exact, like every other dependency here. 1.3.x tags the temporary key pair and security group with
      // run_tags, which is how packer-build.py finds them if Packer dies before deleting them.
      version = "1.3.10"
    }
  }
}

variable "region" {
  type = string
}

variable "source_ami" {
  type        = string
  description = "AWS's recommended ECS-optimized AL2023 image, as packer-build.py read it from SSM."
}

variable "ami_name" {
  type = string
}

variable "ami_tags" {
  type        = map(string)
  description = "Tags for the image and its snapshot."
}

variable "run_tags" {
  type        = map(string)
  description = "Tags for everything the build launches: instance, volume, temporary key pair and security group."
}

variable "instance_type" {
  type    = string
  default = "t3.small"
}

variable "subnet_id" {
  type = string
}

// The next three are empty for a build with a temporary network: Packer then creates a key pair and a security
// group open to this host's public IP only, and deletes both when the build ends.
variable "security_group_id" {
  type    = string
  default = ""
}

variable "ssh_keypair_name" {
  type    = string
  default = ""
}

variable "ssh_private_key_file" {
  type    = string
  default = ""
}

variable "facts_file" {
  type        = string
  description = "Local path Packer downloads the provisioner's facts to."
}

locals {
  // On the instance. /var/tmp, not /tmp: /tmp is a tmpfs on AL2023, and the build reboots.
  patch_script = "/var/tmp/al2023_patch.py"
  facts_file   = "/var/tmp/al2023-ecs-build-facts.json"
  provision    = "chmod +x {{ .Path }}; {{ .Vars }} sudo -E {{ .Path }}"
}

source "amazon-ebs" "al2023_ecs" {
  region        = var.region
  source_ami    = var.source_ami
  instance_type = var.instance_type
  subnet_id     = var.subnet_id
  // The runner reaches the instance over its public IP, from the NAT gateway's address in CI.
  associate_public_ip_address               = true
  security_group_ids                        = var.security_group_id == "" ? [] : [var.security_group_id]
  temporary_security_group_source_public_ip = var.security_group_id == ""
  ssh_username                              = "ec2-user"
  ssh_keypair_name                          = var.ssh_keypair_name
  ssh_private_key_file                      = var.ssh_private_key_file

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required"
  }

  ami_name        = var.ami_name
  ami_description = "AWS's ECS-optimized Amazon Linux 2023 image with the newest AL2023 release's security updates"
  // Kept from AWS's image: instances launched from it default to IMDSv2 only.
  imds_support  = "v2.0"
  ena_support   = true
  sriov_support = true
  ebs_optimized = true

  // Private: no ami_groups, ami_users or snapshot_users, and no ami_regions. Publishing comes after the
  // test gate (IH-210, slices 4 and 5).
  tags     = var.ami_tags
  run_tags = var.run_tags
  // run_tags doesn't reach the volumes the instance launches with; this does.
  run_volume_tags = var.run_tags
}

build {
  name    = "infrahouse-al2023-ecs"
  sources = ["source.amazon-ebs.al2023_ecs"]

  provisioner "file" {
    source      = "al2023_ecs/patch.py"
    destination = local.patch_script
  }

  // Each phase has a timeout: a stuck cloud-init or dnf fails the build here, and Packer cleans up as for any
  // failure, rather than holding the job until the workflow's timeout. Phases take a few minutes each.
  provisioner "shell" {
    execute_command  = local.provision
    script           = "provision.sh"
    environment_vars = ["PHASE=patch", "PATCH_SCRIPT=${local.patch_script}", "FACTS_FILE=${local.facts_file}"]
    timeout          = "15m"
  }

  // Boot the patched kernel, so the next phase can prove the image boots it.
  provisioner "shell" {
    inline            = ["sudo systemctl reboot"]
    expect_disconnect = true
    // Packer would remove its uploaded script after the command, over a connection the reboot has cut, and
    // fail the build on the timeout. The script is in /tmp, a tmpfs the reboot empties anyway.
    skip_clean = true
  }

  provisioner "shell" {
    execute_command     = local.provision
    script              = "provision.sh"
    environment_vars    = ["PHASE=verify", "PATCH_SCRIPT=${local.patch_script}", "FACTS_FILE=${local.facts_file}"]
    pause_before        = "30s"
    start_retry_timeout = "5m"
    timeout             = "10m"
  }

  provisioner "file" {
    direction   = "download"
    source      = local.facts_file
    destination = var.facts_file
  }

  // Last: it removes the SSH user's authorized_keys, so nothing can connect after it.
  provisioner "shell" {
    execute_command  = local.provision
    script           = "provision.sh"
    environment_vars = ["PHASE=cleanup", "PATCH_SCRIPT=${local.patch_script}", "FACTS_FILE=${local.facts_file}"]
    timeout          = "5m"
  }

  post-processor "manifest" {
    output     = "manifest.json"
    strip_path = true
  }
}
