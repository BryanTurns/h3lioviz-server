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

    sys.path.insert(0, config.get("server_dir", "/pvw/server"))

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

    pipeline = visible_pipeline()
    first = frame(first_index, pipeline)
    startup["first_frame"] = first["total_with_encode"]
    time_to_first_frame = sum(startup.values())
    # With the launcher's spare process, pvpython, the imports and App() are
    # done before the user asks for a session
    time_to_first_frame_spare = sum(
        startup[k] for k in ("load_model", "frontend_state", "first_frame")
    )

    info = pipeline[0][-1].GetDataInformation()
    emit(
        "meta",
        process=process_label,
        paraview_version=servermanager.vtkSMProxyManager.GetParaViewSourceVersion(),
        python=sys.version.split()[0],
        view_backend=view_property(view, "BackEnd"),
        ray_tracing=view_property(view, "EnableRayTracing"),
        timesteps=len(times),
        cells=info.GetNumberOfCells(),
        points=info.GetNumberOfPoints(),
        cpu_affinity=len(os.sched_getaffinity(0)),
    )
    emit(
        "startup",
        process=process_label,
        setup=config["setups"][0],
        cold=config["cold"],
        stages=startup,
        time_to_first_frame=time_to_first_frame,
        time_to_first_frame_spare=time_to_first_frame_spare,
        frontend_detail=frontend_detail,
        first_frame=first,
        wall_end=time.time(),
    )

    # --- passes ---
    order = [(first_index + 1 + k) % len(times) for k in range(len(times) - 1)]
    selected = set(config["timesteps"]) if config["timesteps"] is not None else None
    if selected is not None:
        order = [i for i in order if i in selected]

    def run_pass(setup, pass_kind, pass_number):
        pipe = visible_pipeline()
        for count, index in enumerate(order):
            sample = frame(index, pipe)
            sample.update(
                process=process_label,
                setup=setup,
                pass_kind=pass_kind,
                pass_number=pass_number,
                order=count,
            )
            emit("frame", **sample)

    current = config["setups"][0]
    for i, setup in enumerate(config["setups"]):
        if setup != current:
            # Control-change latency: apply the layers and render the same timestep
            index = order[-1] if order else first_index
            s = T()
            apply_setup(setup)
            applied = T() - s
            sample = frame(index, visible_pipeline())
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
        for number, pass_kind in enumerate(passes):
            run_pass(setup, pass_kind, number)

    emit("done", process=process_label, seconds=T() - _SCRIPT_START)


def view_property(view, name):
    try:
        value = view.GetPropertyValue(name)
    except (AttributeError, RuntimeError):
        return None
    return value if isinstance(value, (str, int, float, type(None))) else str(value)


def frontend_first_index(times, cme_times):
    """The frontend's default first timestep (visualizer.container.ts getTimeTicks)."""
    ticks = [round(t) for t in times]
    if not cme_times:
        return len(ticks) // 2 or 16
    starts = [c for c in cme_times if c > ticks[0]]
    if not starts:
        return 16
    above = [t for t in ticks if t > starts[0]]
    if not above:
        return 16
    return ticks.index(above[0]) + 2


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # report, then fail the process
        import traceback

        emit("error", message=repr(exc), traceback=traceback.format_exc())
        sys.exit(1)
