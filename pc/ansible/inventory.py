#!/usr/bin/env python3
"""Ansible inventory for the house PC, built from the /pc installers' ~/.ssh/pc_hosts
(lines: <linux|windows> <host> <port> <user>). Groups: windows, linux.

Windows logs in as the same user as /pc (an Administrator; its key line is in
administrators_authorized_keys) with the Ansible key; cmd stays sshd's default shell, so /pc's
forced command is untouched. Omarchy logs in as the pc-ansible user that pc/install-ansible-linux.sh
makes (sudo without a password, key only, only from the Pi).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SSH = Path.home() / ".ssh"
HOSTS = Path(os.path.expanduser(os.environ.get("PC_HOSTS_FILE") or str(SSH / "pc_hosts")))
KEY = Path(os.path.expanduser(os.environ.get("PC_ANSIBLE_KEY") or str(SSH / "pc_ansible_ed25519")))
NAME = (os.environ.get("PC_NAME") or "GamingPC").lower()


def inventory() -> dict:
    inv: dict = {"_meta": {"hostvars": {}},
                 "all": {"children": ["windows", "linux"],
                         "vars": {"ansible_ssh_private_key_file": str(KEY),
                                  "ansible_ssh_common_args": f"-o UserKnownHostsFile={SSH / 'pc_known_hosts'}"}},
                 "windows": {"hosts": []}, "linux": {"hosts": []}}
    try:
        lines = HOSTS.read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split()
        if len(parts) != 4 or parts[0] not in ("windows", "linux") or not parts[2].isdigit():
            continue
        os_name, host, port, user = parts
        name = f"{NAME}-{os_name}"
        hv = {"ansible_host": host, "ansible_port": int(port)}
        if os_name == "windows":
            hv.update(ansible_user=user, ansible_connection="ssh", ansible_shell_type="cmd")
        else:
            hv.update(ansible_user="pc-ansible", ansible_become=True)
        inv[os_name]["hosts"] = [name]
        inv["_meta"]["hostvars"][name] = hv
    return inv


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--host":
        print(json.dumps(inventory()["_meta"]["hostvars"].get(sys.argv[2] if len(sys.argv) > 2 else "", {})))
    else:
        print(json.dumps(inventory(), indent=1))
