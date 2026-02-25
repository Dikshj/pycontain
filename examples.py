#!/usr/bin/env python3
"""
Phase-by-Phase Standalone Examples
====================================

Each example demonstrates ONE Linux concept in isolation.
Run each independently to understand how containers work piece by piece.

All examples require: sudo python3 examples.py
"""

import os
import sys
import ctypes
import ctypes.util
import time
import signal
from pathlib import Path

libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)

# Namespace flags
CLONE_NEWPID  = 0x20000000
CLONE_NEWNS   = 0x00020000
CLONE_NEWUTS  = 0x04000000
CLONE_NEWIPC  = 0x08000000
CLONE_NEWNET  = 0x40000000

MS_NOSUID  = 0x00000002
MS_NODEV   = 0x00000004
MS_NOEXEC  = 0x00000008
MS_PRIVATE = 1 << 18
MS_REC     = 0x00004000

# ============================================================================
# PHASE 1: PID Namespace Isolation
# ============================================================================

def demo_pid_namespace():
    """
    CONCEPT: PID Namespace
    ----------------------
    A PID namespace gives a process its own view of the process ID space.
    The first process in a new PID namespace becomes PID 1 — the init
    process of that namespace.

    WHY IT MATTERS: In Docker, each container thinks it has its own
    set of PIDs starting from 1. `ps aux` inside a container only shows
    the container's processes. This is achieved with PID namespaces.

    SYSCALL: unshare(CLONE_NEWPID)
      - Creates a new PID namespace
      - The calling process stays in the OLD namespace
      - The NEXT fork()'d child enters the NEW namespace as PID 1

    IMPORTANT SUBTLETY:
      unshare(CLONE_NEWPID) does NOT move the current process.
      Only children forked AFTER unshare will be in the new namespace.
      This is why we must fork() after calling unshare().
    """
    print("\n" + "=" * 60)
    print("PHASE 1: PID Namespace Isolation")
    print("=" * 60)

    print(f"\n[parent] My PID (host namespace): {os.getpid()}")

    # Create a new PID namespace for future children
    ret = libc.unshare(ctypes.c_int(CLONE_NEWPID))
    if ret == -1:
        errno = ctypes.get_errno()
        print(f"[parent] unshare failed: {os.strerror(errno)}")
        print("[parent] Are you running as root?")
        return

    print("[parent] unshare(CLONE_NEWPID) succeeded")
    print("[parent] Forking child into new PID namespace...")

    pid = os.fork()

    if pid == 0:
        # CHILD: now PID 1 in the new PID namespace
        # But os.getpid() may still show the host PID because Python
        # caches it. Reading /proc/self/status gives the true namespace PID.
        try:
            status = Path("/proc/self/status").read_text()
            for line in status.split("\n"):
                if line.startswith("NSpid:"):
                    # NSpid shows PID in each namespace: "NSpid: 12345  1"
                    # The last number is the PID in the innermost namespace
                    pids = line.split(":")[1].strip().split()
                    print(f"\n[child] NSpid: host={pids[0]}, container={pids[-1]}")
                    print(f"[child] I am PID {pids[-1]} in my PID namespace!")
                    if pids[-1] == "1":
                        print("[child] ✓ I am PID 1 — the init process of my namespace!")
        except Exception as e:
            print(f"[child] Reading status: {e}")

        os._exit(0)
    else:
        os.waitpid(pid, 0)
        print(f"\n[parent] Child (host PID {pid}) finished")
        print("[parent] In the child's PID namespace, it was PID 1")


# ============================================================================
# PHASE 2: UTS Namespace (Hostname Isolation)
# ============================================================================

def demo_uts_namespace():
    """
    CONCEPT: UTS Namespace
    ----------------------
    UTS stands for "Unix Time-Sharing" (historical name). This namespace
    isolates the hostname and NIS domain name.

    WHY IT MATTERS: When you run `docker run --hostname=myapp`, Docker
    creates a UTS namespace so that `hostname` inside the container
    returns "myapp" without affecting the host.

    SYSCALL: unshare(CLONE_NEWUTS) + sethostname()
    """
    print("\n" + "=" * 60)
    print("PHASE 2: UTS Namespace (Hostname)")
    print("=" * 60)

    import socket
    original_hostname = socket.gethostname()
    print(f"\n[parent] Host hostname: {original_hostname}")

    pid = os.fork()

    if pid == 0:
        # Create new UTS namespace in child
        ret = libc.unshare(ctypes.c_int(CLONE_NEWUTS))
        if ret == -1:
            print(f"[child] unshare failed: {os.strerror(ctypes.get_errno())}")
            os._exit(1)

        # Set hostname — only affects our UTS namespace
        new_name = b"my-container"
        libc.sethostname(new_name, len(new_name))

        print(f"[child] Container hostname: {socket.gethostname()}")
        print("[child] ✓ Hostname changed only inside this namespace!")

        os._exit(0)
    else:
        os.waitpid(pid, 0)
        print(f"[parent] Host hostname is still: {socket.gethostname()}")
        print("[parent] ✓ Host was NOT affected by child's sethostname()")


# ============================================================================
# PHASE 3: Mount Namespace
# ============================================================================

def demo_mount_namespace():
    """
    CONCEPT: Mount Namespace
    -----------------------
    A mount namespace gives a process its own view of the mount table.
    Mounts (and unmounts) inside the namespace are invisible to the host.

    WHY IT MATTERS: Containers need to mount their own /proc, /sys, /dev
    without affecting the host. The mount namespace makes this possible.

    SYSCALL: unshare(CLONE_NEWNS) + mount()

    KEY DETAIL: Mount propagation
      - By default, new mount namespaces may still share mount events
        with the parent (via "shared" propagation).
      - We set all mounts to "private" (MS_PRIVATE | MS_REC) to prevent
        any mount events from leaking between namespaces.
    """
    print("\n" + "=" * 60)
    print("PHASE 3: Mount Namespace")
    print("=" * 60)

    def mount(src, tgt, fstype, flags, data=""):
        ret = libc.mount(
            src.encode() if src else None,
            tgt.encode(),
            fstype.encode() if fstype else None,
            ctypes.c_ulong(flags),
            data.encode() if data else None,
        )
        if ret == -1:
            raise OSError(ctypes.get_errno(), f"mount failed: {os.strerror(ctypes.get_errno())}")

    pid = os.fork()

    if pid == 0:
        # Create new mount namespace
        ret = libc.unshare(ctypes.c_int(CLONE_NEWNS))
        if ret == -1:
            print(f"[child] unshare failed: {os.strerror(ctypes.get_errno())}")
            os._exit(1)

        # Make all mounts private (no propagation to host)
        mount("none", "/", "", MS_REC | MS_PRIVATE)

        # Mount a tmpfs — this is invisible to the host
        test_dir = "/tmp/mini-docker-mount-test"
        os.makedirs(test_dir, exist_ok=True)
        mount("tmpfs", test_dir, "tmpfs", 0, "size=1M")

        # Write a file to prove it exists
        test_file = os.path.join(test_dir, "container-was-here.txt")
        with open(test_file, "w") as f:
            f.write("This file exists only in the container's mount namespace!\n")

        print(f"[child] Mounted tmpfs at {test_dir}")
        print(f"[child] Created file: {test_file}")
        print(f"[child] File exists in container: {os.path.exists(test_file)}")

        os._exit(0)
    else:
        os.waitpid(pid, 0)
        test_file = "/tmp/mini-docker-mount-test/container-was-here.txt"
        exists = os.path.exists(test_file)
        print(f"[parent] File exists on host: {exists}")
        if not exists:
            print("[parent] ✓ Mount was isolated — tmpfs is invisible to host!")
        else:
            print("[parent] Note: file visible (mount propagation — see PRIVATE flag)")


# ============================================================================
# PHASE 4: cgroups v2 — Resource Limiting
# ============================================================================

def demo_cgroups_memory():
    """
    CONCEPT: cgroups v2 Memory Controller
    --------------------------------------
    Control Groups limit how many resources a process can consume.
    The memory controller caps RAM usage. If a process exceeds its
    memory.max limit, the kernel's OOM killer terminates it.

    HOW IT WORKS:
      1. Create a directory under /sys/fs/cgroup/
      2. Write the limit to memory.max (in bytes)
      3. Write the PID to cgroup.procs
      4. The limit is now enforced!

    WHY IT MATTERS: Docker's --memory flag uses exactly this mechanism.
    When you say `docker run --memory=100m`, Docker writes 104857600
    to memory.max in a cgroup.
    """
    print("\n" + "=" * 60)
    print("PHASE 4: cgroups v2 — Memory Limits")
    print("=" * 60)

    cgroup_root = Path("/sys/fs/cgroup")
    if not (cgroup_root / "cgroup.controllers").exists():
        print("[demo] cgroups v2 not available. Skipping.")
        return

    cgroup_name = "mini-docker-demo-memory"
    cgroup_path = cgroup_root / cgroup_name

    try:
        # Enable memory controller
        try:
            (cgroup_root / "cgroup.subtree_control").write_text("+memory")
        except OSError:
            pass

        # Create cgroup
        cgroup_path.mkdir(exist_ok=True)
        print(f"[demo] Created cgroup at {cgroup_path}")

        # Set a 50MB memory limit
        limit_bytes = 50 * 1024 * 1024  # 50 MB
        (cgroup_path / "memory.max").write_text(str(limit_bytes))
        print(f"[demo] Set memory.max = {limit_bytes} bytes ({limit_bytes // 1024 // 1024} MB)")

        # Read back the limit to verify
        actual = (cgroup_path / "memory.max").read_text().strip()
        print(f"[demo] Verified memory.max = {actual}")

        # Fork a child and put it in the cgroup
        pid = os.fork()
        if pid == 0:
            # Child: just show we're in the cgroup
            print(f"\n[child] PID: {os.getpid()}")
            current = int((cgroup_path / "memory.current").read_text().strip())
            print(f"[child] Current memory usage: {current / 1024 / 1024:.2f} MB")
            print(f"[child] Memory limit: {limit_bytes / 1024 / 1024:.0f} MB")
            print("[child] ✓ Memory limit is enforced! Exceeding it triggers OOM killer.")
            os._exit(0)
        else:
            # Add child to cgroup
            (cgroup_path / "cgroup.procs").write_text(str(pid))
            print(f"[parent] Added child PID {pid} to cgroup")
            os.waitpid(pid, 0)

    finally:
        # Cleanup
        try:
            cgroup_path.rmdir()
            print(f"\n[demo] Cleaned up cgroup {cgroup_name}")
        except OSError as e:
            print(f"[demo] Cleanup note: {e}")


def demo_cgroups_cpu():
    """
    CONCEPT: cgroups v2 CPU Controller
    -----------------------------------
    The CPU controller limits how much CPU time a process can use.

    cpu.max format: "QUOTA PERIOD" (both in microseconds)
      - QUOTA: max microseconds of CPU time in each PERIOD
      - PERIOD: the scheduling period (typically 100000 = 100ms)

    EXAMPLES:
      "50000 100000"  → 50ms every 100ms = 50% of one CPU
      "100000 100000" → 100ms every 100ms = 100% of one CPU
      "200000 100000" → 200ms every 100ms = 2 CPUs worth
      "max 100000"    → unlimited (default)

    WHY IT MATTERS: Docker's --cpus=0.5 writes "50000 100000" to cpu.max.
    """
    print("\n" + "=" * 60)
    print("PHASE 4: cgroups v2 — CPU Limits")
    print("=" * 60)

    cgroup_root = Path("/sys/fs/cgroup")
    if not (cgroup_root / "cgroup.controllers").exists():
        print("[demo] cgroups v2 not available. Skipping.")
        return

    cgroup_name = "mini-docker-demo-cpu"
    cgroup_path = cgroup_root / cgroup_name

    try:
        # Enable cpu controller
        try:
            (cgroup_root / "cgroup.subtree_control").write_text("+cpu")
        except OSError:
            pass

        cgroup_path.mkdir(exist_ok=True)

        # Limit to 25% of one CPU
        cpu_fraction = 0.25
        period = 100_000
        quota = int(cpu_fraction * period)
        (cgroup_path / "cpu.max").write_text(f"{quota} {period}")
        print(f"[demo] Set cpu.max = {quota} {period} ({cpu_fraction*100:.0f}% of one CPU)")

        # Verify
        actual = (cgroup_path / "cpu.max").read_text().strip()
        print(f"[demo] Verified cpu.max = {actual}")

        # Fork a child that burns CPU
        pid = os.fork()
        if pid == 0:
            print(f"\n[child] PID: {os.getpid()}")
            print(f"[child] CPU limited to {cpu_fraction*100:.0f}%. Burning CPU for 2 seconds...")

            start = time.monotonic()
            count = 0
            while time.monotonic() - start < 2.0:
                count += 1
                _ = sum(range(100))  # Busy work

            elapsed = time.monotonic() - start
            print(f"[child] Completed {count} iterations in {elapsed:.2f}s")
            print("[child] ✓ CPU throttling is enforced by the kernel scheduler!")
            os._exit(0)
        else:
            (cgroup_path / "cgroup.procs").write_text(str(pid))
            print(f"[parent] Added child PID {pid} to cgroup")
            os.waitpid(pid, 0)

            # Show CPU stats
            cpu_stat = (cgroup_path / "cpu.stat").read_text().strip()
            for line in cpu_stat.split("\n")[:5]:
                print(f"[parent] cpu.stat: {line}")

    finally:
        try:
            cgroup_path.rmdir()
            print(f"\n[demo] Cleaned up cgroup {cgroup_name}")
        except OSError as e:
            print(f"[demo] Cleanup note: {e}")


# ============================================================================
# PHASE 5: Filesystem Isolation (chroot)
# ============================================================================

def demo_chroot():
    """
    CONCEPT: chroot — Change Root Directory
    ----------------------------------------
    chroot(2) changes the root directory "/" for the calling process.
    After chroot("/some/dir"), the process sees "/some/dir" as "/".
    Files outside that directory tree are inaccessible (in theory).

    COMBINED WITH:
      - Mount namespace: prevents the container from seeing host mounts
      - /proc mount: provides process information inside the container
      - /dev nodes: provides device access

    WHY IT MATTERS: Docker uses a more sophisticated version of this
    (pivot_root + unmounting the old root), but the principle is the same:
    the container sees only its own filesystem tree.

    SECURITY NOTE: chroot alone is NOT a security boundary. A root process
    can escape chroot. That's why production containers also use:
      - pivot_root (moves old root to a mountpoint that can be unmounted)
      - User namespaces (container "root" maps to unprivileged host user)
      - Seccomp (blocks syscalls that could break out)
    """
    print("\n" + "=" * 60)
    print("PHASE 5: Filesystem Isolation (chroot)")
    print("=" * 60)

    rootfs = Path("/tmp/mini-docker-rootfs")
    if not rootfs.exists() or not (rootfs / "bin").exists():
        print("[demo] Rootfs not found. Run 'sudo python3 mini_docker.py setup-rootfs' first.")
        return

    pid = os.fork()
    if pid == 0:
        # Create mount namespace first
        ret = libc.unshare(ctypes.c_int(CLONE_NEWNS))
        if ret == -1:
            print(f"[child] unshare(NEWNS) failed")
            os._exit(1)

        # Make mounts private
        libc.mount(None, b"/", None, ctypes.c_ulong(MS_REC | MS_PRIVATE), None)

        # Mount proc inside rootfs (in our private mount namespace)
        proc_dir = str(rootfs / "proc")
        libc.mount(b"proc", proc_dir.encode(), b"proc",
                   ctypes.c_ulong(MS_NOSUID | MS_NODEV | MS_NOEXEC), None)

        # chroot!
        libc.chroot(str(rootfs).encode())
        os.chdir("/")

        print("[child] ✓ chroot complete!")
        print(f"[child] Root directory contents: {os.listdir('/')}")

        # Prove we can't see host files
        host_file = "/etc/shadow"  # exists on host but not in our minimal rootfs
        if os.path.exists(host_file):
            # If shadow exists, it's from our rootfs, not the host
            print(f"[child] {host_file} exists (from container rootfs)")
        else:
            print(f"[child] {host_file} does NOT exist — host filesystem is hidden!")

        # Show /proc (only our processes if in PID namespace)
        if os.path.exists("/proc/1"):
            print(f"[child] /proc/1 exists — proc is mounted")

        os._exit(0)
    else:
        os.waitpid(pid, 0)
        print("\n[parent] ✓ Child ran in chroot — host filesystem was protected")


# ============================================================================
# Demo Runner
# ============================================================================

DEMOS = {
    "1": ("PID Namespace",           demo_pid_namespace),
    "2": ("UTS Namespace (Hostname)", demo_uts_namespace),
    "3": ("Mount Namespace",          demo_mount_namespace),
    "4a": ("cgroups: Memory Limit",   demo_cgroups_memory),
    "4b": ("cgroups: CPU Limit",      demo_cgroups_cpu),
    "5":  ("Filesystem (chroot)",     demo_chroot),
}


def main():
    if os.geteuid() != 0:
        print("ERROR: These demos require root. Run with sudo.", file=sys.stderr)
        sys.exit(1)

    if len(sys.argv) > 1:
        key = sys.argv[1]
        if key == "all":
            for k in sorted(DEMOS.keys()):
                name, func = DEMOS[k]
                func()
                print()
        elif key in DEMOS:
            _, func = DEMOS[key]
            func()
        else:
            print(f"Unknown demo: {key}")
            print(f"Available: {', '.join(sorted(DEMOS.keys()))}, all")
            sys.exit(1)
    else:
        print("Mini-Docker Phase Demos")
        print("=" * 40)
        print("\nUsage: sudo python3 examples.py <demo>")
        print("\nAvailable demos:")
        for key in sorted(DEMOS.keys()):
            name, _ = DEMOS[key]
            print(f"  {key:4s}  {name}")
        print(f"  {'all':4s}  Run all demos")
        print(f"\nExample: sudo python3 examples.py 1")


if __name__ == "__main__":
    main()
