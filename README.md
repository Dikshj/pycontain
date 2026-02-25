# Mini-Docker 🐳

A minimal container runtime in Python that demonstrates real Linux kernel isolation primitives.

**This is not a toy.** It uses the same syscalls and kernel features that Docker uses —
just without the thousands of lines of Go, image management, and networking.

## What You'll Learn

| Concept | Linux Feature | Docker Equivalent |
|---------|---------------|-------------------|
| Process isolation | PID namespace (`unshare(CLONE_NEWPID)`) | Each container has PID 1 |
| Filesystem isolation | `chroot` + mount namespace | Container sees only its rootfs |
| Hostname isolation | UTS namespace + `sethostname` | `docker run --hostname` |
| Memory limits | cgroups v2 `memory.max` | `docker run --memory` |
| CPU limits | cgroups v2 `cpu.max` | `docker run --cpus` |
| IPC isolation | IPC namespace | Separate shared memory/semaphores |
| Network isolation | NET namespace | Separate network stack |

## Quick Start

```bash
# 1. Prepare the container filesystem
sudo python3 mini_docker.py setup-rootfs

# 2. Run a container!
sudo python3 mini_docker.py run /bin/sh

# 3. With resource limits
sudo python3 mini_docker.py run --mem=100m --cpu=0.5 --hostname=mybox /bin/sh
```

## Project Structure

```
mini-docker/
├── mini_docker.py      # Complete container runtime (the main event)
├── examples.py         # Phase-by-phase standalone demos
├── ARCHITECTURE.md     # Technical architecture deep-dive
├── TESTING.md          # Step-by-step testing guide
└── README.md           # This file
```

## Learning Path

1. **Read** `ARCHITECTURE.md` — understand the three walls of a container
2. **Run** `examples.py` — see each concept in isolation
3. **Read** `mini_docker.py` — follow the code from CLI → namespaces → cgroups → exec
4. **Test** with `TESTING.md` — verify everything works
5. **Extend** — add overlayfs, network setup, user namespaces

## Requirements

- Linux (kernel 5.8+ recommended)
- Python 3.11+
- Root access
- cgroups v2 (check: `ls /sys/fs/cgroup/cgroup.controllers`)
- busybox-static (auto-installed if missing)

## CLI Reference

```
mini_docker.py run [OPTIONS] COMMAND [ARGS...]
    --mem=SIZE       Memory limit (100m, 1g, 524288)
    --cpu=FRACTION   CPU limit (0.5 = 50% of one core)
    --hostname=NAME  Container hostname (default: mini-docker)
    --rootfs=PATH    Custom rootfs path

mini_docker.py setup-rootfs
    Create a minimal rootfs using busybox

mini_docker.py info
    Show system compatibility information
```

## How It Differs from Docker

Docker does everything this project does, plus:
- **Image layers** via overlayfs (we use a flat directory)
- **Networking** with bridge interfaces, veth pairs, and iptables (we create an empty netns)
- **Security** with seccomp, AppArmor, and capability dropping (we have none)
- **Registry** for pulling/pushing images (we build rootfs locally)
- **Init process** (tini) for signal handling and zombie reaping (we exec directly)

But the core mechanism — namespaces + cgroups + filesystem isolation — is identical.
