"""System-wide CPU, memory and disk sampling from /proc (Linux only).

SystemSampler reads the kernel's counters once per interval on a background thread, and turns
the difference between two readings into one sample: shares of the CPU time, the memory in use,
and the throughput, operations and latency of the disk that holds the run. It starts no process
and touches nothing the benchmark uses; its cost is a few small file reads per second.

The numbers cover the whole machine, not only the benchmark's container. On a fresh EC2 instance
the two are nearly the same; on a laptop the difference is what else was running, which
measure_baseline() records before the benchmark starts.
"""

import os
import subprocess
import threading
import time

# What a /proc read can raise while the files change under it; a sample is skipped then
READ_ERRORS = (OSError, ValueError, KeyError, IndexError)
SECTOR_BYTES = 512  # /proc/diskstats counts 512-byte sectors whatever the device's block size
CLOCK_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def available():
    """Whether this machine has the /proc files the sampler needs."""
    return all(os.path.exists(p) for p in ("/proc/stat", "/proc/meminfo", "/proc/diskstats"))


def _round(value, digits=2):
    return None if value is None else round(value, digits)


# ---------------------------------------------------------------- readings


def _read_cpu():
    """The machine's CPU counters, and each core's, in clock ticks:
    [user, nice, system, idle, iowait, irq, softirq, steal, guest, guest_nice]."""
    total, cores = None, []
    with open("/proc/stat") as f:
        for line in f:
            if not line.startswith("cpu"):
                break  # the cpu lines come first
            name, *fields = line.split()
            values = [int(v) for v in fields] + [0] * (10 - len(fields))  # older kernels have fewer
            if name == "cpu":
                total = values
            else:
                cores.append(values)
    return total, cores


def _cpu_shares(before, after):
    """Percent of the CPU time between two readings. Guest time is already part of user time."""
    d = [b - a for a, b in zip(before, after)]
    whole = sum(d[:8]) or 1
    return {
        "user": 100 * (d[0] + d[1]) / whole,
        "system": 100 * (d[2] + d[5] + d[6]) / whole,
        "iowait": 100 * d[4] / whole,
        "steal": 100 * d[7] / whole,
        "busy": 100 * (d[0] + d[1] + d[2] + d[5] + d[6]) / whole,  # not idle, not waiting, not stolen
    }


def _read_meminfo():
    """/proc/meminfo in MiB (the file is in kB)."""
    values = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, rest = line.split(":", 1)
            values[key] = int(rest.split()[0]) / 1024
    return values


def _read_diskstats():
    """{device name: (major, minor, [11 counters])}, see Documentation/admin-guide/iostats.rst."""
    out = {}
    with open("/proc/diskstats") as f:
        for line in f:
            parts = line.split()
            counters = [int(x) for x in parts[3:14]]
            out[parts[2]] = (int(parts[0]), int(parts[1]), counters + [0] * (11 - len(counters)))
    return out


def _read_psi(kind):
    """Microseconds that some task has stalled on cpu, io or memory so far, or None."""
    try:
        with open(f"/proc/pressure/{kind}") as f:
            for line in f:
                if line.startswith("some"):
                    return int(dict(p.split("=") for p in line.split()[1:])["total"])
    except (OSError, KeyError, ValueError):
        pass
    return None


def find_device(path):
    """The /proc/diskstats name of the block device that holds path, or None."""
    try:
        stats = _read_diskstats()
        dev = os.stat(path).st_dev
    except OSError:
        return None
    for name, (major, minor, _) in stats.items():
        if (major, minor) == (os.major(dev), os.minor(dev)):
            return name
    # btrfs, overlayfs and similar report a made-up device number; ask findmnt for the source
    try:
        out = subprocess.run(
            ["findmnt", "-no", "SOURCE", "-T", str(path)], capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    source = out.split("[")[0]  # btrfs: /dev/nvme0n1p2[/@subvolume]
    if not source.startswith("/dev/"):
        return None
    name = os.path.basename(os.path.realpath(source))  # /dev/mapper/x -> dm-N
    return name if name in stats else None


# ---------------------------------------------------------------- sampler


class SystemSampler:
    """Samples the machine every `interval` seconds between start() and stop()."""

    def __init__(self, device=None, interval=1.0):
        self.device = device
        self.interval = interval
        self.samples = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        # Set before the thread starts, so stop() has it even if the thread never ran
        self._last = self._snapshot()
        self._thread.start()
        return self

    def stop(self):
        """Stop sampling and return the samples; the time since the last tick is a short last one."""
        self._stop.set()
        self._thread.join()
        try:
            final = self._snapshot()
            if final["mono"] - self._last["mono"] > 0.2:
                self.samples.append(self._sample(self._last, final))
        except READ_ERRORS:
            pass
        return self.samples

    def _snapshot(self):
        cpu, cores = _read_cpu()
        disk = None
        if self.device:
            entry = _read_diskstats().get(self.device)
            disk = entry[2] if entry else None
        return {
            "mono": time.monotonic(),
            "wall": time.time(),
            "cpu": cpu,
            "cores": cores,
            "mem": _read_meminfo(),
            "disk": disk,
            "psi": {kind: _read_psi(kind) for kind in ("cpu", "io", "memory")},
        }

    def _run(self):
        next_tick = self._last["mono"] + self.interval
        while not self._stop.wait(max(0.0, next_tick - time.monotonic())):
            try:
                current = self._snapshot()
                self.samples.append(self._sample(self._last, current))
                self._last = current
            except READ_ERRORS:
                pass  # a file vanished or read short for a moment; the next tick tries again
            next_tick = max(next_tick + self.interval, time.monotonic())

    @staticmethod
    def _sample(prev, cur):
        dt = cur["mono"] - prev["mono"]
        shares = _cpu_shares(prev["cpu"], cur["cpu"])
        busiest = max((_cpu_shares(a, b)["busy"] for a, b in zip(prev["cores"], cur["cores"])), default=0.0)
        mem = cur["mem"]
        sample = {
            "t": round(cur["wall"], 3),  # wall clock at the end of the interval
            "dt": round(dt, 3),
            "cpu_busy_pct": _round(shares["busy"]),
            "cpu_user_pct": _round(shares["user"]),
            "cpu_system_pct": _round(shares["system"]),
            "cpu_iowait_pct": _round(shares["iowait"]),
            "cpu_steal_pct": _round(shares["steal"]),
            "cores_busy": _round(shares["busy"] / 100 * len(cur["cores"])),
            "busiest_core_pct": _round(busiest),
            "mem_used_mib": _round(mem["MemTotal"] - mem["MemAvailable"], 1),
            "mem_available_mib": _round(mem["MemAvailable"], 1),
            "page_cache_mib": _round(mem["Cached"] + mem.get("Buffers", 0), 1),
        }
        # Disk: sectors read/written, reads and writes completed, ms spent reading, ms the disk was
        # busy, and the ms-weighted queue length
        a, b = prev["disk"], cur["disk"]
        if a and b:
            reads, read_ms = b[0] - a[0], b[3] - a[3]
            sample.update(
                disk_read_mb_s=_round((b[2] - a[2]) * SECTOR_BYTES / 1e6 / dt),
                disk_read_iops=_round(reads / dt, 1),
                disk_read_latency_ms=_round(read_ms / reads) if reads > 0 else None,
                disk_write_mb_s=_round((b[6] - a[6]) * SECTOR_BYTES / 1e6 / dt),
                disk_busy_pct=_round(min(100.0, (b[9] - a[9]) / (dt * 10))),
                disk_queue_depth=_round((b[10] - a[10]) / (dt * 1000)),
            )
        # Pressure: the share of the interval in which some task was waiting for the resource
        for kind, key in (("cpu", "cpu_stall_pct"), ("io", "io_stall_pct"), ("memory", "mem_stall_pct")):
            x, y = prev["psi"][kind], cur["psi"][kind]
            sample[key] = _round(min(100.0, (y - x) / (dt * 1e4))) if x is not None and y is not None else None
        return sample


# ---------------------------------------------------------------- baseline


def _process_ticks():
    """{pid: (command name, CPU ticks used so far)} for every process."""
    out = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as f:
                text = f.read()
        except OSError:
            continue  # the process ended
        head, _, rest = text.rpartition(")")  # the name is in parentheses and can contain spaces
        fields = rest.split()
        out[int(entry)] = (head.partition("(")[2], int(fields[11]) + int(fields[12]))  # utime + stime
    return out


def measure_baseline(seconds):
    """What the machine is doing before the benchmark starts: load, CPU, memory, and the busiest
    processes (summed by name) over a window of the given length."""
    cpu_before, cores = _read_cpu()
    procs_before, start = _process_ticks(), time.monotonic()
    time.sleep(seconds)
    cpu_after, _ = _read_cpu()
    procs_after, dt = _process_ticks(), time.monotonic() - start
    by_name = {}
    for pid, (name, ticks) in procs_after.items():
        used = ticks - procs_before.get(pid, (name, 0))[1]
        by_name[name] = by_name.get(name, 0) + used
    busiest = sorted(
        ({"name": n, "cpu_pct": 100 * t / CLOCK_TICKS / dt} for n, t in by_name.items()),
        key=lambda p: -p["cpu_pct"],
    )
    shares = _cpu_shares(cpu_before, cpu_after)
    mem = _read_meminfo()
    with open("/proc/loadavg") as f:
        load = [float(x) for x in f.read().split()[:3]]
    return {
        "seconds": _round(dt, 1),
        "cpus": len(cores),
        "loadavg": load,
        "cpu_busy_pct": _round(shares["busy"]),
        "cpu_iowait_pct": _round(shares["iowait"]),
        "cpu_steal_pct": _round(shares["steal"]),
        "mem_used_mib": _round(mem["MemTotal"] - mem["MemAvailable"], 1),
        "mem_available_mib": _round(mem["MemAvailable"], 1),
        "busiest_processes": [
            {"name": p["name"], "cpu_pct": _round(p["cpu_pct"], 1)} for p in busiest[:5] if p["cpu_pct"] >= 1
        ],
    }
