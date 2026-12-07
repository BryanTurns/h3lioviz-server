"""End-to-end check of the frame stream (pvw/server/frames.py).

Start the server (pvpython --venv /opt/pv-venv pvw/server/app_server.py --port 9010 --dir DATA)
with run 58463 in DATA, then: python tests/check_frame_stream.py [ws://localhost:9010/ws]
Needs aiohttp.
"""
import asyncio, hashlib, json, sys, time
import aiohttp

URL = sys.argv[1] if len(sys.argv) > 1 else "ws://localhost:9010/ws"
ACK_DELAY = 0.3  # emulated round trip for acks


class Client:
    def __init__(self, ws):
        self.ws, self.n, self.pending, self.events = ws, 0, {}, asyncio.Queue()
        self.attachments, self.next_key = {}, None

    async def reader(self):
        async for msg in self.ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                self.attachments[self.next_key] = msg.data
                continue
            m = json.loads(msg.data)
            if m.get("method") == "wslink.binary.attachment":
                self.next_key = m["args"][0]
                continue
            mid = m.get("id", "")
            if mid.startswith("publish:"):
                topic = mid.split(":")[1]
                data = m["result"]
                if isinstance(data, dict) and isinstance(data.get("image"), str):
                    data["image"] = self.attachments.pop(data["image"], None)
                await self.events.put((topic, data, time.time()))
            elif mid in self.pending:
                self.pending.pop(mid).set_result(m)

    async def call(self, method, *args, system=False):
        self.n += 1
        mid = f"{'system' if system else 'rpc'}:c0:{self.n}"
        fut = asyncio.get_event_loop().create_future()
        self.pending[mid] = fut
        await self.ws.send_str(json.dumps({"wslink": "1.0", "id": mid, "method": method, "args": list(args), "kwargs": {}}))
        m = await fut
        if "error" in m:
            raise RuntimeError(json.dumps(m["error"])[:2000])
        return m["result"]

    def drain(self):
        while not self.events.empty():
            self.events.get_nowait()

    async def frame_events(self, timeout=60):
        while True:
            topic, data, t = await asyncio.wait_for(self.events.get(), timeout)
            if topic == "pv.h3lioviz.frames":
                yield data, t


async def main():
    async with aiohttp.ClientSession() as s:
        for _ in range(120):
            try:
                ws = await s.ws_connect(URL, max_msg_size=0)
                break
            except Exception:
                await asyncio.sleep(1)
        c = Client(ws)
        asyncio.ensure_future(c.reader())
        await c.call("wslink.hello", {"secret": "wslink-secret"}, system=True)
        t = time.time(); await c.call("pv.h3lioviz.load_model", "58463"); print(f"load_model {time.time()-t:.1f}s")
        times = await c.call("pv.time.values"); print("time steps", len(times))

        print("== 1: credits and frame contents (window 3, ack delayed", ACK_DELAY, "s)")
        r = await c.call("pv.h3lioviz.frames.start", {"view": "-1", "size": [800, 600], "start": 0, "count": 8, "window": 3, "quality": 90})
        print("start ->", r)
        sid, got, hashes, unacked, max_unacked, t0 = r["stream"], [], set(), 0, 0, time.time()
        async def ack_later():
            await asyncio.sleep(ACK_DELAY); await c.call("pv.h3lioviz.frames.ack", sid, 1)
        acks = []
        async for d, t in c.frame_events():
            if d["type"] == "end":
                print("end", d); break
            unacked += 1
            img = d["image"]
            assert img[:2] == b"\xff\xd8", "not a JPEG"
            hashes.add(hashlib.sha1(img).hexdigest())
            got.append(d["index"])
            print(f"  frame idx={d['index']} bytes={len(img)} size={d['size']} work={d['workTime']}ms at {t-t0:.2f}s")
            acks.append(asyncio.ensure_future(ack_later()))
            unacked_now = len([a for a in acks if not a.done()])
            max_unacked = max(max_unacked, unacked_now)
        await asyncio.gather(*acks)
        assert got == r["indices"], (got, r["indices"])
        assert len(hashes) == len(got), "frames should differ"
        assert max_unacked <= 3, max_unacked
        print("  ok: indices", got, "distinct", len(hashes), "max unacked", max_unacked)

        async def expect_end(reason, trigger, window=8):
            r = await c.call("pv.h3lioviz.frames.start", {"view": "-1", "size": [640, 480], "start": 0, "window": window})
            sid, n = r["stream"], 0
            async for d, t in c.frame_events():
                if d["stream"] != sid:
                    continue
                if d["type"] == "frame":
                    n += 1
                    if n == 2:
                        await trigger(sid)
                else:
                    print(f"  {reason}: end {d} after {n} frames")
                    assert d["reason"] == reason, d
                    return

        print("== 2: invalidation and stop")
        await expect_end("changed", lambda sid: c.call("pv.h3lioviz.colorby", "density"))
        await expect_end("changed", lambda sid: c.call("pv.time.index.set", 3))
        await expect_end("changed", lambda sid: c.call("viewport.mouse.interaction", {"view": "-1", "action": "down", "x": 0.5, "y": 0.5, "buttonLeft": True, "buttonMiddle": False, "buttonRight": False, "shiftKey": False, "ctrlKey": False, "altKey": False, "metaKey": False}))
        await c.call("viewport.mouse.interaction", {"view": "-1", "action": "up", "x": 0.5, "y": 0.5, "buttonLeft": False, "buttonMiddle": False, "buttonRight": False, "shiftKey": False, "ctrlKey": False, "altKey": False, "metaKey": False})
        await expect_end("stopped", lambda sid: c.call("pv.h3lioviz.frames.stop", sid))
        await expect_end("replaced", lambda sid: c.call("pv.h3lioviz.frames.start", {"view": "-1", "size": [640, 480], "start": 0, "count": 1}))
        # drain the replacing stream
        async for d, t in c.frame_events():
            if d["type"] == "end":
                print("  replacing stream:", d); break

        print("== 2b: the view goes back to the frame shown; ParaView's pushes wait for the stream")
        await c.call("viewport.image.push.observer.add", "-1")
        await asyncio.sleep(2)
        c.drain()

        async def run_until_frames(start, n):
            r = await c.call("pv.h3lioviz.frames.start", {"view": "-1", "size": [640, 480], "start": start, "window": 8})
            got, pushes = 0, 0
            while got < n:
                topic, d, t = await asyncio.wait_for(c.events.get(), 60)
                if topic == "pv.h3lioviz.frames" and d.get("stream") == r["stream"] and d["type"] == "frame":
                    got += 1
                elif topic == "viewport.image.push.subscription" and d.get("image"):
                    pushes += 1
            return r["stream"], pushes

        async def until_end(sid, seconds=30):
            pushes = 0
            deadline = time.time() + seconds
            while time.time() < deadline:
                topic, d, t = await asyncio.wait_for(c.events.get(), seconds)
                if topic == "pv.h3lioviz.frames" and d.get("stream") == sid and d["type"] == "end":
                    return d, pushes
                if topic == "viewport.image.push.subscription" and d.get("image"):
                    pushes += 1
            raise AssertionError("no end")

        sid, pushes = await run_until_frames(10, 3)
        # the client shows time step 11; a still image asked for now is held back
        await c.call("pv.h3lioviz.frames.ack", sid, 0, 11)
        await c.call("viewport.image.push", {"view": "-1", "size": [640, 480]})
        await asyncio.sleep(1.5)
        held = 0
        while not c.events.empty():
            topic, d, t = c.events.get_nowait()
            if topic == "viewport.image.push.subscription" and d.get("image"):
                held += 1
        await c.call("pv.h3lioviz.colorby", "velocity")
        end, _ = await until_end(sid)
        index = await c.call("pv.time.index.get")
        print(f"  pushes during stream {pushes + held}; end {end}; view at index {index}")
        assert pushes + held == 0, "ParaView pushed an image while the stream ran"
        assert end["reason"] == "changed" and end.get("index") == 11, end
        assert index == 11, index

        # a change of time is not undone
        sid, _ = await run_until_frames(30, 2)
        await c.call("pv.time.index.set", 60)
        end, _ = await until_end(sid)
        index = await c.call("pv.time.index.get")
        print(f"  seek: end {end}; view at index {index}")
        assert end["reason"] == "changed" and "index" not in end, end
        assert index == 60, index

        print("== 3: errors")
        for bad in ({"size": [5, 5], "start": 0}, {"size": [640, 480], "start": len(times)}, {"size": [640, 480], "start": 0, "window": 0}, {"size": [640, 480], "start": 0, "step": 0}):
            try:
                await c.call("pv.h3lioviz.frames.start", bad); print("  NO ERROR for", bad)
            except RuntimeError as e:
                print("  rejected", bad, "->", json.loads(str(e))["data"]["exception"][:80])

        print("== 4: backwards, step 2")
        r = await c.call("pv.h3lioviz.frames.start", {"size": [640, 480], "start": 6, "step": -2, "window": 8})
        print("  indices", r["indices"])
        async for d, t in c.frame_events():
            if d["type"] == "end":
                print("  ", d); break

        print("== 5: normal image push still works")
        await c.call("pv.time.index.set", 0)
        await c.call("viewport.image.push.observer.add", "-1")
        await c.call("viewport.image.push", {"view": "-1", "size": [700, 500]})
        while True:
            topic, data, t = await asyncio.wait_for(c.events.get(), 30)
            if topic == "viewport.image.push.subscription" and data.get("image"):
                print("  pushed image", len(data["image"]), data["size"], data["stale"]); break
        print("ALL DONE")


asyncio.run(main())
