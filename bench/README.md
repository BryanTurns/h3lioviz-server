# Server pipeline benchmark

Times the ParaView side of h3lioviz-server, without a browser or network: how long a new
session takes to show its first frame, and how long each frame of playback takes, split into
stages. Cold start, with the run's files not in the page cache, is the main case, because that
is what users hit.

`run_server_bench.py` runs on the host. It starts `server_pipeline.py` under pvpython inside
the server's Docker image, once for each process in the plan below, and writes all raw samples
and summary statistics to one JSON file.

## Requirements

- Linux, Python 3.8 or later, and Docker. Nothing else needs to be installed.
- A server image. To build one from this checkout without the frontend:

  ```sh
  docker build --build-arg BUILD_FRONTEND=false -t h3lioviz-server:local .
  ```

- A processed run directory (`pv-ready-data-*`).

## Usage

```sh
# Quick check that everything works (about 2 minutes)
bench/run_server_bench.py --quick --run data/pv-ready-data-58463

# Full run with the defaults
bench/run_server_bench.py --run data/pv-ready-data-58463 --label main

# Test uncommitted server code without rebuilding the image
bench/run_server_bench.py --server-code pvw/server --label my-change
```

Results go to `bench/results/<label>-<time>.json`, with the ParaView output in a `.log` next to
it. A summary table is printed at the end.

### Options

| Option | Default | Description |
| --- | --- | --- |
| `--run PATH` | `data/pv-ready-data-58463` | Run directory to load |
| `--image NAME` | `h3lioviz-server:local` | Server image |
| `--server-code DIR` | none | Mount this `pvw/server` over the image's copy |
| `--cold-reps N` | 3 | New processes per cold setup |
| `--warm-passes N` | 1 | Warm passes after each cold pass, and per setup in the warm process |
| `--cold-setups LIST` | `frontend-default` | Setups that get cold processes (or `none`) |
| `--setups LIST` | all | Setups for the warm process (or `none`) |
| `--timesteps SPEC` | `all` | `all`, a count spread evenly over the run, or `start:stop:step` (indices; stop defaults to the end). The first frame's timestep isn't played again in the passes |
| `--first-index N` | frontend's choice | Timestep of the first frame |
| `--evict data\|all\|none` | `data` | How to clear the cache before a cold process (see below) |
| `--size WxH` | `1200x800` | View size |
| `--quality N` | 100 | JPEG quality (the frontend's still quality is 100) |
| `--mode breakdown\|production` | `breakdown` | `production` skips the per-stage updates (see below); applies to the request path |
| `--frame-path request\|stream\|both` | `request` | How frames are produced (see Frame paths below). `stream` needs server code with `frames.py` |
| `--cpuset`, `--memory` | none | Docker CPU and memory limits for the server container |
| `--pvpython-args` | none | Extra pvpython arguments, comma separated, like `EXTRA_PVPYTHON_ARGS`. `--venv /opt/pv-venv` is added on its own when the image has it, as the launcher does |
| `--sample-interval S` | 1 | Seconds between samples of the machine's CPU, memory and disk use; 0 turns sampling off |
| `--baseline-seconds S` | 5 | Seconds to watch the machine before the first process starts; 0 skips it |
| `--quick` | | 1 cold rep, 12 timesteps, 2 setups |

## What a run does

1. **Cold processes**: for each cold setup, `--cold-reps` times:
   - Evict the run's files from the page cache, and record how much of the run is still cached.
   - Start a new pvpython process and time startup to the first frame.
   - Play every timestep once (the **cold** pass: every file is read from disk), then
     `--warm-passes` more times (**warm**).
2. **Warm process**: one more process that plays every timestep once to fill the cache
   (**prime**, not included in the statistics). Then, for each setup in `--setups`, it switches
   layers (timing the switch) and plays `--warm-passes` warm passes.

With `--frame-path both`, each cold setup gets `--cold-reps` processes for each path (a process
runs one path, so each path's cold pass reads the files from disk), and the warm process plays
every setup in both paths, request first.

A pass starts at the timestep after the first frame, continues forward to the last timestep,
then wraps around to the start, so every timestep is read once.

Ctrl+C stops the run. The results of the processes that had finished are still written, with
`interrupted` set; what the interrupted process had measured is lost.

### Cold

`--evict data` (the default) calls `posix_fadvise(DONTNEED)` on each file of the run. This
doesn't need root, and it leaves ParaView's own libraries cached, as they would be on a server
that has already started sessions: a user's cold start reads a run that isn't cached in a new
process. `--evict all` drops the whole page cache with `sudo tee /proc/sys/vm/drop_caches`,
for the first session after a reboot. Each process records the disk bytes it read per frame
(`disk_read_bytes`), which confirms that cold frames read from disk.

### Startup stages

| Stage | What it covers |
| --- | --- |
| `interpreter` | pvpython start, up to the first line of the script |
| `import_paraview` | `paraview.simple` and `paraview.web` |
| `import_app` | the server's `app` module (includes importing the colormap presets) |
| `app_init` | the web application object and `App()` |
| `load_model` | `App.load_model`, which the frontend calls first |
| `frontend_state` | the calls the frontend makes after loading (visibility, colours, plane), timed per call in `frontend_detail` |
| `first_frame` | the first frame at the frontend's first timestep, including encode |

`time_to_first_frame` is the sum of these: a session process started for the user.
`time_to_first_frame_spare` is `load_model` + `frontend_state` + `first_frame`: what the user
waits for when the launcher hands them its spare process (`pvw/launcher/spare_launcher.py`),
which has already started pvpython, imported everything and created the App. Neither includes
the launcher, the WebSocket connection or the browser; the browser-driven latency bench
measures those.

### Frame stages (request path)

| Stage | What it covers |
| --- | --- |
| `read` | the reader (and anything between it and `App.data`) for the new time |
| `filters` | every visible filter, upstream first, timed one by one in `filter_detail` |
| `set_time` | `TimeKeeper.Time = t`, which is what `pv.time.index.set` does |
| `render` | what the server's image delivery (`_ImageDelivery.stillRender` in `app_server.py`) does: `App.size_text`, applying the view's properties, then `vtkPVWebApplication.StillRenderToBuffer` |
| `encode` | a JPEG encode of the rendered image at `--quality` |
| `total` | read to render, timed directly (not the sum of the stages) |
| `total_with_encode` | `total` + `encode`; frames per second come from its mean |

ParaView would run the reader and filters inside the render anyway. Updating them first only
lets each one be timed separately. `--mode production` skips that step, so the work happens
inside `render` exactly as in the server; comparing the two totals shows the instrumentation
overhead.

The server encodes JPEGs on a background thread, so `encode` is a separate encode of the same
image at the same quality, timed after `total`.

Each frame also records `image_bytes`, `disk_read_bytes`, `cpu_s` (CPU time of the process
during the frame), `rss_mb` and `peak_rss_mb`.

### Frame paths

`request` (the default) is how the server answers a client that asks for each time step and
waits for its image: render, then encode, one after the other. The stages above are its stages.

`stream` is the server's frame stream (`pvw/server/frames.py`), which renders time steps ahead
of the client and encodes each frame's JPEG on worker threads while the next frame renders. The
benchmark calls the stream's own `FrameStream._render` and its encode pool, so it follows that
code, and it needs server code that has `frames.py`: pass `--server-code` with a `pvw/server` that
has it if the image's doesn't. A stream frame has these stages:

| Stage | What it covers |
| --- | --- |
| `render` | everything `_render` does: set the time, apply it to the view, render and capture the pixels |
| `wait` | time blocked before the render because `MAX_ENCODING` frames were still waiting to be encoded |
| `encode` | the Pillow JPEG encode on a worker thread; overlapped with the next render, so not in `total` |
| `total`, `total_with_encode` | `wait` + `render`: the time between frames, so 1/`total` is the rate the stream produces frames |

`encode` is the time the encode took on its worker thread, not a CPU cost: `frames.py` notes that a render
holds Python's lock, so an encode can spend part of that time waiting for it. What the frame costs on the
critical path is `wait`, which is zero when the encodes keep up.

The stream's first frame (used for time to first frame) waits for its encode, so there `total_with_encode`
includes it. Stream frames have no `read`, `filters` or `set_time` stage, because `_render` does all of
that inside one call. Sending the frames over the websocket, and the client's credits (acks), are
not included, so the stream numbers are what the server can produce when the client keeps up. Its
benefit on a slow connection (the request loop takes about 2.5 round trips per frame) is a network
effect that this benchmark can't show; use the browser latency bench with a delay for that.

Every pass also records its length, so the table's `passfps` is frames divided by the whole pass's
time, which counts what happens between frames. Summary groups for the stream path are prefixed
with `stream/`, for example `stream/warm/frontend-default`.

### Setups

Every setup starts from the frontend's initial view: the ecliptic and meridional slices,
coloured by pressure, with no streamlines, field lines, radial slice or threshold.

| Setup | Adds |
| --- | --- |
| `floor` | nothing, and removes both slices: fixed cost only |
| `frontend-default` | nothing: what users see first |
| `+radial` | radial slice |
| `+streamlines` | ecliptic streamlines and arrows |
| `+fieldlines` | Earth and satellite field lines |
| `+contour` | the contour toggle with its default (pressure at 5) |
| `everything` | radial, streamlines, field lines and contour |

`layer_cost_vs_frontend_default` in the summary is each warm setup's median total minus the
frontend default's.

## System resources

While each process runs, a background thread on the host reads the kernel's counters from `/proc`
once per `--sample-interval` seconds and records one sample per interval. The numbers cover the
whole machine, not only the container: on a fresh EC2 instance the two are almost the same, and
on a laptop the difference is whatever else was running. Each sample has the wall-clock time it
ends at, so it can be lined up with frames and startup (every frame records `wall_start` and
`wall_end`). Sampling uses a few file reads per second and needs Linux.

| Sample field | What it is |
| --- | --- |
| `cpu_busy_pct` | share of all CPU time spent on work (not idle, waiting for I/O, or stolen) |
| `cpu_user_pct`, `cpu_system_pct` | the user and kernel parts of that |
| `cpu_iowait_pct` | time with nothing to run while a disk read was outstanding |
| `cpu_steal_pct` | time the hypervisor gave to other virtual machines; matters on EC2 |
| `cores_busy` | `cpu_busy_pct` as a number of cores |
| `busiest_core_pct` | the busiest single core: near 100 with few cores busy means a single thread is the limit |
| `mem_used_mib`, `mem_available_mib` | memory in use, and what is available without swapping |
| `page_cache_mib` | the file cache, which fills during a cold pass |
| `disk_read_mb_s`, `disk_read_iops` | what the disk holding the run actually read; page cache hits don't count |
| `disk_read_latency_ms` | mean time per read in the interval (blank when there were none) |
| `disk_write_mb_s` | writes, for example the results |
| `disk_busy_pct`, `disk_queue_depth` | how much of the interval the disk was busy, and the mean number of requests waiting |
| `cpu_stall_pct`, `io_stall_pct`, `mem_stall_pct` | the share of the interval in which some task waited for the CPU, a disk read or memory (the kernel's pressure stall information; blank if the kernel has none) |

The disk is the block device that holds the run directory, found through its device number or
`findmnt`. If none is found, the disk fields are left out and a note is printed.

The summary gives n, mean, median, min, max and stdev for each field, in a `resources` entry on
every startup group and every playback group. The samples that belong to a group are the ones
whose interval falls inside that group's frames (or inside startup, from the container launch to
the end of the first frame). The printed table shows the mean CPU and its peak, cores, iowait,
steal, peak memory in use, disk read rate (mean and peak) and median read time.

### Baseline

Before the first process starts, the benchmark watches the machine for `--baseline-seconds` and
records the load average, CPU use, memory, the busiest processes (summed by name, as a share of
one core) and the names of any other containers running. It prints a warning if the machine is
more than 10% busy or other containers are running. The benchmark still runs, and the timings
include that competition. The baseline is in `environment.baseline`.

## Output

```
schema_version, label, started, finished, interrupted (true if stopped with Ctrl+C)
config          every option used
environment     host (CPU, memory, kernel, EC2 instance type when on EC2), image id,
                git commit and dirty state, run (files, size, metadata), and a hash of
                the image's server code and of this checkout's, so a result says
                whether the recorded commit is the code that ran, and the baseline
processes       per process: cold or warm, setups, cache state before start, container
                start time, wall time, ParaView version, cells and points
startups        raw startup samples, with the first frame's full sample
passes          the length of every pass: process, setup, path, pass_kind, frames, seconds
frames          raw frame samples: process, setup, path, pass_kind (cold, warm, prime),
                timestep index, stages, filter_detail, read_detail, resources
switches        layer switches in the warm process: apply time and the next frame
resources       the sample interval, the disk's device name, and every system sample
                (tagged with its process)
errors          any process that failed
summary         n, mean, median, min, max, stdev for every stage, grouped by
                cold/warm and setup, plus the slowest 5 timesteps and layer costs;
                each group also has a resources entry with the same statistics for
                every sample field
```

## Comparing results

Compare results only when they come from the same machine type and run, which the
`environment` block records. A busy laptop varies a lot from run to run; use a dedicated
machine for numbers you want to keep.

## Running on EC2

[`ec2/run_ec2_bench.py`](ec2/README.md) runs this benchmark on a new EC2 instance and brings
the results back, so results come from the same kind of machine every time.
