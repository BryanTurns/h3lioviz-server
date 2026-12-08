#!/usr/bin/env python3
"""Benchmark the h3lioviz-server ParaView pipeline, cold and warm.

Runs server_pipeline.py under pvpython inside the server's Docker image, once
per process, and writes every raw sample plus summary statistics to one JSON
file. Needs Python 3.8+ and Docker on the host; nothing else.

Each cold repetition evicts the run's files from the page cache and starts a
new ParaView process, then times startup, the first frame and a full playback
pass (every file read from disk), followed by warm passes in the same process.
One more process then runs every setup warm. See README.md beside this file.
"""

import argparse
import ctypes
import datetime
import json
import mmap
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path

import sysmon  # beside this file

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
# 2: frame paths, passes, system resources and the baseline
SCHEMA_VERSION = 2
SETUPS = [
    "floor",
    "frontend-default",
    "+radial",
    "+streamlines",
    "+fieldlines",
    "+contour",
    "everything",
]
STAGES = ["read", "filters", "set_time", "render", "wait", "encode", "total", "total_with_encode"]
# The machine counts as busy before the start above this share of its CPU time [%]
BASELINE_BUSY_WARN_PCT = 10
RESOURCE_METRICS = [
    "cpu_busy_pct", "cpu_user_pct", "cpu_system_pct", "cpu_iowait_pct", "cpu_steal_pct",
    "cores_busy", "busiest_core_pct", "mem_used_mib", "page_cache_mib",
    "disk_read_mb_s", "disk_read_iops", "disk_read_latency_ms", "disk_write_mb_s",
    "disk_busy_pct", "disk_queue_depth", "cpu_stall_pct", "io_stall_pct", "mem_stall_pct",
]
STARTUP_STAGES = [
    "interpreter",
    "import_paraview",
    "import_app",
    "app_init",
    "load_model",
    "frontend_state",
    "first_frame",
]


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--run",
        type=Path,
        default=REPO_ROOT / "data" / "pv-ready-data-58463",
        help="processed run directory (pv-ready-data-*); default: %(default)s",
    )
    parser.add_argument(
        "--image", default="h3lioviz-server:local", help="server Docker image; default: %(default)s"
    )
    parser.add_argument(
        "--server-code",
        type=Path,
        help="mount this pvw/server directory over the image's copy, to test "
        "uncommitted code without rebuilding (e.g. ./pvw/server)",
    )
    parser.add_argument("--label", default="run", help="name for this result; default: %(default)s")
    parser.add_argument("--out", type=Path, help="results file; default: bench/results/<label>-<time>.json")
    parser.add_argument(
        "--cold-reps", type=int, default=3, help="new processes per cold setup; default: %(default)s"
    )
    parser.add_argument(
        "--warm-passes",
        type=int,
        default=1,
        help="warm playback passes after each cold pass, and per setup in the warm process; "
        "default: %(default)s",
    )
    parser.add_argument(
        "--setups",
        default=",".join(SETUPS),
        help="setups for the warm process, comma separated, or 'none'; default: all "
        f"({', '.join(SETUPS)})",
    )
    parser.add_argument(
        "--cold-setups",
        default="frontend-default",
        help="setups that get cold repetitions, comma separated, or 'none'; default: %(default)s",
    )
    parser.add_argument(
        "--timesteps",
        default="all",
        help="'all', a count N (spread evenly), or start:stop:step; default: %(default)s",
    )
    parser.add_argument(
        "--first-index",
        type=int,
        help="timestep of the first frame; default: the frontend's choice (two after the CME start)",
    )
    parser.add_argument(
        "--evict",
        choices=["data", "all", "none"],
        default="data",
        help="before each cold process: evict only the run's files (data, no root needed), "
        "drop the whole page cache (all, uses sudo), or nothing; default: %(default)s",
    )
    parser.add_argument("--size", default="1200x800", help="view size WxH; default: %(default)s")
    parser.add_argument("--quality", type=int, default=100, help="JPEG quality; default: %(default)s")
    parser.add_argument(
        "--mode",
        choices=["breakdown", "production"],
        default="breakdown",
        help="breakdown times read and each filter separately; production runs the "
        "server's own path only (to check instrumentation overhead); default: %(default)s",
    )
    parser.add_argument(
        "--frame-path",
        choices=["request", "stream", "both"],
        default="request",
        help="how frames are produced: request (the client asks for each time step and waits for its "
        "image), stream (the server's frame stream renders ahead and encodes while the next frame "
        "renders; needs server code with frames.py), or both, each in its own cold processes and "
        "in the warm process; default: %(default)s",
    )
    parser.add_argument("--cpuset", help="docker --cpuset-cpus for the server container, e.g. 0-3")
    parser.add_argument("--memory", help="docker --memory limit, e.g. 8g")
    parser.add_argument(
        "--pvpython-args",
        default="",
        help="extra pvpython arguments, comma separated (EXTRA_PVPYTHON_ARGS); "
        "'--venv /opt/pv-venv' is added on its own when the image has that venv, as the launcher does",
    )
    parser.add_argument(
        "--sample-interval",
        type=float,
        default=1.0,
        help="seconds between samples of the machine's CPU, memory and disk use; 0 turns sampling "
        "off; default: %(default)s",
    )
    parser.add_argument(
        "--baseline-seconds",
        type=float,
        default=5.0,
        help="seconds to watch what the machine is doing before the benchmark starts; 0 skips it; "
        "default: %(default)s",
    )
    parser.add_argument("--quick", action="store_true", help="smoke test: 1 cold rep, 12 timesteps, 2 setups")
    args = parser.parse_args(argv)
    if args.quick:
        args.cold_reps = 1
        args.timesteps = "12"
        if args.setups == ",".join(SETUPS):
            args.setups = "frontend-default,+streamlines"
    for name in ("cold_reps", "warm_passes", "sample_interval", "baseline_seconds"):
        if getattr(args, name) < 0:
            parser.error(f"--{name.replace('_', '-')} can't be negative")
    timesteps = re.fullmatch(r"all|(\d+)|(\d*):(\d*)(?::(\d+))?", args.timesteps)
    if not timesteps:
        parser.error("--timesteps must be 'all', a count, or start:stop:step")
    if timesteps[1] is not None and int(timesteps[1]) == 0:
        parser.error("--timesteps count must be positive")
    if timesteps[4] is not None and int(timesteps[4]) == 0:
        parser.error("--timesteps step must be positive")
    if timesteps[2] and timesteps[3] and int(timesteps[2]) >= int(timesteps[3]):
        parser.error("--timesteps start:stop needs start below stop")
    args.setups = split_setups(parser, args.setups, "--setups")
    args.cold_setups = split_setups(parser, args.cold_setups, "--cold-setups")
    match = re.fullmatch(r"(\d+)x(\d+)", args.size)
    if not match:
        parser.error("--size must look like 1200x800")
    args.size = [int(match[1]), int(match[2])]
    if not 1 <= args.quality <= 100:
        parser.error("--quality must be 1 to 100")
    args.run = args.run.expanduser().resolve()
    if not args.run.is_dir():
        parser.error(f"run directory not found: {args.run}")
    if args.server_code:
        args.server_code = args.server_code.expanduser().resolve()
        if not (args.server_code / "app.py").is_file():
            parser.error(f"--server-code has no app.py: {args.server_code}")
    return args


def split_setups(parser, value, option):
    if value.strip().lower() == "none":
        return []
    names = [v.strip() for v in value.split(",") if v.strip()]
    for name in names:
        if name not in SETUPS:
            parser.error(f"{option}: unknown setup {name!r}; choose from {', '.join(SETUPS)}")
    return names


# ---------------------------------------------------------------- page cache


_libc = ctypes.CDLL(None, use_errno=True)
_libc.mmap.restype = ctypes.c_void_p
_libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
_libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
_libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_ubyte)]
_PAGE = mmap.PAGESIZE


def resident_bytes(path):
    """Bytes of the file currently in the page cache (via mincore), or None."""
    size = path.stat().st_size
    if size == 0:
        return 0
    fd = os.open(path, os.O_RDONLY)
    try:
        addr = _libc.mmap(None, size, mmap.PROT_READ, mmap.MAP_SHARED, fd, 0)
        if addr in (None, ctypes.c_void_p(-1).value):
            return None
        try:
            pages = (size + _PAGE - 1) // _PAGE
            vec = (ctypes.c_ubyte * pages)()
            if _libc.mincore(addr, size, vec) != 0:
                return None
            return min(sum(v & 1 for v in vec) * _PAGE, size)
        finally:
            _libc.munmap(addr, size)
    finally:
        os.close(fd)


def run_files(run):
    return sorted(p for p in run.iterdir() if p.is_file())


def cache_state(run):
    files = run_files(run)
    total = sum(p.stat().st_size for p in files)
    try:
        resident = sum(resident_bytes(p) or 0 for p in files)
    except OSError:
        return {"bytes": total, "resident_bytes": None, "resident_fraction": None}
    return {"bytes": total, "resident_bytes": resident, "resident_fraction": resident / total if total else 0}


def evict(run, how):
    if how == "none":
        return
    if how == "all":
        subprocess.run(["sync"], check=True)
        result = subprocess.run(
            ["sudo", "-n", "tee", "/proc/sys/vm/drop_caches"],
            input=b"3\n",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            sys.exit(
                "--evict all needs passwordless sudo for 'tee /proc/sys/vm/drop_caches': "
                + result.stderr.decode().strip()
            )
        return
    for path in run_files(run):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


# ---------------------------------------------------------------- environment


def command_output(cmd, cwd=None):
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def host_info():
    info = {
        "platform": platform.platform(),
        "kernel": platform.release(),
        "cpu_count": os.cpu_count(),
        "cpu_model": None,
        "mem_total_gib": None,
        "ec2": None,
    }
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    info["cpu_model"] = line.split(":", 1)[1].strip()
                    break
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    info["mem_total_gib"] = round(int(line.split()[1]) / 1024**2, 2)
    except OSError:
        pass
    info["ec2"] = ec2_info()
    return info


def ec2_info():
    """Instance type and placement from the EC2 metadata service, only on EC2."""
    try:
        vendor = Path("/sys/devices/virtual/dmi/id/board_vendor").read_text()
    except OSError:
        return None
    if "Amazon" not in vendor:
        return None
    import urllib.request

    base = "http://169.254.169.254/latest"
    try:
        token_req = urllib.request.Request(
            f"{base}/api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}
        )
        token = urllib.request.urlopen(token_req, timeout=1).read().decode()
        out = {}
        for key in ("instance-type", "placement/availability-zone", "ami-id"):
            req = urllib.request.Request(f"{base}/meta-data/{key}", headers={"X-aws-ec2-metadata-token": token})
            out[key] = urllib.request.urlopen(req, timeout=1).read().decode()
        return out
    except OSError:
        return {"error": "metadata service unavailable"}


CODE_HASH = (
    "cd {dir} && find . -name '*.py' -not -path '*/__pycache__/*' | LC_ALL=C sort "
    "| xargs sha256sum | sha256sum | cut -c1-16"
)


def image_details(image):
    """The image's pvpython venv (if any), a hash of its server code, and whether that has frames.py."""
    script = (
        "test -d /opt/pv-venv && echo venv=/opt/pv-venv; test -f /pvw/server/frames.py && echo frames=yes; "
        "echo hash=$(" + CODE_HASH.format(dir="/pvw/server") + ")"
    )
    out = command_output(["docker", "run", "--rm", "--entrypoint", "sh", image, "-c", script]) or ""
    values = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return values.get("venv"), values.get("hash"), values.get("frames") == "yes"


def local_code_hash(path):
    return command_output(["sh", "-c", CODE_HASH.format(dir=f"'{path}'")])


def git_info(path):
    sha = command_output(["git", "rev-parse", "HEAD"], cwd=path)
    if sha is None:
        return None
    status = command_output(["git", "status", "--porcelain"], cwd=path)
    return {
        "sha": sha,
        "branch": command_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path),
        "dirty": bool(status),
    }


def image_info(image):
    out = command_output(["docker", "image", "inspect", image, "--format", "{{json .}}"])
    if out is None:
        sys.exit(f"Docker image not found: {image} (build it, or pass --image)")
    data = json.loads(out)
    return {"name": image, "id": data.get("Id"), "created": data.get("Created"), "digests": data.get("RepoDigests")}


def run_info(run):
    files = run_files(run)
    info = {
        "path": str(run),
        "name": run.name,
        "id": run.name[len("pv-ready-data-"):] if run.name.startswith("pv-ready-data-") else run.name,
        "files": len(files),
        "vts_files": sum(1 for p in files if p.suffix == ".vts"),
        "bytes": sum(p.stat().st_size for p in files),
        "metadata": None,
        "cme_times": [],
    }
    meta = run / "metadata.json"
    if meta.is_file():
        try:
            data = json.loads(meta.read_text())
            info["metadata"] = {k: data.get(k) for k in ("run_id", "program", "data_format", "grid", "cme_time")}
            info["cme_times"] = parse_cme_times(data.get("cme_time"))
        except (OSError, ValueError):
            pass
    return info


def parse_cme_times(value):
    """CME start times as epoch seconds; metadata wraps each in quotes."""
    out = []
    for item in (value or "").split("\n"):
        item = item.strip().strip("'\"")
        if not item:
            continue
        try:
            dt = datetime.datetime.fromisoformat(item.replace("Z", ""))
        except ValueError:
            continue
        out.append(dt.replace(tzinfo=datetime.timezone.utc).timestamp())
    return out


# ---------------------------------------------------------------- processes


def run_process(args, label, setups, passes, cold, paths, run, log):
    data_root = "/data"
    mount = f"{data_root}/{run['name'] if run['name'].startswith('pv-ready-data-') else 'pv-ready-data-' + run['id']}"
    config = {
        "process": label,
        "cold": cold,
        "setups": setups,
        "passes": passes,
        "paths": paths,
        "mode": args.mode,
        "data_root": data_root,
        "run_id": run["id"],
        "timesteps": args.timesteps,
        "first_index": args.first_index,
        "cme_times": run["cme_times"],
        "size": args.size,
        "quality": args.quality,
    }
    name = f"h3lioviz-bench-{uuid.uuid4().hex[:8]}"
    cmd = [
        "docker", "run", "--rm", "--name", name,
        "--entrypoint", "/opt/paraview/bin/pvpython",
        "-e", "BENCH_CONFIG=" + json.dumps(config),
        "-v", f"{BENCH_DIR}:/bench:ro",
        "-v", f"{args.run}:{mount}:ro",
    ]
    if args.server_code:
        cmd += ["-v", f"{args.server_code}:/pvw/server:ro"]
    if args.cpuset:
        cmd += ["--cpuset-cpus", args.cpuset]
    if args.memory:
        cmd += ["--memory", args.memory]
    cmd.append(args.image)
    if args.image_venv:
        cmd += ["--venv", args.image_venv]
    cmd += [a for a in args.pvpython_args.split(",") if a]
    cmd.append("/bench/server_pipeline.py")

    events = []
    log.write(f"\n===== {label} =====\n$ {' '.join(cmd)}\n")
    sampler = None
    if args.sample_interval > 0 and sysmon.available():
        sampler = sysmon.SystemSampler(args.sample_device, args.sample_interval).start()
    started = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    frames = 0
    try:
        for line in proc.stdout:
            if not line.startswith("BENCH "):
                log.write(line)
                continue
            event = json.loads(line[6:])
            if event["kind"] == "hello":
                event["container_launch_s"] = event["wall"] - started
            events.append(event)
            if event["kind"] == "startup":
                print(f"  {label}: first frame after {event['time_to_first_frame']:.2f} s", file=sys.stderr)
            elif event["kind"] == "frame":
                frames += 1
                if frames % 25 == 0:
                    print(
                        f"  {label}: {frames} frames ({event['setup']}, {event['pass_kind']})",
                        file=sys.stderr,
                    )
            elif event["kind"] == "error":
                print(f"  {label}: ERROR {event['message']}\n{event['traceback']}", file=sys.stderr)
        proc.wait()
    except KeyboardInterrupt:
        subprocess.run(["docker", "kill", name], capture_output=True)
        raise
    finally:
        samples = sampler.stop() if sampler else []
    wall = time.time() - started
    if proc.returncode != 0 and not any(e["kind"] == "error" for e in events):
        events.append({"kind": "error", "process": label, "message": f"exit code {proc.returncode}; see log"})
    for sample in samples:
        sample["process"] = label
    return events, wall, samples, started


# ---------------------------------------------------------------- statistics


def stats(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    return {
        "n": len(values),
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "stdev": statistics.stdev(values) if len(values) > 1 else None,
    }


def group_key(path, kind, setup):
    """Name of a summary group; the request path's names have no prefix."""
    return f"{kind}/{setup}" if path == "request" else f"{path}/{kind}/{setup}"


def stage_value(frame, stage):
    if stage in ("total", "total_with_encode"):
        return frame[stage]
    return frame["stages"].get(stage)


def resource_stats(samples, windows):
    """Statistics of each resource metric over the samples inside the windows, [(process, start,
    end)] in wall-clock seconds. A sample covers the interval before its time; it belongs to a
    window if the middle of that interval does."""
    by_process = {}
    for sample in samples:
        by_process.setdefault(sample["process"], []).append(sample)
    chosen = []
    for process, start, end in windows:
        chosen += [x for x in by_process.get(process, []) if start <= x["t"] - x["dt"] / 2 <= end]
    if not chosen:
        return None
    entry = {"samples": len(chosen)}
    for metric in RESOURCE_METRICS:
        entry[metric] = stats([x.get(metric) for x in chosen])
    return entry


def summarize(startups, frames, switches, samples=(), passes=()):
    summary = {"startup": {}, "playback": {}, "switches": {}}

    # Startup and time to first frame, per cold/warm and setup
    groups = {}
    for s in startups:
        groups.setdefault((s.get("path", "request"), "cold" if s["cold"] else "warm", s["setup"]), []).append(s)
    for (path, kind, setup), items in groups.items():
        entry = {
            "path": path,
            "time_to_first_frame": stats([s["time_to_first_frame"] for s in items]),
            "time_to_first_frame_spare": stats([s.get("time_to_first_frame_spare") for s in items]),
        }
        for stage in STARTUP_STAGES:
            entry[stage] = stats([s["stages"].get(stage) for s in items])
        entry["first_frame_stages"] = {
            stage: stats([stage_value(s["first_frame"], stage) for s in items]) for stage in STAGES
        }
        entry["resources"] = resource_stats(
            samples, [(s["process"], s["wall_start"], s["wall_end"]) for s in items if "wall_start" in s]
        )
        summary["startup"][group_key(path, kind, setup)] = entry

    # Playback, per setup and pass kind (prime passes only warm the cache)
    groups = {}
    for f in frames:
        if f["pass_kind"] == "prime":
            continue
        groups.setdefault((f.get("path", "request"), f["pass_kind"], f["setup"]), []).append(f)
    for (path, kind, setup), items in sorted(groups.items()):
        entry = {"path": path, "kind": kind, "setup": setup}
        for stage in STAGES:
            entry[stage] = stats([stage_value(f, stage) for f in items])
        entry["fps"] = 1 / entry["total_with_encode"]["mean"] if entry["total_with_encode"] else None
        # Frames per second over whole passes, which also counts what happens between frames
        entry["pass_fps"] = stats(
            [x["frames"] / x["seconds"] for x in passes
             if (x.get("path", "request"), x["pass_kind"], x["setup"]) == (path, kind, setup) and x["seconds"] > 0]
        )
        entry["image_bytes"] = stats([f["image_bytes"] for f in items])
        entry["disk_read_bytes"] = stats([f.get("disk_read_bytes") for f in items])
        entry["cpu_s"] = stats([f.get("cpu_s") for f in items])
        entry["peak_rss_mb"] = max((f.get("peak_rss_mb") or 0) for f in items)
        details = {}
        for f in items:
            for name, value in {**f.get("read_detail", {}), **f.get("filter_detail", {})}.items():
                details.setdefault(name, []).append(value)
        entry["per_filter"] = {name: stats(values) for name, values in sorted(details.items())}
        by_index = {}
        for f in items:
            by_index.setdefault(f["index"], []).append(f["total"])
        slowest = sorted(by_index.items(), key=lambda kv: -statistics.median(kv[1]))[:5]
        entry["slowest_timesteps"] = [{"index": i, "median_total": statistics.median(v)} for i, v in slowest]
        spans = {}  # the stretch of time each pass of this group took, in each process
        for f in items:
            lo, hi = spans.get((f["process"], f["pass_number"]), (f["wall_start"], f["wall_end"]))
            spans[(f["process"], f["pass_number"])] = (min(lo, f["wall_start"]), max(hi, f["wall_end"]))
        entry["resources"] = resource_stats(samples, [(p, lo, hi) for (p, _), (lo, hi) in spans.items()])
        summary["playback"][group_key(path, kind, setup)] = entry

    # Cost of each layer over the frontend's view (warm medians), for each frame path
    for path in sorted({e["path"] for e in summary["playback"].values()}):
        base = summary["playback"].get(group_key(path, "warm", "frontend-default"))
        if not base:
            continue
        costs = {
            e["setup"]: {
                "median_total_delta": e["total"]["median"] - base["total"]["median"],
                "median_render_delta": e["render"]["median"] - base["render"]["median"]
                if e["render"] and base["render"]
                else None,
            }
            for e in summary["playback"].values()
            if e["path"] == path and e["kind"] == "warm" and e["setup"] != "frontend-default"
        }
        name = "layer_cost_vs_frontend_default" + ("" if path == "request" else f"_{path}")
        summary[name] = costs

    for s in switches:
        summary["switches"].setdefault(f"{s['from_setup']}->{s['to_setup']}", []).append(s["seconds"])
    summary["switches"] = {k: stats(v) for k, v in summary["switches"].items()}
    return summary


def print_summary(summary):
    def ms(entry):
        if not entry:
            return "      -"
        return f"{entry['median'] * 1000:7.0f}"

    print("\nStartup (median ms over processes)")
    print(f"  {'group':32} {'TTFF':>7} {'spare':>7} {'imports':>7} {'load':>7} {'1st frm':>7}  n")
    for key, e in summary["startup"].items():
        imports = None
        if e["import_paraview"] and e["import_app"]:
            imports = {"median": e["import_paraview"]["median"] + e["import_app"]["median"]}
        print(
            f"  {key:32} {ms(e['time_to_first_frame'])} {ms(e['time_to_first_frame_spare'])} "
            f"{ms(imports)} {ms(e['load_model'])} "
            f"{ms(e['first_frame'])}  {e['time_to_first_frame']['n']}"
        )
    print("\nPlayback (median ms per frame; fps from the mean total, pass fps from the length of whole passes)")
    print(
        f"  {'group':32} {'read':>7} {'filters':>7} {'settime':>7} {'render':>7} {'wait':>7} {'encode':>7} "
        f"{'total':>7} {'fps':>6} {'passfps':>7} {'n':>5}"
    )
    for key, e in summary["playback"].items():
        pass_fps = f"{e['pass_fps']['mean']:7.2f}" if e.get("pass_fps") else f"{'-':>7}"
        print(
            f"  {key:32} {ms(e['read'])} {ms(e['filters'])} {ms(e['set_time'])} {ms(e['render'])} "
            f"{ms(e['wait'])} {ms(e['encode'])} {ms(e['total_with_encode'])} {e['fps']:6.2f} {pass_fps} "
            f"{e['total']['n']:5d}"
        )
    if any(e["path"] == "stream" for e in summary["playback"].values()):
        print(
            "  stream rows: render includes set time and the pixel capture; wait is time blocked before the\n"
            "  render for an encode slot; encode runs on worker threads, overlapped with the next frame's\n"
            "  render, so it is not in total. Sending the frames over the websocket is not included."
        )
    rows = [(f"startup {key}", e.get("resources")) for key, e in summary["startup"].items()]
    rows += [(key, e.get("resources")) for key, e in summary["playback"].items()]
    rows = [(key, r) for key, r in rows if r]
    if rows:
        def cell(entry, width, field="mean", digits=0, scale=1):
            if entry is None or entry[field] is None:
                return f"{'-':>{width}}"
            return f"{entry[field] / scale:{width}.{digits}f}"

        print("\nSystem resources (whole machine; mean unless marked peak)")
        print(
            f"  {'group':32} {'cpu%':>6} {'peak':>5} {'cores':>6} {'iowait%':>8} {'steal%':>7} "
            f"{'mem GiB':>8} {'disk MB/s':>10} {'peak':>6} {'read ms':>8} {'n':>5}"
        )
        for key, r in rows:
            print(
                f"  {key:32} {cell(r['cpu_busy_pct'], 6)} {cell(r['cpu_busy_pct'], 5, 'max')} "
                f"{cell(r['cores_busy'], 6, digits=1)} {cell(r['cpu_iowait_pct'], 8, digits=1)} "
                f"{cell(r['cpu_steal_pct'], 7, digits=1)} {cell(r['mem_used_mib'], 8, 'max', 1, 1024)} "
                f"{cell(r['disk_read_mb_s'], 10, digits=1)} {cell(r['disk_read_mb_s'], 6, 'max')} "
                f"{cell(r['disk_read_latency_ms'], 8, 'median', 2)} {r['samples']:5d}"
            )
    for name, label in (("layer_cost_vs_frontend_default", "request path"),
                        ("layer_cost_vs_frontend_default_stream", "stream path")):
        if summary.get(name):
            print(f"\nLayer cost over frontend-default (warm, median ms, {label})")
            for setup, d in summary[name].items():
                print(f"  {setup:32} {d['median_total_delta'] * 1000:+8.0f}")


# ---------------------------------------------------------------- main


def measure_baseline(seconds):
    """What the machine is doing before the first process starts, and a warning if it is busy."""
    if not sysmon.available():
        return None
    print(f"Watching the machine for {seconds:g} s before starting...", file=sys.stderr)
    baseline = sysmon.measure_baseline(seconds)
    baseline["other_containers"] = (command_output(["docker", "ps", "--format", "{{.Names}}"]) or "").split()
    print(
        f"  load {baseline['loadavg'][0]:.2f}, CPU {baseline['cpu_busy_pct']:.0f}% busy, "
        f"{baseline['mem_available_mib'] / 1024:.1f} GiB memory available",
        file=sys.stderr,
    )
    if baseline["cpu_busy_pct"] > BASELINE_BUSY_WARN_PCT or baseline["other_containers"]:
        top = ", ".join(f"{p['name']} {p['cpu_pct']:.0f}%" for p in baseline["busiest_processes"][:3])
        parts = [f"the machine is {baseline['cpu_busy_pct']:.0f}% busy"]
        if baseline["other_containers"]:
            parts.append(f"{len(baseline['other_containers'])} other container(s) are running")
        print(
            f"  Warning: before the benchmark starts, {' and '.join(parts)}"
            + (f" (busiest, as a share of one core: {top})" if top else "")
            + "; the timings include that competition",
            file=sys.stderr,
        )
    return baseline


def main():
    args = parse_args()
    if shutil.which("docker") is None:
        sys.exit("docker not found")
    run = run_info(args.run)
    image = image_info(args.image)  # before running the image, which would try to pull a missing one
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = args.out or BENCH_DIR / "results" / f"{args.label}-{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    log_path = out.with_suffix(".log")

    code_dir = args.server_code or REPO_ROOT
    args.image_venv, image_code_hash, image_has_frames = image_details(args.image)
    paths = ["request", "stream"] if args.frame_path == "both" else [args.frame_path]
    has_frames = (args.server_code / "frames.py").is_file() if args.server_code else image_has_frames
    if "stream" in paths and not has_frames:
        sys.exit(
            "--frame-path stream needs server code with frames.py (the frame stream). "
            + ("The --server-code directory has none." if args.server_code else "The image's server code has none; "
               "pass --server-code with a pvw/server that has it, or an image built from code that does.")
        )
    checkout_code = args.server_code or REPO_ROOT / "pvw" / "server"
    checkout_hash = local_code_hash(checkout_code)
    if not args.server_code and image_code_hash != checkout_hash:
        print(
            f"Note: the image's server code differs from {checkout_code}; the git commit "
            "recorded is this checkout's, not the image's",
            file=sys.stderr,
        )
    args.sample_device = None
    if args.sample_interval > 0 and not sysmon.available():
        print("Note: no /proc here, so no resource samples", file=sys.stderr)
    elif args.sample_interval > 0:
        args.sample_device = sysmon.find_device(args.run)
        if args.sample_device is None:
            print(f"Note: no block device found for {args.run}; disk samples are left out", file=sys.stderr)
    baseline = measure_baseline(args.baseline_seconds) if args.baseline_seconds > 0 else None
    result = {
        "schema_version": SCHEMA_VERSION,
        "label": args.label,
        "started": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "config": {
            k: (str(v) if isinstance(v, Path) else v)
            for k, v in vars(args).items()
            if k not in ("out",)
        },
        "environment": {
            "host": host_info(),
            "image": image,
            "git": git_info(code_dir),
            "server_code": {
                "source": "mounted " + str(args.server_code) if args.server_code else "image",
                "image_hash": image_code_hash,
                "checkout_hash": checkout_hash,
                "image_matches_checkout": image_code_hash == checkout_hash,
            },
            "run": run,
            "baseline": baseline,
        },
        "resources": {"interval_s": args.sample_interval, "device": args.sample_device, "samples": []}
        if args.sample_interval > 0
        else None,
        "processes": [],
        "passes": [],
        "startups": [],
        "frames": [],
        "switches": [],
        "errors": [],
    }

    plan = []  # (label, setups, passes, cold, frame paths)
    for setup in args.cold_setups:
        for path in paths:
            for rep in range(args.cold_reps):
                label = f"cold-{setup}-{rep + 1}" if len(paths) == 1 else f"cold-{setup}-{path}-{rep + 1}"
                plan.append((label, [setup], ["cold"] + ["warm"] * args.warm_passes, True, [path]))
    if args.setups:
        plan.append(("warm", args.setups, ["prime"] + ["warm"] * args.warm_passes, False, paths))
    if not plan:
        sys.exit("nothing to run: no setups and no cold setups")

    print(f"Benchmarking {run['name']} with {args.image}: {len(plan)} processes", file=sys.stderr)
    with open(log_path, "w") as log:
        for label, setups, passes, cold, process_paths in plan:
            try:
                before = None
                if cold:
                    evict(args.run, args.evict)
                    before = cache_state(args.run)
                    print(
                        f"{label}: page cache holds {before['resident_fraction']:.0%} of the run"
                        if before["resident_fraction"] is not None
                        else f"{label}: starting",
                        file=sys.stderr,
                    )
                else:
                    print(f"{label}: setups {', '.join(setups)}", file=sys.stderr)
                events, wall, samples, started = run_process(
                    args, label, setups, passes, cold, process_paths, run, log
                )
            except KeyboardInterrupt:
                # Keep what the finished processes measured; this one's samples are lost
                print(f"\nInterrupted during {label}; writing the results of the processes before it",
                      file=sys.stderr)
                result["errors"].append({"process": label, "message": "interrupted"})
                result["interrupted"] = True
                break
            if result["resources"]:
                result["resources"]["samples"] += samples
            process = {"label": label, "cold": cold, "setups": setups, "passes": passes,
                       "paths": process_paths, "started": started, "wall_s": wall, "cache_before": before}
            for e in events:
                kind = e.pop("kind")
                if kind == "hello":
                    process["container_launch_s"] = e["container_launch_s"]
                elif kind == "meta":
                    process["meta"] = e
                elif kind == "startup":
                    e["wall_start"] = started  # the host launched the container at this time
                    result["startups"].append(e)
                elif kind == "frame":
                    result["frames"].append(e)
                elif kind == "pass":
                    result["passes"].append(e)
                elif kind == "switch":
                    result["switches"].append(e)
                elif kind == "done":
                    process["script_s"] = e["seconds"]
                elif kind == "error":
                    result["errors"].append(e)
            result["processes"].append(process)

    all_samples = result["resources"]["samples"] if result["resources"] else []
    result["summary"] = summarize(
        result["startups"], result["frames"], result["switches"], all_samples, result["passes"]
    )
    result["finished"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    out.write_text(json.dumps(result, indent=1))
    print_summary(result["summary"])
    print(f"\nResults: {out}\nLog: {log_path}")
    if result["errors"]:
        print(f"{len(result['errors'])} process error(s); see the log", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
