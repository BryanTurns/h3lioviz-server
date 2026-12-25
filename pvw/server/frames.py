import asyncio
import collections
import concurrent.futures
import io
import itertools
import time
import traceback

import paraview.simple as pvs
from paraview.web import protocols as pv_protocols
from PIL import Image, ImageFile
from vtkmodules.vtkRenderingCore import vtkWindowToImageFilter
from wslink import register as exportRpc

TOPIC = "pv.h3lioviz.frames"
# Frames the client may hold unacknowledged: bounds the server's and the
# client's memory whatever window the client asks for
MAX_WINDOW = 64
JPEG_QUALITY = 90
# Frames rendered but not yet encoded. Each holds its raw pixels, about
# 6 MB at 1920 by 1080.
MAX_ENCODING = 3
# How long a frame's send may hold up the next render. A frame larger than
# aiohttp's write buffer waits for the socket to drain before its message
# goes out, and a render blocks the loop that drains it, so without this
# wait the message reaches the client only after the next render.
SEND_WAIT = 0.05
# Pillow encodes outside Python's lock, but asks for the lock again between
# output chunks of MAXBLOCK bytes, and a render holds the lock until it
# ends. One chunk large enough for any frame lets an encode run through a
# render. Only the bytes written are touched.
ImageFile.MAXBLOCK = max(ImageFile.MAXBLOCK, 16 * 1024 * 1024)
_encoder = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="frame-encode"
)


class _Stream:
    def __init__(self, stream_id, view, size, start, window):
        self.id = stream_id
        # The index of the time step the client shows, from its acks
        self.shown = start - 1
        # The time the stream last set the view to
        self.rendered_time = None
        self.view = view
        self.size = size
        self.start = start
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
      {"type": "frame", "stream", "index", "image" (JPEG attachment),
       "workTime" (ms to render, without encoding)}
      {"type": "end", "stream", "reason", "message"?, "index"?}, reason being "done",
      "stopped" (frames.stop), "replaced" (another frames.start), "changed"
      (something changed what the frames show: frames already received for
      the stream are stale) or "error".
    A frame of a stream can arrive after the stream's end; the client drops
    it.

    The stream owns the view while it runs: it moves the view's time ahead
    of the client, and ParaView's own image pushes are held back (see
    _ImageDelivery in app_server.py), since they would show those later time
    steps. When a change ends the stream, the view goes back to the time
    step the client last said it shows (the "index" of the end message),
    before ParaView renders the change. Otherwise, once a stream ends, the
    view is at the time of the stream's last frame; the client sets the time
    it shows (pv.time.index.set) before it asks for images again.
    """

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._ids = itertools.count(1)
        self._stream = None
        self._observing = False

    @property
    def active(self):
        """Whether a stream is running"""
        return self._stream is not None

    @exportRpc("pv.h3lioviz.frames.start")
    def start(self, options):
        """
        Start streaming frames, ending any stream already running.

        options : dict
            size : [int, int]
                Image width and height in pixels
            start : int
                Index of the first time step, the one after the time step the
                client shows. The stream runs to the last time step.
            window : int
                Frames that may be sent before the first ack

        Returns {"stream": id}
        """
        start = options["start"]
        if not 0 < start < len(pvs.GetAnimationScene().TimeKeeper.TimestepValues):
            raise ValueError(f"No time step to start from at index {start}")
        window = min(options["window"], MAX_WINDOW)

        self._observe_changes()
        self._end("replaced")
        stream = _Stream(
            next(self._ids), self.getView("-1"), options["size"], start, window
        )
        self._stream = stream
        stream.task = asyncio.ensure_future(self._run(stream))
        return {"stream": stream.id}

    @exportRpc("pv.h3lioviz.frames.ack")
    def ack(self, stream_id, count, shown):
        """Give the stream back count credits (0 or more), one per frame the
        client has used, and say which time step index the client shows. An
        ack for a stream that has ended is ignored."""
        stream = self._stream
        if stream is None or stream.id != stream_id:
            return
        stream.shown = shown
        stream.credits = min(stream.credits + count, MAX_WINDOW)
        stream.wake.set()

    @exportRpc("pv.h3lioviz.frames.stop")
    def stop(self, stream_id):
        """End the stream"""
        if self._stream is not None and self._stream.id == stream_id:
            self._end("stopped")

    def changed(self):
        """Something changed what the frames show: end the stream, whose
        frames from here on would mix the old picture with the new, and put
        the view back on the time step the client shows"""
        stream = self._stream
        if stream is None:
            return
        index = None
        time_keeper = pvs.GetAnimationScene().TimeKeeper
        # A change of time (pv.time.index.set) is not undone: the view is
        # only put back if it is still at the time the stream set
        if time_keeper.Time == stream.rendered_time:
            time_keeper.Time = time_keeper.TimestepValues[stream.shown]
            stream.view.SMProxy.UpdateVTKObjects()
            index = stream.shown
        self._end("changed", index=index)

    def onClose(self, client_id):
        self._end("stopped")

    def _observe_changes(self):
        # ParaView's RPCs that change the view (mouse, camera, time, size)
        # fire these on the web application. The app's own RPCs fire
        # nothing, so the app calls changed() itself.
        if self._observing:
            return
        self._observing = True
        # A higher priority than ParaView's image delivery, so the stream has
        # ended and the view's time is back before ParaView renders
        application = self.getApplication()
        for event in ("UpdateEvent", "StartInteractionEvent"):
            application.AddObserver(event, lambda *args: self.changed(), 1.0)

    def _end(self, reason, message=None, index=None):
        stream = self._stream
        if stream is None:
            return
        self._stream = None
        stream.stopped = True
        stream.wake.set()
        reply = {"type": "end", "stream": stream.id, "reason": reason}
        if message:
            reply["message"] = message
        if index is not None:
            reply["index"] = index
        self.publish(TOPIC, reply)

    async def _run(self, stream):
        # The frames being encoded, in order: (frame without its image,
        # future of the JPEG bytes)
        encoding = collections.deque()
        sending = None
        try:
            times = list(pvs.GetAnimationScene().TimeKeeper.TimestepValues)
            for index in range(stream.start, len(times)):
                while stream.credits <= 0 and not stream.stopped:
                    # Cleared before the send, which can let an ack or a stop in
                    stream.wake.clear()
                    sending = await self._send_encoded(stream, encoding, sending, False)
                    # Wake for an ack or a stop, or for the next frame to send:
                    # once the send under way ends, or else once it is encoded
                    waits = [asyncio.ensure_future(stream.wake.wait())]
                    if encoding:
                        busy = sending is not None and not sending.done()
                        waits.append(sending if busy else encoding[0][1])
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                    waits[0].cancel()
                if stream.stopped:
                    return
                while len(encoding) >= MAX_ENCODING:
                    sending = await self._send_encoded(
                        stream, encoding, sending, True, 1
                    )
                    if stream.stopped:
                        return
                stream.credits -= 1
                encoding.append(self._render(stream, index, times[index]))
                # Let acks, stops and sends through between renders
                await asyncio.sleep(0)
                sending = await self._send_encoded(stream, encoding, sending, False)
                if stream.stopped:
                    return
            sending = await self._send_encoded(stream, encoding, sending, True)
            if sending is not None:
                await sending
            if self._stream is stream:
                self._end("done")
        except Exception as e:
            traceback.print_exc()
            if self._stream is stream:
                self._end("error", repr(e))

    async def _send_encoded(self, stream, encoding, sending, wait, limit=None):
        """
        Send the encoded frames at the head of encoding, in order. With wait,
        wait for them to be encoded (at most limit of them); without, send
        only those already encoded, while no send is under way. Returns the
        last send's task.

        wslink matches attachments to a message by searching it for their
        keys, and "wslink_bin1" is found in "wslink_bin12", so every
        attachment waiting to be sent can go out again with another frame.
        Sending one frame at a time keeps a single frame attachment waiting,
        and gives the loop the socket's back pressure.
        """
        sent = 0
        while encoding and (limit is None or sent < limit):
            frame, image = encoding[0]
            if not wait and not (image.done() and (sending is None or sending.done())):
                break
            frame["image"] = await image
            encoding.popleft()
            if sending is not None:
                await sending
            if stream.stopped:
                return None
            frame["image"] = self.addAttachment(frame["image"])
            sending = asyncio.ensure_future(self._send(frame))
            sent += 1
            await asyncio.wait([sending], timeout=SEND_WAIT)
        return sending

    def _render(self, stream, index, time_value):
        """Render one time step, and start encoding its image on a worker
        thread. Returns the frame without its image, and the future of the
        image's JPEG bytes."""
        begin = time.time()
        view = stream.view
        scene = pvs.GetAnimationScene()
        # Fires the app's time observer, which moves the time stamp, the
        # satellites and the Earth
        scene.TimeKeeper.Time = time_value
        stream.rendered_time = scene.TimeKeeper.Time
        # Apply the time to the view now (see _ImageDelivery.stillRender)
        view.SMProxy.UpdateVTKObjects()
        # As ParaView does, keep the view's size when a side is 10 pixels or
        # less (a hidden view asks for 0 by 0)
        if min(stream.size) > 10:
            view.ViewSize = stream.size
            self.app.size_text(stream.size[1])
        view.StillRender()

        capture = vtkWindowToImageFilter()
        capture.SetInput(view.GetRenderWindow())
        capture.ReadFrontBufferOff()
        capture.ShouldRerenderOff()
        capture.Update()
        image = capture.GetOutput()
        width, height, _ = image.GetDimensions()
        pixels = image.GetPointData().GetScalars()
        # A copy: the capture's pixels go with the filter
        pixels = memoryview(pixels).tobytes()
        frame = {
            "type": "frame",
            "stream": stream.id,
            "index": index,
            "workTime": round((time.time() - begin) * 1000),
        }
        future = _encoder.submit(_encode, pixels, width, height)
        return frame, asyncio.wrap_future(future)

    async def _send(self, frame):
        # LinkProtocol.publish is wslink's WslinkHandler.publish (wslink 1.x),
        # which only schedules the send; await the handler's send instead.
        # The client takes the topic from the "publish:<topic>:<n>" id.
        handler = self.publish.__self__
        await handler.sendWrappedMessage(f"publish:{TOPIC}:0", frame)


def _encode(pixels, width, height):
    # VTK's rows go bottom to top: the raw decoder's negative orientation
    # flips them as it reads
    image = Image.frombuffer("RGB", (width, height), pixels, "raw", "RGB", 0, -1)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=JPEG_QUALITY)
    return out.getvalue()
