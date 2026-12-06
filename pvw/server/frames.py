import asyncio
import itertools
import time
import traceback

import paraview.simple as pvs
from paraview.web import protocols as pv_protocols
from wslink import register as exportRpc

TOPIC = "pv.h3lioviz.frames"
# Frames the client may hold unacknowledged: bounds the server's and the
# client's memory whatever window the client asks for
MAX_WINDOW = 64
MAX_SIDE = 8192
# How often to ask ParaView whether a frame's image is encoded, and how long
# to wait for one before ending the stream
ENCODE_POLL = 0.005
ENCODE_TIMEOUT = 10.0


class _Stream:
    def __init__(self, stream_id, view, size, indices, quality, window):
        self.id = stream_id
        self.view = view
        self.size = size
        self.indices = indices
        self.quality = quality
        self.credits = window
        self.wake = asyncio.Event()
        self.stopped = False
        self.task = None


class FrameStream(pv_protocols.ParaViewWebProtocol):
    """
    Renders a run of time steps ahead of the client and publishes each
    frame on TOPIC, so the server keeps rendering while earlier frames are
    still on their way to a distant client.

    Flow control is by credits: the stream starts with `window` of them,
    each frame sent spends one, and the client returns them with
    pv.h3lioviz.frames.ack as it uses frames. One stream runs at a time.

    Messages on TOPIC:
      {"type": "frame", "stream", "index", "time", "image" (JPEG attachment),
       "format": "jpeg", "size", "workTime" (ms)}
      {"type": "end", "stream", "reason", "message"?}, reason being "done",
      "stopped" (frames.stop), "replaced" (another frames.start), "changed"
      (something changed what the frames show: frames already received for
      the stream are stale) or "error".
    A frame of a stream can arrive after the stream's end; the client drops
    it.

    The stream moves the view's time. Once a stream ends, the view is at the
    time of the stream's last frame, whatever the client shows; the client
    sets the time it shows (pv.time.index.set) before it asks for images
    again.
    """

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._ids = itertools.count(1)
        self._stream = None
        self._observing = False

    @exportRpc("pv.h3lioviz.frames.start")
    def start(self, options):
        """
        Start streaming frames, ending any stream already running.

        options : dict
            view : str
                View id, as for viewport.image.push ("-1" for the active view)
            size : [int, int]
                Image width and height in pixels
            start : int
                Index of the first time step
            count : int, optional
                Number of frames; by default up to the last time step
            step : int, optional
                Time steps from one frame to the next, default 1 (negative
                plays backwards)
            window : int, optional
                Frames that may be sent before the first ack, default 4
            quality : int, optional
                JPEG quality, 1 to 100, default 100 (as viewport.image.push)

        Returns {"stream": id, "indices": [time step index of each frame]}
        """
        times = list(pvs.GetAnimationScene().TimeKeeper.TimestepValues)
        if not times:
            raise ValueError("No run is loaded")
        size = options.get("size")
        if not (
            isinstance(size, list)
            and len(size) == 2
            and all(_is_int(s) and 10 < s <= MAX_SIDE for s in size)
        ):
            raise ValueError(f"size must be [width, height], each 11 to {MAX_SIDE}")
        start = options.get("start")
        if not (_is_int(start) and 0 <= start < len(times)):
            raise ValueError(f"start must be a time step index, 0 to {len(times) - 1}")
        step = options.get("step", 1)
        if not _is_int(step) or step == 0:
            raise ValueError("step must be a nonzero integer")
        indices = list(range(start, len(times) if step > 0 else -1, step))
        count = options.get("count")
        if count is not None:
            if not (_is_int(count) and count > 0):
                raise ValueError("count must be a positive integer")
            indices = indices[:count]
        window = options.get("window", 4)
        if not (_is_int(window) and 1 <= window <= MAX_WINDOW):
            raise ValueError(f"window must be 1 to {MAX_WINDOW}")
        quality = options.get("quality", 100)
        if not (_is_int(quality) and 1 <= quality <= 100):
            raise ValueError("quality must be 1 to 100")
        view = self.getView(str(options.get("view", "-1")))

        self._observe_changes()
        self._end("replaced")
        stream = _Stream(next(self._ids), view, size, indices, quality, window)
        self._stream = stream
        stream.task = asyncio.ensure_future(self._run(stream))
        return {"stream": stream.id, "indices": indices}

    @exportRpc("pv.h3lioviz.frames.ack")
    def ack(self, stream_id, count=1):
        """Give the stream back count credits, one per frame the client has
        used. An ack for a stream that has ended is ignored."""
        if not (_is_int(count) and count > 0):
            raise ValueError("count must be a positive integer")
        stream = self._stream
        if stream is None or stream.id != stream_id:
            return
        stream.credits = min(stream.credits + count, MAX_WINDOW)
        stream.wake.set()

    @exportRpc("pv.h3lioviz.frames.stop")
    def stop(self, stream_id=None):
        """End the stream (the running one if stream_id is None)"""
        if self._stream is not None and stream_id in (None, self._stream.id):
            self._end("stopped")

    def changed(self):
        """Something changed what the frames show: end the stream, whose
        frames from here on would mix the old picture with the new"""
        self._end("changed")

    def onClose(self, client_id):
        self._end("stopped")

    def _observe_changes(self):
        # ParaView's RPCs that change the view (mouse, camera, time, size)
        # fire these on the web application. The app's own RPCs fire
        # nothing, so the app calls changed() itself.
        if self._observing:
            return
        self._observing = True
        application = self.getApplication()
        for event in ("UpdateEvent", "StartInteractionEvent"):
            application.AddObserver(event, lambda *args: self.changed())

    def _end(self, reason, message=None):
        stream = self._stream
        if stream is None:
            return
        self._stream = None
        stream.stopped = True
        stream.wake.set()
        reply = {"type": "end", "stream": stream.id, "reason": reason}
        if message:
            reply["message"] = message
        self.publish(TOPIC, reply)

    async def _run(self, stream):
        sending = None
        try:
            times = list(pvs.GetAnimationScene().TimeKeeper.TimestepValues)
            for index in stream.indices:
                while stream.credits <= 0 and not stream.stopped:
                    stream.wake.clear()
                    await stream.wake.wait()
                if stream.stopped:
                    return
                frame = await self._render(stream, index, times[index])
                if frame is None:
                    return
                stream.credits -= 1
                # wslink matches attachments to a message by searching it for
                # their keys, and "wslink_bin1" is found in "wslink_bin12", so
                # every attachment waiting to be sent can go out again with
                # another frame. Sending one frame at a time keeps a single
                # frame attachment waiting, and gives the loop the socket's
                # back pressure; the next frame renders while one is sent.
                if sending is not None:
                    await sending
                if stream.stopped:
                    return
                frame["image"] = self.addAttachment(frame["image"])
                sending = asyncio.ensure_future(self._send(frame))
            if sending is not None:
                await sending
            if self._stream is stream:
                self._end("done")
        except Exception as e:
            traceback.print_exc()
            if self._stream is stream:
                self._end("error", repr(e))

    async def _render(self, stream, index, time_value):
        """Render one time step; returns the frame, or None if the stream
        ended while its image was being encoded"""
        begin = time.time()
        view = stream.view
        scene = pvs.GetAnimationScene()
        # Fires the app's time observer, which moves the time stamp, the
        # satellites and the Earth
        scene.TimeKeeper.Time = time_value
        # Apply the time to the view now (see _ImageDelivery.stillRender)
        view.SMProxy.UpdateVTKObjects()
        if list(view.ViewSize) != stream.size:
            view.ViewSize = stream.size
        self.app.size_text(stream.size[1])

        application = self.getApplication()
        application.InvalidateCache(view.SMProxy)
        image = application.StillRenderToBuffer(view.SMProxy, 0, stream.quality)
        # ParaView encodes images on its own threads, and until this frame is
        # encoded it returns the previous image and reports it stale. Asking
        # again with the returned image's time returns nothing until the
        # newer image is ready.
        mtime = application.GetLastStillRenderToMTime()
        deadline = time.time() + ENCODE_TIMEOUT
        while image is None or application.GetHasImagesBeingProcessed(view.SMProxy):
            await asyncio.sleep(ENCODE_POLL)
            if stream.stopped:
                return None
            if time.time() > deadline:
                raise TimeoutError(f"Time step {index} was not encoded in {ENCODE_TIMEOUT} s")
            image = application.StillRenderToBuffer(view.SMProxy, mtime, stream.quality)
        return {
            "type": "frame",
            "stream": stream.id,
            "index": index,
            "time": float(time_value),
            "image": memoryview(image).tobytes(),
            "format": "jpeg",
            "size": list(application.GetLastStillRenderImageSize()),
            "workTime": round((time.time() - begin) * 1000),
        }

    async def _send(self, frame):
        # LinkProtocol.publish is wslink's WslinkHandler.publish (wslink 1.x),
        # which only schedules the send; await the handler's send instead.
        # The client takes the topic from the "publish:<topic>:<n>" id.
        handler = self.publish.__self__
        await handler.sendWrappedMessage(f"publish:{TOPIC}:0", frame)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)
