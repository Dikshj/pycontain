# Testing Guide for Mini-Docker

## Prerequisites

You need a Linux machine (or VM) with:
- Kernel 5.8+ with cgroups v2
- Python 3.11+
- Root access (sudo)
- `busybox-static` package (installed automatically if missing)

### Check Your Setup

```bash
# Verify cgroups v2
ls /sys/fs/cgroup/cgroup.controllers
# Should show: cpuset cpu io memory hugetlb pids rdma misc

# Verify kernel version
uname -r
# Should be 5.8+

# Verify Python
python3 --version

# Check system info
sudo python3 mini_docker.py info
```

---

## Step 1: Run the Phase Demos

Start by running each phase independently to understand the concepts:

```bash
# Phase 1: PID namespace — see your process become PID 1
sudo python3 examples.py 1

# Phase 2: UTS namespace — change hostname without affecting host
sudo python3 examples.py 2

# Phase 3: Mount namespace — mounts invisible to host
sudo python3 examples.py 3

# Phase 4a: cgroups memory — set and verify memory limits
sudo python3 examples.py 4a

# Phase 4b: cgroups CPU — set and verify CPU throttling
sudo python3 examples.py 4b

# Phase 5: chroot — filesystem isolation
# (Requires rootfs — run setup first)
sudo python3 mini_docker.py setup-rootfs
sudo python3 examples.py 5

# Or run all at once:
sudo python3 examples.py all
```

---

## Step 2: Set Up the Rootfs

```bash
sudo python3 mini_docker.py setup-rootfs
```

Expected output:
```
[setup] Creating minimal rootfs at /tmp/mini-docker-rootfs
[setup] Rootfs ready at /tmp/mini-docker-rootfs
[setup] Contents: [PosixPath('/tmp/mini-docker-rootfs/bin/busybox'), ...]...
```

---

## Step 3: Run a Container

### Basic shell
```bash
sudo python3 mini_docker.py run /bin/sh
```

### Inside the container, try:
```sh
# Verify hostname
hostname
# → mini-docker

# Verify PID isolation (you are PID 1)
echo $$
# → 1

# List processes (only container processes visible)
ps aux

# Check filesystem
ls /
# → bin  dev  etc  home  lib  lib64  proc  root  sbin  sys  tmp  usr  var

# Verify you can't see host files
ls /home
# → (empty — host home dirs not visible)

# Check mounted filesystems
mount

# Exit
exit
```

### With resource limits
```bash
# 100MB memory, 50% CPU, custom hostname
sudo python3 mini_docker.py run --mem=100m --cpu=0.5 --hostname=testbox /bin/sh
```

Inside the container:
```sh
hostname
# → testbox

# Check memory limit (from the cgroup)
cat /proc/self/cgroup
```

### Run a one-off command
```bash
sudo python3 mini_docker.py run /bin/echo "Hello from a container!"
```

---

## Step 4: Verify Isolation

### Test 1: PID Isolation
From the HOST, while a container is running:
```bash
# In terminal 1 — start container:
sudo python3 mini_docker.py run /bin/sh

# In terminal 2 — observe from host:
ps aux | grep mini_docker
# You'll see the container's process with a host PID, but inside
# the container it thinks it's PID 1
```

### Test 2: Hostname Isolation
```bash
# Start container with custom hostname
sudo python3 mini_docker.py run --hostname=isolated /bin/sh

# Inside container:
hostname    # → isolated

# On host (another terminal):
hostname    # → (your actual hostname, unchanged)
```

### Test 3: Memory Limits
```bash
sudo python3 mini_docker.py run --mem=50m /bin/sh

# Inside container, try to allocate more than 50MB:
# (busybox dd can write to /dev/null from /dev/zero)
dd if=/dev/zero of=/tmp/bigfile bs=1M count=60
# This should trigger the OOM killer or fail
```

### Test 4: Filesystem Isolation
```bash
sudo python3 mini_docker.py run /bin/sh

# Inside container:
touch /tmp/container-file
ls /tmp/container-file    # → exists

# On host:
ls /tmp/mini-docker-rootfs/tmp/container-file
# → This file exists in the rootfs but NOT in the host's /tmp
```

### Test 5: cgroup Cleanup
```bash
# Run and exit a container
sudo python3 mini_docker.py run /bin/echo "test"

# Verify cgroup was cleaned up
ls /sys/fs/cgroup/mini-docker-*
# → Should show "No such file or directory"
```

---

## Troubleshooting

### "unshare failed: Operation not permitted"
**Cause**: Not running as root.
**Fix**: Use `sudo python3 mini_docker.py ...`

### "cgroups v2 not detected"
**Cause**: System uses cgroups v1 or hybrid mode.
**Fix**: Boot with `systemd.unified_cgroup_hierarchy=1` kernel parameter, or
add `cgroup_no_v1=all` to kernel cmdline.

### "Cannot enable cpu controller"
**Cause**: systemd owns the root cgroup and hasn't delegated controllers.
**Fix**: Create a systemd scope or slice:
```bash
sudo systemd-run --scope --slice=mini-docker python3 mini_docker.py run /bin/sh
```
Or delegate:
```bash
sudo mkdir -p /sys/fs/cgroup/user.slice
echo "+cpu +memory" | sudo tee /sys/fs/cgroup/cgroup.subtree_control
```

### "busybox not found"
**Fix**: Install it manually:
```bash
sudo apt-get install busybox-static
```

### Container shell exits immediately
**Cause**: busybox symlinks may be broken.
**Fix**: Re-create the rootfs:
```bash
sudo rm -rf /tmp/mini-docker-rootfs
sudo python3 mini_docker.py setup-rootfs
```

---

## Understanding the Output

When you run a container, you'll see output like:

```
[host] Starting container a1b2c3d4e5f6        ← unique container ID
[host] Command: /bin/sh                        ← what we're running
[host] Hostname: mini-docker                   ← UTS namespace hostname
[cgroup] Available controllers: cpu memory ...  ← what limits we can set
[cgroup] Created cgroup at /sys/fs/cgroup/...  ← cgroup directory created
[cgroup] Set memory.max = 104857600 bytes      ← 100MB limit applied
[cgroup] Set cpu.max = 50000 100000            ← 50% CPU limit applied
[host] Creating namespaces: PID, MNT, UTS ...  ← namespace creation
[host] Container process forked: host PID=1234 ← the fork happened
[cgroup] Added PID 1234 to cgroup ...          ← process is now limited
[container] Hostname set to 'mini-docker'      ← inside the container now
[container] Mounts prepared                    ← /proc, /sys, /dev ready
[container] chroot complete ...                ← filesystem isolated
[container] Executing: /bin/sh                 ← about to exec
============================================================
/ #                                            ← you're in the container!
```
