"""Server pipeline benchmark: one ParaView process, run under pvpython.

Do not run this directly; run_server_bench.py starts it inside the server image
with its settings in the BENCH_CONFIG environment variable (JSON), because
pvpython parses some command-line options itself.

The process follows a user's session: it imports the server code, creates the
App, loads the run, puts the view in the frontend's initial state and renders
the frontend's first timestep. Then it plays through the run once for each
pass. Every measurement is printed as one JSON line starting with "BENCH ".

Each frame is split into stages, in the order ParaView would run them anyway:

  read      the reader (and any model-level filters) for the new time
  filters   every visible filter, updated one at a time, upstream first
  set_time  setting TimeKeeper.Time, as pv.time.index.set does: the app's
            time observer (time label, satellite positions)
  render    what the server's image delivery does: size the text, apply the
            view's properties, then vtkPVWebApplication.StillRenderToBuffer
            (render plus readback); encoding is queued on a
            background thread there
  encode    a JPEG encode of the rendered image at the same quality, timed
            here because the server's own encode runs off the main thread
  total     read + filters + set_time + render, timed directly, not summed

In "production" mode the read and filters stages are skipped, so their work
happens inside set_time exactly as it does in the server. Comparing its total
with the breakdown mode's total shows the instrumentation overhead.

Two frame paths can be timed (config "paths"). "request" is the one above: the
client asks for each time step and waits for its image, so render and encode
follow each other. "stream" is the server's frame stream (frames.py): the real
FrameStream._render sets the time, renders and captures the pixels, and a JPEG
encode (Pillow, on two worker threads) overlaps the next frame's render, with
at most MAX_ENCODING frames waiting to be encoded. A stream frame has these
stages instead: render (everything _render does), wait (blocked until an encode
slot is free, before the render), encode (on a worker, not in the total). Its
total is wait + render, the time between frames, so 1/total is the rate at
which the stream can produce frames. Sending the frames over the websocket is
not included. Each pass also gets a "pass" event with its length in seconds,
which gives the sustained frames per second.
"""

import json
import os
import resource
import sys
import time

T = time.perf_counter
_SCRIPT_START = T()


def emit(kind, **fields):
    fields["kind"] = kind
    sys.stdout.write("BENCH " + json.dumps(fields) + "\n")
    sys.stdout.flush()


def process_age_seconds():
    """Seconds since this process started, from /proc (includes interpreter start)."""
    try:
        with open("/proc/self/stat") as f:
            start_ticks = int(f.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
        return uptime - start_ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


class Resources:
    """Per-frame resource counters for this process."""

    def __init__(self):
        self._last = self._read()

    @staticmethod
    def _read():
        usage = resource.getrusage(resource.RUSAGE_SELF)
        disk = None
        try:
            with open("/proc/self/io") as f:
                for line in f:
                    if line.startswith("read_bytes:"):
                        disk = int(line.split()[1])
        except OSError:
            pass
        return usage.ru_utime + usage.ru_stime, disk

    def delta(self):
        cpu, disk = self._read()
        last_cpu, last_disk = self._last
        self._last = (cpu, disk)
        rss_mb = None
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        rss_mb = int(line.split()[1]) / 1024
        except OSError:
            pass
        return {
            "cpu_s": cpu - last_cpu,
            "disk_read_bytes": None if disk is None or last_disk is None else disk - last_disk,
            "rss_mb": rss_mb,
            "peak_rss_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
        }


def main():
    config = json.loads(os.environ["BENCH_CONFIG"])
    process_label = config["process"]
    startup = {}
    age = process_age_seconds()
    if age is not None:
        # Interpreter start up to the first line of this script
        startup["interpreter"] = age - (T() - _SCRIPT_START)
    emit("hello", process=process_label, wall=time.time())

    sys.path.insert(0, "/pvw/server")

    t = T()
    import paraview.simple as pvs
    from paraview import servermanager
    from paraview.web import pv_wslink  # what app_server.py imports

    startup["import_paraview"] = T() - t

    t = T()
    import app as app_module  # also imports the colormap presets

    startup["import_app"] = T() - t

    # The web application object the server's image delivery renders through
    t = T()
    web = pv_wslink.vtkPVWebApplication()
    web.SetImageEncoding(0)  # as app_server.py does
    app = app_module.App(config["data_root"])
    startup["app_init"] = T() - t

    t = T()
    app.load_model(config["run_id"])
    startup["load_model"] = T() - t

    view = app.view
    scene = pvs.GetAnimationScene()
    times = list(scene.TimeKeeper.TimestepValues)
    quality = config["quality"]
    width, height = config["size"]
    from vtkmodules.vtkIOImage import vtkJPEGWriter
    from vtkmodules.vtkRenderingCore import vtkWindowToImageFilter

    readback = vtkWindowToImageFilter()
    readback.SetInput(view.GetRenderWindow())
    readback.ShouldRerenderOff()
    readback.ReadFrontBufferOff()
    jpeg = vtkJPEGWriter()
    jpeg.WriteToMemoryOn()
    jpeg.SetQuality(quality)
    jpeg.SetInputConnection(readback.GetOutputPort())

    names = {}

    def name_of(proxy):
        if not names:
            for (name, _), source in pvs.GetSources().items():
                names[source.SMProxy.GetGlobalID()] = name
        return names.get(proxy.SMProxy.GetGlobalID(), proxy.GetXMLName())

    def upstream(proxy, order, seen):
        key = proxy.SMProxy.GetGlobalID()
        if key in seen:
            return
        seen.add(key)
        for prop_name in proxy.ListProperties():
            prop = proxy.GetProperty(prop_name)
            if not isinstance(prop, servermanager.InputProperty):
                continue
            for value in prop:
                source = getattr(value, "Proxy", value)
                if source is not None and hasattr(source, "SMProxy"):
                    upstream(source, order, seen)
        order.append(proxy)

    def read_proxies():
        order = []
        upstream(app.data, order, set())
        return order

    def visible_pipeline():
        """Visible sources and everything upstream of them, upstream first."""
        names.clear()
        read = read_proxies()
        read_ids = {p.SMProxy.GetGlobalID() for p in read}
        order, seen = [], set(read_ids)
        for source in pvs.GetSources().values():
            rep = servermanager.GetRepresentation(source, view)
            if rep is not None and rep.Visibility:
                upstream(source, order, seen)
        return read, order

    resources = Resources()

    def frame(index, pipeline):
        """Render one timestep; returns the sample (without labels)."""
        t_value = times[index]
        read, filters = pipeline
        stages, read_detail, filter_detail = {}, {}, {}
        wall_start = time.time()  # lets the host line this frame up with its resource samples
        start = T()
        if config["mode"] == "breakdown":
            for proxy in read:
                s = T()
                proxy.UpdatePipeline(t_value)
                read_detail[name_of(proxy)] = T() - s
            stages["read"] = T() - start
            s0 = T()
            for proxy in filters:
                s = T()
                proxy.UpdatePipeline(t_value)
                filter_detail[name_of(proxy)] = T() - s
            stages["filters"] = T() - s0
        s = T()
        # What pv.time.index.set does. Setting scene.AnimationTime instead
        # would also render the view, so every frame would render twice.
        scene.TimeKeeper.Time = t_value
        stages["set_time"] = T() - s
        s = T()
        # What app_server.py's _ImageDelivery.stillRender does before it
        # renders: size the text for the image and apply the new time to the
        # view (older server code has neither)
        if hasattr(app, "size_text"):
            app.size_text(height)
        view.SMProxy.UpdateVTKObjects()
        web.StillRenderToBuffer(view.SMProxy, 0, quality)
        stages["render"] = T() - s
        total = T() - start
        s = T()
        readback.Modified()
        jpeg.Write()
        stages["encode"] = T() - s
        image_bytes = jpeg.GetResult().GetNumberOfTuples()
        sample = {
            "index": index,
            "time": t_value,
            "stages": stages,
            "total": total,
            "total_with_encode": total + stages["encode"],
            "image_bytes": image_bytes,
            "wall_start": wall_start,
            "wall_end": time.time(),
        }
        if read_detail:
            sample["read_detail"] = read_detail
            sample["filter_detail"] = filter_detail
        sample.update(resources.delta())
        sample["path"] = "request"
        return sample

    stream = {}

    def stream_setup():
        """Load the server's frame stream once per process; its _render is what gets timed."""
        if stream:
            return stream
        import asyncio

        try:
            import frames  # the server's frame stream (frames.py)
        except ImportError as exc:
            raise RuntimeError("the stream path needs server code that has frames.py") from exc

        class Encoded(bytes):
            """The JPEG, with how long its encode took on the worker thread"""

        real_encode = frames._encode

        def timed_encode(*args):
            begin = T()
            out = Encoded(real_encode(*args))
            out.encode_s = T() - begin
            return out

        frames._encode = timed_encode  # _render finds _encode in the module when it submits
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)  # _render wraps the encode's future for this loop
        stream.update(
            asyncio=asyncio,
            loop=loop,
            frames=frames,
            protocol=frames.FrameStream(app),
            state=frames._Stream(1, view, [width, height], list(range(len(times))), quality, 4, None),
        )
        return stream

    def stream_render(index):
        """FrameStream._render: returns the future of the JPEG, and how long the render took"""
        st = stream_setup()
        begin = T()
        _, future = st["protocol"]._render(st["state"], index, times[index])
        return future, T() - begin

    def stream_single(index):
        """One frame alone: render, then wait for its JPEG, as for the first frame of a stream"""
        st = stream_setup()
        wall_start = time.time()
        start = T()
        future, render_s = stream_render(index)
        s = T()
        encoded = st["loop"].run_until_complete(future)
        wait_s = T() - s
        sample = {
            "index": index,
            "time": times[index],
            "stages": {"render": render_s, "wait": wait_s, "encode": encoded.encode_s},
            "total": render_s,
            "total_with_encode": T() - start,
            "image_bytes": len(encoded),
            "wall_start": wall_start,
            "wall_end": time.time(),
            "path": "stream",
        }
        sample.update(resources.delta())
        return sample

    # --- frontend initial state (what the browser sends after load_model) ---
    frontend_detail = {}

    def call(label, fn, *args):
        s = T()
        result = fn(*args)
        frontend_detail[label] = frontend_detail.get(label, 0) + T() - s
        return result

    def vis(obj, state):
        call(f"visibility:{obj}", app.change_visibility, obj, state)

    def frontend_state():
        # Slices panel (the frontend always forces cme off)
        vis("cme", "off")
        vis("lat_slice", "on")
        vis("lon_slice", "on")
        vis("radial_slice", "off")
        # Features panel, in the frontend's order
        vis("lon_streamlines", "off")
        call("toggle_satellites", app.toggle_satellites, "off")
        vis("sat_fieldlines", "off")
        vis("color_bar", "on")
        try:
            call("toggle_inner_planets", app.toggle_inner_planets, "on")
        except KeyError:
            pass  # runs without HelioWeb planets
        vis("threshold", "off")
        vis("cme_contours", "off")
        # Colors panel defaults: pressure, its default colormap, range and opacity
        call("colorby", app.change_color_variable, "pressure")
        call("set_colormap", app.set_colormap, "pressure")
        call("set_range", app.set_range, "pressure", [0, 10])
        call("set_opacity", app.set_opacity, "pressure", [0.6, 1.0])
        call("snap_solar_plane", app.snap_solar_plane, "ecliptic")
        view.ViewSize = [width, height]

    def apply_setup(name):
        """Reset to the frontend's state, then add the setup's layers."""
        vis("radial_slice", "off")
        vis("lon_streamlines", "off")
        vis("sat_fieldlines", "off")
        vis("threshold", "off")
        vis("lat_slice", "on")
        vis("lon_slice", "on")
        if name == "floor":
            vis("lat_slice", "off")
            vis("lon_slice", "off")
        if name in ("+radial", "everything"):
            vis("radial_slice", "on")
        if name in ("+streamlines", "everything"):
            vis("lon_streamlines", "on")
        if name in ("+fieldlines", "everything"):
            vis("sat_fieldlines", "on")
        if name in ("+contour", "everything"):
            # The frontend's contour toggle with its defaults: pressure at 5
            vis("threshold", "on")
            call("set_threshold", app.set_threshold, "pressure", [5])

    t = T()
    frontend_state()
    apply_setup(config["setups"][0])
    startup["frontend_state"] = T() - t

    first_index = config["first_index"]
    if first_index is None:
        first_index = frontend_first_index(times, config.get("cme_times", []))
    first_index = min(max(first_index, 0), len(times) - 1)

    paths = config["paths"]
    if paths[0] == "stream":
        single = stream_single
    else:
        def single(index):
            return frame(index, visible_pipeline())
    if "stream" in paths:
        stream_setup()  # fail now, not at the first stream pass, if there is no frames.py
    first = single(first_index)
    startup["first_frame"] = first["total_with_encode"]
    time_to_first_frame = sum(startup.values())
    # With the launcher's spare process, pvpython, the imports and App() are
    # done before the user asks for a session
    time_to_first_frame_spare = sum(
        startup[k] for k in ("load_model", "frontend_state", "first_frame")
    )

    info = app.data.GetDataInformation()
    emit(
        "meta",
        process=process_label,
        paraview_version=servermanager.vtkSMProxyManager.GetParaViewSourceVersion(),
        python=sys.version.split()[0],
        view_backend=view_property(view, "BackEnd"),
        ray_tracing=view_property(view, "EnableRayTracing"),
        timesteps=len(times),
        frame_paths=paths,
        cells=info.GetNumberOfCells(),
        points=info.GetNumberOfPoints(),
        cpu_affinity=len(os.sched_getaffinity(0)),
    )
    emit(
        "startup",
        process=process_label,
        setup=config["setups"][0],
        cold=config["cold"],
        path=paths[0],
        stages=startup,
        time_to_first_frame=time_to_first_frame,
        time_to_first_frame_spare=time_to_first_frame_spare,
        frontend_detail=frontend_detail,
        first_frame=first,
        wall_end=time.time(),
    )

    # --- passes ---
    order = [(first_index + 1 + k) % len(times) for k in range(len(times) - 1)]
    selected = select_timesteps(config["timesteps"], len(times))
    if selected is not None:
        order = [i for i in order if i in selected]
    if not order:
        raise ValueError(f"--timesteps {config['timesteps']} selects no time step of this run "
                         f"(it has {len(times)}, and the first frame's, {first_index}, isn't played again)")

    def request_pass(labels):
        pipe = visible_pipeline()
        for count, index in enumerate(order):
            emit("frame", **frame(index, pipe), order=count, **labels)

    def stream_pass(labels):
        """What FrameStream._run does between frames, without the websocket: wait for an encode
        slot when MAX_ENCODING frames are waiting, render, let finished encodes through."""
        st = stream_setup()
        loop, asyncio_ = st["loop"], st["asyncio"]
        limit = st["frames"].MAX_ENCODING
        pending = []  # (sample, future of its JPEG), in render order

        def flush(wait):
            while pending and (wait or pending[0][1].done()):
                sample, future = pending.pop(0)
                encoded = loop.run_until_complete(future) if wait else future.result()
                sample["stages"]["encode"] = encoded.encode_s
                sample["image_bytes"] = len(encoded)
                emit("frame", **sample, **labels)

        for count, index in enumerate(order):
            wall_start = time.time()
            start = T()
            while len(pending) >= limit:
                loop.run_until_complete(pending[0][1])
                flush(False)
            wait_s = T() - start
            future, render_s = stream_render(index)
            sample = {
                "index": index,
                "time": times[index],
                "stages": {"render": render_s, "wait": wait_s},
                "total": wait_s + render_s,
                "total_with_encode": wait_s + render_s,  # the encode is not on the critical path
                "wall_start": wall_start,
                "wall_end": time.time(),
                "path": "stream",
                "order": count,
            }
            sample.update(resources.delta())
            pending.append((sample, future))
            loop.run_until_complete(asyncio_.sleep(0))
            flush(False)
        flush(True)

    def run_pass(setup, path, pass_kind, pass_number):
        labels = dict(process=process_label, setup=setup, pass_kind=pass_kind, pass_number=pass_number)
        begin = T()
        (stream_pass if path == "stream" else request_pass)(labels)
        emit("pass", path=path, frames=len(order), seconds=T() - begin, **labels)

    current = config["setups"][0]
    for i, setup in enumerate(config["setups"]):
        if setup != current:
            # Control-change latency: apply the layers and render the same timestep
            index = order[-1] if order else first_index
            s = T()
            apply_setup(setup)
            applied = T() - s
            sample = single(index)
            emit(
                "switch",
                process=process_label,
                from_setup=current,
                to_setup=setup,
                index=index,
                apply_s=applied,
                seconds=applied + sample["total_with_encode"],
                frame=sample,
            )
            current = setup
        passes = list(config["passes"])
        if i > 0:
            # Later setups in this process read from a warm cache already
            passes = [p for p in passes if p == "warm"]
        for path_index, path in enumerate(paths):
            # A second path in the same process finds the files cached already
            kinds = passes if path_index == 0 else [p for p in passes if p == "warm"]
            for number, pass_kind in enumerate(kinds):
                run_pass(setup, path, pass_kind, number)

    emit("done", process=process_label, seconds=T() - _SCRIPT_START)


def view_property(view, name):
    try:
        value = view.GetPropertyValue(name)
    except (AttributeError, RuntimeError):
        return None
    return value if isinstance(value, (str, int, float, type(None))) else str(value)


def select_timesteps(spec, count):
    """The timestep indices to play for --timesteps, or None for all of them: "all", a count
    spread evenly over the run, or start:stop:step (run_server_bench.py checks the syntax)."""
    if spec == "all":
        return None
    if ":" not in spec:
        n = int(spec)
        if n >= count:
            return None
        return {round(i * (count - 1) / max(n - 1, 1)) for i in range(n)}
    start, stop, *step = spec.split(":")
    return set(range(int(start or 0), int(stop) if stop else count, int(step[0]) if step and step[0] else 1))


def frontend_first_index(times, cme_times):
    """The frontend's default first timestep (getTimeTicks in visualizer.container.ts): two after
    the first time step past the first CME start, or the middle without CME times. Where that
    code finds no such time step, indexOf gives -1, so it lands on 1."""
    ticks = [round(t) for t in times]
    if not cme_times:
        return len(ticks) // 2 or 16
    starts = [c for c in cme_times if c > ticks[0]]
    above = [t for t in ticks if starts and t > starts[0]]
    return ticks.index(above[0]) + 2 if above else 1


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # report, then fail the process
        import traceback

        emit("error", message=repr(exc), traceback=traceback.format_exc())
        sys.exit(1)
