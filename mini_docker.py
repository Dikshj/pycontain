#!/usr/bin/env python3
"""
Mini-Docker: A Minimal Container Runtime in Python
===================================================

A fully functional (educational) container runtime demonstrating:
- Linux namespaces (PID, MNT, UTS, IPC, NET)
- cgroups v2 (CPU + memory limits)
- Filesystem isolation (chroot)
- Process lifecycle management

Requirements: Python 3.11+, Linux kernel 5.8+, root privileges, cgroups v2

Usage:
    sudo python3 mini_docker.py run --mem=100m --cpu=0.5 --hostname=container /bin/bash
    sudo python3 mini_docker.py run --mem=256m --cpu=1.0 /bin/sh
    sudo python3 mini_docker.py setup-rootfs              # prepare a minimal rootfs
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import os
import signal
import socket
import struct
import subprocess
import sys
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ============================================================================
# PHASE 1: Linux Namespace Constants and Low-Level Syscall Interface
# ============================================================================
#
# Linux namespaces are the core isolation primitive. Each namespace type
# creates an independent instance of a particular kernel resource.
#
# The unshare(2) syscall dissociates the calling process from a namespace
# it currently shares with other processes. After unshare(CLONE_NEWPID),
# the NEXT child process forked will be PID 1 in a new PID namespace.
#
# Key subtlety: unshare(CLONE_NEWPID) doesn't move the CURRENT process
# into a new PID namespace — it moves future CHILDREN. That's why we
# must fork after unshare.

# Namespace flags for clone(2) / unshare(2) — from linux/sched.h
CLONE_NEWNS   = 0x00020000   # New mount namespace
CLONE_NEWUTS  = 0x04000000   # New UTS namespace (hostname)
CLONE_NEWIPC  = 0x08000000   # New IPC namespace
CLONE_NEWPID  = 0x20000000   # New PID namespace
CLONE_NEWNET  = 0x40000000   # New network namespace

# Mount flags from sys/mount.h
MS_NOSUID     = 0x00000002
MS_NODEV      = 0x00000004
MS_NOEXEC     = 0x00000008
MS_PRIVATE    = 1 << 18      # MS_PRIVATE for mount propagation
MS_REC        = 0x00004000   # Recursive
MS_BIND       = 0x00001000

# Syscall numbers for x86_64 — from asm/unistd_64.h
SYS_UNSHARE   = 272
SYS_MOUNT     = 165
SYS_UMOUNT2   = 166
SYS_PIVOT_ROOT = 155
SYS_SETHOSTNAME = 170

# Load libc for direct syscall access
_libc_name = ctypes.util.find_library("c")
if _libc_name is None:
    print("ERROR: Cannot find libc. This tool requires Linux.", file=sys.stderr)
    sys.exit(1)

libc = ctypes.CDLL(_libc_name, use_errno=True)


def _check_syscall(ret: int, name: str) -> int:
    """Check return value of a syscall. Raise OSError on failure."""
    if ret == -1:
        errno = ctypes.get_errno()
        raise OSError(errno, f"{name} failed: {os.strerror(errno)}")
    return ret


def unshare(flags: int) -> None:
    """
    unshare(2) — dissociate parts of the process execution context.

    This is the key syscall that creates new namespaces. We call it before
    fork() so the child process inherits the new namespace configuration.

    For PID namespace: only CHILDREN of the calling process will be in
    the new PID namespace. The caller itself stays in the old one.
    """
    ret = libc.unshare(ctypes.c_int(flags))
    _check_syscall(ret, "unshare")


def sethostname(name: str) -> None:
    """
    sethostname(2) — set the system hostname.

    Only works inside a UTS namespace (CLONE_NEWUTS). Without the namespace,
    this would change the hostname for the entire host system.
    """
    name_bytes = name.encode("utf-8")
    ret = libc.sethostname(name_bytes, len(name_bytes))
    _check_syscall(ret, "sethostname")


def mount(source: str, target: str, fstype: str, flags: int, data: str = "") -> None:
    """
    mount(2) — mount a filesystem.

    Inside a mount namespace, mounts are private to the container process
    and don't affect the host.
    """
    ret = libc.mount(
        source.encode() if source else None,
        target.encode(),
        fstype.encode() if fstype else None,
        ctypes.c_ulong(flags),
        data.encode() if data else None,
    )
    _check_syscall(ret, f"mount({source} -> {target})")


def umount2(target: str, flags: int = 0) -> None:
    """umount2(2) — unmount a filesystem with flags."""
    ret = libc.umount2(target.encode(), ctypes.c_int(flags))
    _check_syscall(ret, f"umount2({target})")


def chroot(path: str) -> None:
    """
    chroot(2) — change the root directory.

    After chroot, the process (and its children) see `path` as "/".
    Combined with a mount namespace, this provides filesystem isolation.

    Security note: chroot is NOT a security boundary by itself. A root
    process can escape chroot using file descriptor tricks. For production
    use, pivot_root + unmounting the old root is preferred.
    """
    ret = libc.chroot(path.encode())
    _check_syscall(ret, f"chroot({path})")


# ============================================================================
# PHASE 2: Filesystem Preparation
# ============================================================================
#
# A container needs its own root filesystem. Docker uses layered images via
# overlayfs. We use a simpler approach: a directory with a minimal Linux
# userspace created via debootstrap (Debian/Ubuntu) or we can create a
# bare-bones rootfs using busybox.
#
# The key steps for filesystem isolation:
#   1. Create/verify a rootfs directory
#   2. Enter a mount namespace (so our mounts are private)
#   3. chroot into the rootfs
#   4. Mount /proc (needed for ps, top, etc.)
#   5. Mount /sys (needed for many tools)
#   6. Mount /dev/pts (needed for terminal)

ROOTFS_DIR = Path("/tmp/mini-docker-rootfs")
CGROUP_ROOT = Path("/sys/fs/cgroup")


def setup_rootfs_busybox() -> Path:
    """
    Create a minimal rootfs using busybox-static.

    BusyBox provides a single binary that implements ~300 common Unix
    utilities (ls, cat, sh, ps, mount, etc.). With busybox-static, we
    get a statically linked binary that needs no shared libraries — perfect
    for a minimal container filesystem.
    """
    rootfs = ROOTFS_DIR
    if rootfs.exists() and (rootfs / "bin" / "busybox").exists():
        print(f"[setup] Rootfs already exists at {rootfs}")
        return rootfs

    print(f"[setup] Creating minimal rootfs at {rootfs}")
    rootfs.mkdir(parents=True, exist_ok=True)

    # Create standard FHS directories
    for d in [
        "bin", "sbin", "usr/bin", "usr/sbin",
        "etc", "home", "root", "tmp",
        "proc", "sys", "dev", "dev/pts", "dev/shm",
        "var/log", "var/run", "var/tmp",
        "lib", "lib64",
    ]:
        (rootfs / d).mkdir(parents=True, exist_ok=True)

    # Find or install busybox
    busybox_src = None
    for candidate in ["/usr/bin/busybox", "/bin/busybox"]:
        if os.path.isfile(candidate):
            busybox_src = candidate
            break

    if busybox_src is None:
        print("[setup] busybox not found. Installing busybox-static...")
        subprocess.run(
            ["apt-get", "install", "-y", "busybox-static"],
            check=True, capture_output=True,
        )
        busybox_src = "/usr/bin/busybox" if os.path.isfile("/usr/bin/busybox") else "/bin/busybox"

    # Copy busybox into the rootfs
    import shutil
    dest = rootfs / "bin" / "busybox"
    shutil.copy2(busybox_src, dest)
    os.chmod(dest, 0o755)

    # Create symlinks for all busybox applets
    result = subprocess.run(
        [str(dest), "--list"], capture_output=True, text=True
    )
    if result.returncode == 0:
        for applet in result.stdout.strip().split("\n"):
            applet = applet.strip()
            if not applet:
                continue
            link_path = rootfs / "bin" / applet
            if not link_path.exists():
                try:
                    os.symlink("busybox", link_path)
                except OSError:
                    pass

    # Ensure /bin/sh exists
    sh_link = rootfs / "bin" / "sh"
    if not sh_link.exists():
        os.symlink("busybox", sh_link)

    # Create minimal /etc files
    (rootfs / "etc" / "hostname").write_text("mini-docker\n")
    (rootfs / "etc" / "hosts").write_text("127.0.0.1 localhost\n")
    (rootfs / "etc" / "resolv.conf").write_text("nameserver 8.8.8.8\n")
    (rootfs / "etc" / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
    (rootfs / "etc" / "group").write_text("root:x:0:\n")

    # Copy essential shared libraries if busybox is dynamically linked
    # (busybox-static won't need this, but just in case)
    try:
        ldd_out = subprocess.run(
            ["ldd", str(dest)], capture_output=True, text=True
        )
        if "not a dynamic executable" not in ldd_out.stdout:
            for line in ldd_out.stdout.strip().split("\n"):
                parts = line.strip().split()
                for part in parts:
                    if part.startswith("/") and os.path.isfile(part):
                        lib_dest = rootfs / part.lstrip("/")
                        lib_dest.parent.mkdir(parents=True, exist_ok=True)
                        if not lib_dest.exists():
                            shutil.copy2(part, lib_dest)
    except Exception:
        pass  # Static binary, no libraries needed

    print(f"[setup] Rootfs ready at {rootfs}")
    print(f"[setup] Contents: {list((rootfs / 'bin').iterdir())[:10]}...")
    return rootfs


def prepare_container_mounts(rootfs: Path) -> None:
    """
    Set up the mount namespace for the container.

    This must be called AFTER unshare(CLONE_NEWNS) so that all mounts
    are private to this process and its children.

    Mount propagation: We first make all mounts private (MS_REC|MS_PRIVATE)
    so that nothing leaks back to the host. Then we mount the virtual
    filesystems the container needs.

    /proc is critical: without it, tools like `ps`, `top`, and `kill`
    won't work. The PID namespace makes /proc show only the container's
    processes.
    """
    # Make all existing mounts private to prevent propagation to host
    mount("none", "/", "", MS_REC | MS_PRIVATE)

    # Mount /proc inside the rootfs (will show only container PIDs
    # because we're in a new PID namespace)
    proc_path = str(rootfs / "proc")
    mount("proc", proc_path, "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC)

    # Mount /sys (read-only view of kernel parameters)
    sys_path = str(rootfs / "sys")
    mount("sysfs", sys_path, "sysfs", MS_NOSUID | MS_NODEV | MS_NOEXEC)

    # Mount a tmpfs on /dev for device nodes
    dev_path = str(rootfs / "dev")
    mount("tmpfs", dev_path, "tmpfs", MS_NOSUID, "mode=755")

    # Create essential device nodes in /dev
    dev = rootfs / "dev"
    for name, mode, major, minor in [
        ("null",    0o666, 1, 3),
        ("zero",    0o666, 1, 5),
        ("full",    0o666, 1, 7),
        ("random",  0o666, 1, 8),
        ("urandom", 0o666, 1, 9),
        ("tty",     0o666, 5, 0),
    ]:
        node_path = dev / name
        if not node_path.exists():
            try:
                os.mknod(str(node_path), 0o20000 | mode, os.makedev(major, minor))
            except PermissionError:
                pass  # May fail in some environments

    # Mount devpts for PTY support (needed for interactive shells)
    pts_path = str(rootfs / "dev" / "pts")
    try:
        mount("devpts", pts_path, "devpts", MS_NOSUID | MS_NOEXEC, "newinstance,ptmxmode=0666")
    except OSError:
        pass  # Non-critical, shell still works without it

    # Symlinks in /dev
    for src, dst in [("pts/ptmx", "dev/ptmx"), ("/proc/self/fd", "dev/fd"),
                     ("/proc/self/fd/0", "dev/stdin"), ("/proc/self/fd/1", "dev/stdout"),
                     ("/proc/self/fd/2", "dev/stderr")]:
        link = rootfs / dst
        if not link.exists():
            try:
                os.symlink(src, str(link))
            except OSError:
                pass


# ============================================================================
# PHASE 3: Cgroups v2 — Resource Limiting
# ============================================================================
#
# Control Groups (cgroups) limit the RESOURCES a process can consume.
# Namespaces control VISIBILITY; cgroups control USAGE.
#
# cgroups v2 (unified hierarchy):
#   - Single mount at /sys/fs/cgroup
#   - Each cgroup is a directory
#   - Controllers are enabled via cgroup.subtree_control
#   - Limits are set by writing to controller-specific files
#
# Memory controller:
#   memory.max = hard limit in bytes. If exceeded, OOM killer triggers.
#   memory.current = actual current usage
#
# CPU controller:
#   cpu.max = "quota period" (microseconds)
#   Example: "50000 100000" = 50ms out of every 100ms = 50% of one CPU
#   "max 100000" = unlimited (the default)

CGROUP_NAME_PREFIX = "mini-docker-"


@dataclass
class CgroupConfig:
    """Configuration for cgroup resource limits."""
    memory_bytes: Optional[int] = None   # memory.max in bytes
    cpu_fraction: Optional[float] = None  # 0.0 to N (where N = number of CPUs)


@dataclass
class CgroupManager:
    """
    Manages a cgroup v2 group for a container.

    Lifecycle:
        1. create()  — make the cgroup directory, enable controllers
        2. apply()   — write resource limits
        3. add_pid() — move the container process into the cgroup
        4. cleanup() — remove the cgroup directory
    """
    name: str
    config: CgroupConfig
    _path: Optional[Path] = field(default=None, init=False)
    _created: bool = field(default=False, init=False)

    @property
    def path(self) -> Path:
        if self._path is None:
            self._path = CGROUP_ROOT / self.name
        return self._path

    def create(self) -> None:
        """Create the cgroup directory and enable controllers."""
        if not CGROUP_ROOT.exists():
            raise RuntimeError(
                "cgroups v2 not mounted at /sys/fs/cgroup. "
                "Ensure your kernel supports cgroups v2 and it's mounted."
            )

        # Check which controllers are available
        available = (CGROUP_ROOT / "cgroup.controllers").read_text().strip()
        print(f"[cgroup] Available controllers: {available}")

        # Enable cpu and memory controllers in the root cgroup
        # This is needed so child cgroups can use these controllers
        subtree_control = CGROUP_ROOT / "cgroup.subtree_control"
        for controller in ["memory", "cpu"]:
            if controller in available:
                try:
                    subtree_control.write_text(f"+{controller}")
                except PermissionError:
                    print(f"[cgroup] Warning: Cannot enable {controller} controller "
                          f"(may already be enabled or delegated)")
                except OSError as e:
                    print(f"[cgroup] Warning: Cannot enable {controller}: {e}")

        # Create our cgroup directory
        self.path.mkdir(parents=True, exist_ok=True)
        self._created = True
        print(f"[cgroup] Created cgroup at {self.path}")

    def apply(self) -> None:
        """Write resource limits to the cgroup control files."""
        if not self._created:
            raise RuntimeError("Must call create() before apply()")

        # === Memory Limit ===
        # memory.max accepts bytes. "max" means unlimited.
        if self.config.memory_bytes is not None:
            mem_max = self.path / "memory.max"
            try:
                mem_max.write_text(str(self.config.memory_bytes))
                print(f"[cgroup] Set memory.max = {self.config.memory_bytes} bytes "
                      f"({self.config.memory_bytes / 1024 / 1024:.1f} MB)")
            except OSError as e:
                print(f"[cgroup] Warning: Cannot set memory limit: {e}")

        # === CPU Limit ===
        # cpu.max takes "QUOTA PERIOD" in microseconds.
        # QUOTA=50000 PERIOD=100000 means the process can use 50% of one CPU.
        # QUOTA=max means no limit.
        if self.config.cpu_fraction is not None:
            cpu_max = self.path / "cpu.max"
            period = 100_000  # 100ms period (standard)
            quota = int(self.config.cpu_fraction * period)
            quota = max(1000, quota)  # Minimum 1ms quota
            try:
                cpu_max.write_text(f"{quota} {period}")
                print(f"[cgroup] Set cpu.max = {quota} {period} "
                      f"({self.config.cpu_fraction * 100:.0f}% of one CPU)")
            except OSError as e:
                print(f"[cgroup] Warning: Cannot set CPU limit: {e}")

    def add_pid(self, pid: int) -> None:
        """
        Move a process into this cgroup by writing its PID to cgroup.procs.

        Once a PID is in cgroup.procs, all resource limits immediately apply
        to that process and its future children.
        """
        procs_file = self.path / "cgroup.procs"
        try:
            procs_file.write_text(str(pid))
            print(f"[cgroup] Added PID {pid} to cgroup {self.name}")
        except OSError as e:
            print(f"[cgroup] Warning: Cannot add PID {pid}: {e}")

    def show_usage(self) -> None:
        """Display current resource usage for debugging."""
        try:
            mem_current = (self.path / "memory.current").read_text().strip()
            print(f"[cgroup] Memory usage: {int(mem_current) / 1024 / 1024:.2f} MB")
        except (OSError, ValueError):
            pass
        try:
            cpu_stat = (self.path / "cpu.stat").read_text().strip()
            for line in cpu_stat.split("\n")[:3]:
                print(f"[cgroup] CPU stat: {line}")
        except OSError:
            pass

    def cleanup(self) -> None:
        """
        Remove the cgroup. The directory can only be removed when it has
        no processes in it. We kill any remaining processes first.
        """
        if not self._created or not self.path.exists():
            return

        # Kill any remaining processes in the cgroup
        try:
            procs = (self.path / "cgroup.procs").read_text().strip()
            for pid_str in procs.split("\n"):
                pid_str = pid_str.strip()
                if pid_str:
                    try:
                        os.kill(int(pid_str), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        except OSError:
            pass

        # Wait a moment for processes to die
        time.sleep(0.1)

        # Remove the cgroup directory (must be empty of processes)
        try:
            self.path.rmdir()
            print(f"[cgroup] Cleaned up cgroup {self.name}")
        except OSError as e:
            print(f"[cgroup] Warning: Could not remove cgroup: {e}")


# ============================================================================
# PHASE 4: Container Lifecycle Management
# ============================================================================
#
# The container lifecycle:
#
#   Parent Process (host PID namespace):
#     1. Parse CLI arguments
#     2. Verify privileges (must be root)
#     3. Prepare rootfs (setup_rootfs_busybox)
#     4. Create cgroup and set limits
#     5. Call unshare() for MNT, UTS, IPC, PID, NET namespaces
#     6. Fork a child process
#     7. Add child PID to cgroup
#     8. Wait for child to exit
#     9. Clean up cgroup
#
#   Child Process (container PID namespace):
#     1. (Automatically PID 1 in new PID namespace)
#     2. Set hostname (UTS namespace)
#     3. Prepare mounts (mount namespace)
#     4. chroot into rootfs
#     5. chdir to /
#     6. exec the requested command
#
# Why fork after unshare?
#   unshare(CLONE_NEWPID) only affects CHILDREN of the calling process.
#   The calling process itself remains in the old PID namespace. So we
#   must fork — the child will be PID 1 in the new namespace.

@dataclass
class ContainerConfig:
    """Full container configuration."""
    command: list[str]
    rootfs: Path
    hostname: str = "mini-docker"
    memory: Optional[str] = None      # e.g., "100m", "1g"
    cpu: Optional[float] = None       # e.g., 0.5 = 50% of one core
    container_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


def parse_memory(mem_str: str) -> int:
    """
    Parse a human-friendly memory string to bytes.

    Examples:
        "100m"  -> 104857600 (100 * 1024 * 1024)
        "1g"    -> 1073741824
        "512k"  -> 524288
        "1048576" -> 1048576 (raw bytes)
    """
    mem_str = mem_str.strip().lower()
    multipliers = {
        "k": 1024,
        "m": 1024 ** 2,
        "g": 1024 ** 3,
    }
    if mem_str[-1] in multipliers:
        return int(float(mem_str[:-1]) * multipliers[mem_str[-1]])
    return int(mem_str)


def child_process(config: ContainerConfig, rootfs: Path) -> int:
    """
    The containerized child process.

    This function runs inside the new namespaces. It is PID 1 in the
    new PID namespace. It:
      1. Sets the hostname (UTS namespace)
      2. Prepares mounts (mount namespace)
      3. chroots into the rootfs
      4. Execs the requested command

    Returns exit code (only if exec fails).
    """
    try:
        # --- UTS Namespace: Set hostname ---
        # This only affects our UTS namespace, not the host
        sethostname(config.hostname)
        print(f"[container] Hostname set to '{config.hostname}'")

        # --- Mount Namespace: Prepare filesystem ---
        prepare_container_mounts(rootfs)
        print("[container] Mounts prepared")

        # --- Filesystem Isolation: chroot ---
        chroot(str(rootfs))
        os.chdir("/")
        print("[container] chroot complete, now inside container filesystem")

        # Set basic environment variables
        os.environ.clear()
        os.environ.update({
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": "/root",
            "TERM": os.environ.get("TERM", "xterm"),
            "PS1": f"[{config.hostname}] \\w # ",
            "container": "mini-docker",
        })

        # --- Execute the command ---
        # os.execvp replaces this process with the command.
        # This is how PID 1 in the container becomes the user's process.
        cmd = config.command
        print(f"[container] Executing: {' '.join(cmd)}")
        print("=" * 60)

        os.execvp(cmd[0], cmd)

    except Exception as e:
        print(f"[container] ERROR: {e}", file=sys.stderr)
        traceback.print_exc()
        return 1

    # execvp should never return; if it does, it's an error
    return 1


def run_container(config: ContainerConfig) -> int:
    """
    Main container orchestration — runs on the HOST side.

    This implements the full container startup sequence:
      1. Prepare the rootfs
      2. Create and configure cgroups
      3. Unshare namespaces
      4. Fork the container process
      5. Wait for it to finish
      6. Clean up
    """
    print(f"[host] Starting container {config.container_id}")
    print(f"[host] Command: {' '.join(config.command)}")
    print(f"[host] Hostname: {config.hostname}")

    rootfs = config.rootfs

    # Verify rootfs
    if not rootfs.exists() or not (rootfs / "bin").exists():
        print(f"[host] Rootfs not found at {rootfs}. Run 'setup-rootfs' first.")
        return 1

    # --- Create cgroup ---
    cgroup_name = f"{CGROUP_NAME_PREFIX}{config.container_id}"
    cgroup_config = CgroupConfig(
        memory_bytes=parse_memory(config.memory) if config.memory else None,
        cpu_fraction=config.cpu,
    )
    cgroup = CgroupManager(name=cgroup_name, config=cgroup_config)

    try:
        cgroup.create()
        cgroup.apply()
    except Exception as e:
        print(f"[host] Warning: cgroup setup failed: {e}")
        print("[host] Continuing without resource limits...")
        cgroup = None

    # --- Unshare namespaces ---
    # We do this BEFORE fork so the child inherits the new namespaces.
    # CLONE_NEWPID: child will be PID 1 in new PID namespace
    # CLONE_NEWNS:  child gets private mount table
    # CLONE_NEWUTS: child gets private hostname
    # CLONE_NEWIPC: child gets private IPC
    # CLONE_NEWNET: child gets private network stack (empty)
    ns_flags = CLONE_NEWPID | CLONE_NEWNS | CLONE_NEWUTS | CLONE_NEWIPC | CLONE_NEWNET

    print("[host] Creating namespaces: PID, MNT, UTS, IPC, NET")
    try:
        unshare(ns_flags)
    except OSError as e:
        print(f"[host] ERROR: Failed to create namespaces: {e}")
        print("[host] Are you running as root? (sudo)")
        if cgroup:
            cgroup.cleanup()
        return 1

    # --- Fork the container process ---
    # After unshare(CLONE_NEWPID), this child will be PID 1 in the
    # new PID namespace but will have a normal PID in the host namespace.
    pid = os.fork()

    if pid == 0:
        # === CHILD PROCESS (inside container) ===
        exit_code = child_process(config, rootfs)
        os._exit(exit_code)  # Use _exit to avoid Python cleanup in forked child

    else:
        # === PARENT PROCESS (host side) ===
        print(f"[host] Container process forked: host PID={pid}")

        # Add child to cgroup (must use host-namespace PID)
        if cgroup:
            cgroup.add_pid(pid)

        # Wait for container to exit
        try:
            _, status = os.waitpid(pid, 0)
            exit_code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1
        except ChildProcessError:
            exit_code = 0

        print("=" * 60)
        print(f"[host] Container {config.container_id} exited with code {exit_code}")

        # Show final resource usage
        if cgroup:
            cgroup.show_usage()
            cgroup.cleanup()

        return exit_code


# ============================================================================
# PHASE 5: CLI Interface
# ============================================================================

def check_privileges() -> bool:
    """Verify we have root privileges (required for namespaces and cgroups)."""
    if os.geteuid() != 0:
        print("ERROR: Mini-Docker requires root privileges.", file=sys.stderr)
        print("       Run with: sudo python3 mini_docker.py ...", file=sys.stderr)
        return False
    return True


def check_cgroups_v2() -> bool:
    """Verify cgroups v2 is available."""
    if not CGROUP_ROOT.exists():
        print("WARNING: /sys/fs/cgroup not found", file=sys.stderr)
        return False

    # Check if it's cgroups v2 (unified hierarchy)
    controllers_file = CGROUP_ROOT / "cgroup.controllers"
    if not controllers_file.exists():
        print("WARNING: cgroups v2 not detected (no cgroup.controllers)", file=sys.stderr)
        print("         Your system may be using cgroups v1 or hybrid mode.", file=sys.stderr)
        return False

    return True


def cmd_run(args: argparse.Namespace) -> int:
    """Handle the 'run' subcommand."""
    if not check_privileges():
        return 1

    if not check_cgroups_v2():
        print("WARNING: Proceeding without cgroups support", file=sys.stderr)

    rootfs = Path(args.rootfs) if args.rootfs else ROOTFS_DIR

    config = ContainerConfig(
        command=args.command,
        rootfs=rootfs,
        hostname=args.hostname,
        memory=args.mem,
        cpu=args.cpu,
    )

    return run_container(config)


def cmd_setup_rootfs(args: argparse.Namespace) -> int:
    """Handle the 'setup-rootfs' subcommand."""
    if not check_privileges():
        return 1

    try:
        path = setup_rootfs_busybox()
        print(f"\nRootfs created at: {path}")
        print(f"Test with: sudo python3 {sys.argv[0]} run /bin/sh")
        return 0
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        traceback.print_exc()
        return 1


def cmd_info(args: argparse.Namespace) -> int:
    """Show system information relevant to container support."""
    print("=== Mini-Docker System Info ===\n")

    # Kernel version
    uname = os.uname()
    print(f"Kernel:    {uname.sysname} {uname.release}")
    print(f"Machine:   {uname.machine}")

    # Namespace support
    print(f"\nNamespace support:")
    ns_dir = Path("/proc/self/ns")
    if ns_dir.exists():
        for ns in sorted(ns_dir.iterdir()):
            target = os.readlink(str(ns))
            print(f"  {ns.name:12s} -> {target}")
    else:
        print("  Cannot read /proc/self/ns")

    # Cgroups
    print(f"\nCgroups v2:")
    print(f"  Mount point: {CGROUP_ROOT}")
    print(f"  Exists:      {CGROUP_ROOT.exists()}")
    controllers_file = CGROUP_ROOT / "cgroup.controllers"
    if controllers_file.exists():
        controllers = controllers_file.read_text().strip()
        print(f"  Controllers: {controllers}")
    else:
        print("  Controllers: NOT AVAILABLE (cgroups v1?)")

    # Rootfs
    print(f"\nRootfs:")
    print(f"  Path:   {ROOTFS_DIR}")
    print(f"  Exists: {ROOTFS_DIR.exists()}")
    if ROOTFS_DIR.exists():
        bins = list((ROOTFS_DIR / "bin").iterdir()) if (ROOTFS_DIR / "bin").exists() else []
        print(f"  Binaries: {len(bins)}")

    # Privileges
    print(f"\nPrivileges:")
    print(f"  UID:  {os.getuid()}")
    print(f"  EUID: {os.geteuid()}")
    print(f"  Root: {'Yes' if os.geteuid() == 0 else 'No'}")

    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="mini_docker",
        description="Mini-Docker: A minimal container runtime for education",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Set up the container rootfs (first time only)
  sudo python3 mini_docker.py setup-rootfs

  # Run a shell in a container
  sudo python3 mini_docker.py run /bin/sh

  # Run with resource limits
  sudo python3 mini_docker.py run --mem=100m --cpu=0.5 /bin/sh

  # Run with custom hostname
  sudo python3 mini_docker.py run --hostname=mycontainer /bin/sh

  # Run a specific command
  sudo python3 mini_docker.py run --mem=50m /bin/echo "Hello from container"

  # Check system compatibility
  sudo python3 mini_docker.py info
        """,
    )

    subparsers = parser.add_subparsers(dest="subcommand", help="Available commands")

    # --- run ---
    run_parser = subparsers.add_parser(
        "run", help="Run a command in a new container"
    )
    run_parser.add_argument(
        "--mem", type=str, default=None,
        help="Memory limit (e.g., 100m, 1g, 524288)"
    )
    run_parser.add_argument(
        "--cpu", type=float, default=None,
        help="CPU limit as fraction of one core (e.g., 0.5 = 50%%)"
    )
    run_parser.add_argument(
        "--hostname", type=str, default="mini-docker",
        help="Container hostname (default: mini-docker)"
    )
    run_parser.add_argument(
        "--rootfs", type=str, default=None,
        help=f"Path to rootfs directory (default: {ROOTFS_DIR})"
    )
    run_parser.add_argument(
        "command", nargs="+",
        help="Command to run inside the container"
    )

    # --- setup-rootfs ---
    subparsers.add_parser(
        "setup-rootfs", help="Create a minimal rootfs using busybox"
    )

    # --- info ---
    subparsers.add_parser(
        "info", help="Show system information and compatibility"
    )

    return parser


def main() -> int:
    """Entry point."""
    parser = build_parser()
    args = parser.parse_args()

    if args.subcommand is None:
        parser.print_help()
        return 0

    handlers = {
        "run": cmd_run,
        "setup-rootfs": cmd_setup_rootfs,
        "info": cmd_info,
    }

    handler = handlers.get(args.subcommand)
    if handler is None:
        parser.print_help()
        return 1

    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
