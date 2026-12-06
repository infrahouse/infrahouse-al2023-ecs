#!/usr/bin/env bash
#
# Runs on the build instance, as root. Packer calls it once per phase (see packer.pkr.hcl):
#
#   PHASE=patch    apply the newest AL2023 release's security updates (al2023_ecs/patch.py apply)
#   PHASE=verify   after the reboot: prove the patched kernel boots, drop the old one (patch.py verify-boot)
#   PHASE=cleanup  remove what this instance's life left on the disk, before Packer images it
#
# PATCH_SCRIPT and FACTS_FILE come from the template: where Packer uploaded patch.py, and where it records
# what it found.

set -eux
set -o pipefail

wait_for_cloud_init() {
    # cloud-init's per-boot work (repository variables under /etc/dnf/vars among it) finishes after sshd
    # accepts connections. dnf must not start before it.
    #
    # The exit code is reported but not fatal: `--wait` returns cloud-init's health, and all this needs is
    # that it has finished.
    cloud-init status --wait || echo "WARNING: cloud-init finished in a non-ok state: $(cloud-init status)" >&2
}

stop_ecs_agent() {
    # AWS's image enables the ECS agent, so it starts at every boot of the build instance, finds no
    # instance profile, and keeps retrying. Stopped so it competes with nothing and records no more state.
    systemctl stop ecs
}

phase_patch() {
    wait_for_cloud_init
    stop_ecs_agent
    python3 "${PATCH_SCRIPT}" apply --facts "${FACTS_FILE}"
}

phase_verify() {
    wait_for_cloud_init
    stop_ecs_agent
    python3 "${PATCH_SCRIPT}" verify-boot --facts "${FACTS_FILE}"
}

remove_ecs_state() {
    # This instance booted the ECS image twice; the agent ran both times. AWS's guidance for an image made
    # from a container instance: it must not carry /var/lib/ecs/data, or instances launched from it start
    # with this instance's agent state. ecs-init replaces the stopped agent container at the next start.
    stop_ecs_agent
    if docker container inspect ecs-agent >/dev/null 2>&1; then
        docker rm --force ecs-agent
    fi
    systemctl stop docker.socket docker containerd
    rm -rf /var/lib/ecs/data/* /var/log/ecs/*
}

remove_instance_identity() {
    # What AWS's own ECS image build removes before it registers the image (scripts/cleanup.sh in
    # aws/amazon-ecs-ami): cloud-init's record of this instance, SSH host keys, every authorized_keys
    # (the build key's public half must not open instances launched from the image), the machine ID.
    cloud-init clean --logs
    rm -f /etc/ssh/ssh_host_*
    rm -f /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys
    rm -f /etc/hostname /var/lib/dhclient/dhclient*.lease
    : > /etc/machine-id
}

remove_logs_and_caches() {
    dnf clean all
    rm -rf /var/cache/dnf /var/lib/dnf/history*
    rm -rf /var/log/journal/* /var/log/amazon/ssm
    rm -f /var/log/audit/audit.log /var/log/secure /var/log/wtmp /var/log/messages /var/log/cron /var/log/dnf*.log*
    # patch.py and its facts are in /var/tmp; Packer has already downloaded the facts.
    rm -rf /var/tmp/* /tmp/*
}

phase_cleanup() {
    remove_ecs_state
    remove_logs_and_caches
    remove_instance_identity
}

case "${PHASE:-}" in
    patch) phase_patch ;;
    verify) phase_verify ;;
    cleanup) phase_cleanup ;;
    *)
        echo "FATAL: PHASE must be patch, verify or cleanup; got '${PHASE:-}'" >&2
        exit 1
        ;;
esac
