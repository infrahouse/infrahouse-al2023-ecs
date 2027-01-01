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

# Where the SSM agent keeps its state and its logs.
SSM_DIRECTORIES=(/var/lib/amazon/ssm /var/log/amazon/ssm)
# Settings of its unit that end with the instance's memory.
SSM_UNIT_OVERRIDES=/run/systemd/system/amazon-ssm-agent.service.d
SSH_DIRECTORY=/etc/ssh
MACHINE_ID=/etc/machine-id

wait_for_cloud_init() {
    # cloud-init's per-boot work (repository variables under /etc/dnf/vars among it) finishes after sshd
    # accepts connections. dnf must not start before it.
    #
    # The exit code is reported but not fatal: `--wait` returns cloud-init's health, and all this needs is
    # that it has finished.
    cloud-init status --wait || echo "WARNING: cloud-init finished in a non-ok state: $(cloud-init status)" >&2
}

stop_ecs_agent() {
    # AWS's image enables the ECS agent, so it starts at every boot of the build instance. It finds the
    # instance profile's credentials, which allow nothing in ECS, so it can't register and exits, and
    # ecs-init starts it again and again. Stopped so it competes with nothing and records no more state.
    systemctl stop ecs
}

hold_ssm_agent() {
    # Packer's connection is a session of the SSM agent, and Packer cuts it when the agent is away for two of
    # its checks, 5 seconds apart. An upgrade of the agent's package restarts the agent, which takes that long.
    # Masked, the running agent is left alone; the upgraded one starts with the reboot.
    systemctl mask --runtime amazon-ssm-agent
}

release_ssm_agent() {
    systemctl unmask --runtime amazon-ssm-agent
}

phase_patch() {
    wait_for_cloud_init
    stop_ecs_agent
    hold_ssm_agent
    python3 "${PATCH_SCRIPT}" apply --facts "${FACTS_FILE}"
    release_ssm_agent
}

phase_verify() {
    wait_for_cloud_init
    stop_ecs_agent
    python3 "${PATCH_SCRIPT}" verify-boot --facts "${FACTS_FILE}"
}

remove_ecs_container() {
    # An empty answer means there is no such container. An error means nothing of the kind: the container's
    # configuration and logs may still be on the disk, so a failed query ends the phase, and so does a failed removal.
    local containers container
    containers=$(docker container ls --all --quiet --filter name=ecs-agent)
    for container in ${containers}; do
        docker rm --force "${container}"
    done
}

remove_ecs_state() {
    # This instance booted the ECS image twice; the agent ran both times. AWS's guidance for an image made
    # from a container instance: it must not carry /var/lib/ecs/data, or instances launched from it start
    # with this instance's agent state. ecs-init replaces the stopped agent container at the next start.
    stop_ecs_agent
    remove_ecs_container
    systemctl stop docker.socket docker containerd
    rm -rf /var/lib/ecs/data/* /var/log/ecs/*
    # containerd's database keeps the removed container's record in its free pages, this instance's host name in
    # it. Nothing else is there, as Docker keeps its images itself; containerd starts a new one.
    rm -f /var/lib/containerd/io.containerd.metadata.v1.bolt/meta.db
}

overwrite_files() {
    # Takes find's arguments, and overwrites the files it finds, for what must not be read from the image: private
    # keys. A deleted file's content stays in the file system's free blocks, the snapshot has those too, and the image
    # is public. shred writes to the file's own blocks and waits for the disk. If it can't, the phase fails.
    find "$@" -type f -exec shred --iterations=1 {} +
}

remove_instance_identity() {
    # What AWS's own ECS image build removes before it registers the image (scripts/cleanup.sh in
    # aws/amazon-ecs-ami): cloud-init's record of this instance, SSH host keys, every authorized_keys
    # (the build key's public half must not open instances launched from the image), the machine ID.
    cloud-init clean --logs
    overwrite_files "${SSH_DIRECTORY}" -name 'ssh_host_*'
    rm -f "${SSH_DIRECTORY}"/ssh_host_*
    rm -f /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys
    rm -f /etc/hostname /var/lib/dhclient/dhclient*.lease
    : > "${MACHINE_ID}"
}

remove_logs_and_caches() {
    dnf clean all
    rm -rf /var/cache/dnf /var/lib/dnf/history*
    # journald moves to /run first. Otherwise it makes the journal anew for what comes until the instance stops:
    # the SSM agent's last messages, and this instance's host name on each.
    journalctl --relinquish-var
    rm -rf /var/log/journal/*
    rm -f /var/log/audit/audit.log /var/log/secure /var/log/wtmp /var/log/messages /var/log/cron /var/log/dnf*.log*
    # patch.py and its facts are in /var/tmp; Packer has already downloaded the facts.
    rm -rf /var/tmp/* /tmp/*
}

remove_ssm_state() {
    # The SSM agent registered this instance with Session Manager, and wrote its ID, its registration and keys,
    # its sessions and its logs to the disk. AWS's image brings the same of the instance it was built on.
    #
    # The agent writes until the instance stops, and this phase's connection is a session of it: stopped here, it
    # would race Packer for the phase's result. So it goes on running, on copies of the directories in memory. They
    # are mounted over the ones on the disk, which are overwritten and emptied underneath.
    local disk dir
    disk=$(mktemp -d -p /run)
    mount --bind / "${disk}"
    # Otherwise the mounts below would show up in this view of the disk too, and hide what is to be removed.
    mount --make-private "${disk}"

    # At the shutdown, the agent and its session workers stop before the directories are unmounted, so what they
    # write last stays off the disk as well. Like the mounts, this is gone with the instance's memory.
    mkdir -p "${SSM_UNIT_OVERRIDES}"
    cat > "${SSM_UNIT_OVERRIDES}/50-build.conf" <<EOF
[Unit]
RequiresMountsFor=${SSM_DIRECTORIES[*]}
[Service]
KillMode=mixed
EOF

    for dir in "${SSM_DIRECTORIES[@]}"; do
        mount -t tmpfs -o mode=0700 tmpfs "${dir}"
        cp --archive "${disk}${dir}/." "${dir}/"
        overwrite_files "${disk}${dir}"
        find "${disk}${dir}" -mindepth 1 -delete
    done
    systemctl daemon-reload

    for dir in "${SSM_DIRECTORIES[@]}"; do
        if mountpoint --quiet "${disk}${dir}" || [[ -n "$(find "${disk}${dir}" -mindepth 1)" ]]; then
            echo "FATAL: the SSM agent's state is still on the disk, in ${dir}" >&2
            exit 1
        fi
    done
    umount "${disk}"
}

phase_cleanup() {
    remove_ecs_state
    remove_logs_and_caches
    remove_instance_identity
    remove_ssm_state
}

main() {
    case "${PHASE:-}" in
        patch) phase_patch ;;
        verify) phase_verify ;;
        cleanup) phase_cleanup ;;
        *)
            echo "FATAL: PHASE must be patch, verify or cleanup; got '${PHASE:-}'" >&2
            exit 1
            ;;
    esac
}

# Sourced, by tests/test_provision.py, the script only defines its functions.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main
fi
