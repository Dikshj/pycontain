# Mini-Docker: A Minimal Container Runtime in Python

## Architecture Overview

A container is **not** a VM. It's a regular Linux process with three walls around it:

```
┌──────────────────────────────────────────────────────────┐
│                    HOST KERNEL (shared)                   │
│                                                          │
│  ┌─────────────────────────────────────────────────────┐ │
│  │              CONTAINER (isolated process)            │ │
│  │                                                     │ │
│  │  ┌─────────────┐ ┌──────────┐ ┌──────────────────┐ │ │
│  │  │ NAMESPACES  │ │ CGROUPS  │ │ FILESYSTEM (chroot)│ │ │
│  │  │             │ │          │ │                    │ │ │
│  │  │ PID: own 1  │ │ CPU: 50% │ │ /rootfs/          │ │ │
│  │  │ UTS: host   │ │ MEM:100M │ │   ├── bin/        │ │ │
│  │  │ MNT: mounts │ │          │ │   ├── lib/        │ │ │
│  │  │ IPC: queues │ │          │ │   ├── proc/       │ │ │
│  │  │ NET: stack  │ │          │ │   └── ...         │ │ │
│  │  └─────────────┘ └──────────┘ └──────────────────────┘ │ │
│  └─────────────────────────────────────────────────────┘ │
└──────────────────────────────────────────────────────────┘
```

### Wall 1: Namespaces (What you can SEE)

Namespaces partition kernel resources so that one set of processes sees one set
of resources, and another set sees a different set. There are 8 namespace types;
we use 5:

| Namespace | Flag          | Isolates                                    |
|-----------|---------------|---------------------------------------------|
| PID       | CLONE_NEWPID  | Process IDs — container sees its init as PID 1 |
| MNT       | CLONE_NEWNS   | Mount points — container has own mount table |
| UTS       | CLONE_NEWUTS  | Hostname and domain name                    |
| IPC       | CLONE_NEWIPC  | System V IPC, POSIX message queues          |
| NET       | CLONE_NEWNET  | Network stack, interfaces, routing tables   |

**Key syscalls**: `unshare(2)` (dissociate current process), `clone(2)` (fork with flags)

### Wall 2: Cgroups (What you can USE)

Control Groups limit, account for, and isolate resource usage. We use cgroups v2
(unified hierarchy) mounted at `/sys/fs/cgroup/`.

| Controller | File                    | Effect                      |
|------------|-------------------------|-----------------------------|
| memory     | memory.max              | Hard memory limit in bytes  |
| cpu        | cpu.max                 | CPU bandwidth (quota/period)|

**Mechanism**: Write limits to files, then write the PID to `cgroup.procs`.

### Wall 3: Filesystem Isolation (Where you can GO)

`chroot(2)` changes the apparent root directory for a process. Combined with the
mount namespace, the container sees only its own filesystem tree.

**Why not pivot_root?** `pivot_root` is more secure (it actually moves the old
root to a mountpoint you can unmount), but `chroot` is simpler to understand
and sufficient for educational purposes.

---

## How Mini-Docker Differs from Real Docker

| Feature              | Docker                          | Mini-Docker                   |
|----------------------|---------------------------------|-------------------------------|
| Image format         | OCI layers, overlay fs          | Simple directory (rootfs)     |
| Networking           | bridge, veth pairs, iptables    | New net namespace (isolated)  |
| Storage driver       | overlayfs, btrfs, zfs           | chroot into a directory       |
| Security             | seccomp, AppArmor, capabilities | None (educational)            |
| Cgroup driver        | systemd or cgroupfs             | Direct cgroupfs v2 writes     |
| Container lifecycle  | create/start/stop/rm            | run only                      |
| Image registry       | Docker Hub, pull/push           | None                          |
| Init system          | tini / --init                   | Direct exec                   |

---

## Phases

### Phase 1: Process Isolation with Namespaces
Understand unshare(), create child process in new namespaces.

### Phase 2: Filesystem Isolation with chroot
Prepare a rootfs, chroot into it, mount /proc.

### Phase 3: Resource Limits with cgroups v2
Create cgroup, set memory.max and cpu.max, assign process.

### Phase 4: CLI and Container Lifecycle
Argparse CLI, clean startup/shutdown, signal handling.

### Phase 5: Putting It All Together
Full working mini_docker.py with all features combined.

---

## Security Limitations

1. **No seccomp filters** — container process can make any syscall
2. **No capability dropping** — container runs with all root capabilities
3. **No AppArmor/SELinux** — no MAC enforcement
4. **chroot is escapable** — a root process inside chroot can escape
5. **No user namespace mapping** — container root = host root
6. **No network isolation setup** — net namespace is empty (no lo, no veth)
7. **Signal propagation** — no proper init to reap zombies

---

## Future Extensions

1. **Network namespace with veth pairs** — create bridge, veth, NAT
2. **OverlayFS** — layer a writable dir over a read-only image
3. **Image pulling** — download and unpack OCI/Docker images
4. **User namespaces** — map container root to unprivileged host user
5. **Seccomp profiles** — block dangerous syscalls
6. **pivot_root** — replace chroot with the more secure alternative
7. **exec into running container** — nsenter equivalent
8. **Volume mounts** — bind-mount host directories into container
