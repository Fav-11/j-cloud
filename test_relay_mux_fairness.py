"""test_relay_mux_fairness.py — one relay session must not serialise streams.

The 2026-12-11 laptop log (RELAY_MUX_FAIRNESS_DESIGN.md §1) shows the same
260-byte poll response taking 17 ms median with no bulk transfer and 784 ms
median during one. The cause was a session-wide send lock held across
``writer.drain()`` (relay_client.py:1118-1133), taken once per 60 KB chunk.

These tests exercise the replacement contract at the seam the laptop owns:
``MuxSendScheduler``. The link is a deterministic fake — no sockets, no TLS,
no real time — so the assertions are about ordering and bounded queueing
rather than wall-clock seconds.

Run with:

    python -m unittest test_relay_mux_fairness -v
"""

import asyncio
import struct
import time
import unittest

from relay_client import (
    MUX_ABORT,
    MUX_DATA,
    MUX_HALF_CLOSE,
    MuxSendScheduler,
)


def _jcr(msg_type, payload):
    """Build one JCR1 frame, exactly as the laptop writes it."""

    return (
        b"JCR1"
        + bytes([1, msg_type])
        + b"\x00\x00"
        + struct.pack(">I", len(payload))
        + payload
    )


def _decode(frames):
    """Split JCR1 frames into (msg_type, mux_type, stream_id, payload)."""

    decoded = []

    for frame in frames:
        assert frame[:4] == b"JCR1", "bad magic in test frame"

        msg_type = frame[5]
        (payload_len,) = struct.unpack(">I", frame[8:12])
        payload = frame[12:12 + payload_len]

        mux_type = payload[0]
        (stream_id,) = struct.unpack(">I", payload[1:5])
        (length,) = struct.unpack(">H", payload[5:7])

        decoded.append((msg_type, mux_type, stream_id, payload[7:7 + length]))

    return decoded


class _FakeLink:
    """A deterministic stand-in for the relay socket's write side.

    ``write`` appends to a buffer; ``drain`` models one slot of wire time by
    releasing ``slot_bytes`` and yielding once. The scheduler must never
    depend on real time for correctness, so a slot is an event-loop turn.
    """

    def __init__(self, slot_bytes=16 * 1024):
        self.slot_bytes = slot_bytes
        self.buffered = 0
        self.bytes_written = 0
        self.frames = []
        self.max_buffered = 0
        self.drains = 0
        self.ticks = 0

    def write(self, data):
        self.frames.append(bytes(data))
        self.bytes_written += len(data)
        self.buffered += len(data)
        self.max_buffered = max(self.max_buffered, self.buffered)

    async def drain(self):
        self.drains += 1

        while self.buffered > 0:
            self.buffered = max(0, self.buffered - self.slot_bytes)
            self.ticks += 1
            await asyncio.sleep(0)

    def buffered_bytes(self):
        return self.buffered


class _StalledLink:
    """A link whose socket stops accepting bytes: ``drain`` never returns.

    This is the field condition behind
    RELAY_CONTROL_STARVATION_RESIDUAL_FINDINGS.md (a parked, not slow,
    drain), so it is the only fake that can distinguish "the writer is
    latency-bound" from "the writer is stuck".
    """

    def __init__(self):
        self.buffered = 0
        self.bytes_written = 0
        self.frames = []
        self.drains = 0

    def write(self, data):
        self.frames.append(bytes(data))
        self.bytes_written += len(data)
        self.buffered += len(data)

    async def drain(self):
        self.drains += 1

        await asyncio.Event().wait()

    def buffered_bytes(self):
        return self.buffered


class _SlowLink:
    """A link that always accepts a little, and is always too slow to drain.

    This is the field condition in the 2026-12-12 laptop log
    (RELAY_LARGE_TRANSFER_DISCONNECT_DIAGNOSIS.md §3.1/§3.2a): the phone's
    mobile path ran at ~22 KiB/s, so the 48 KiB needed to satisfy one drain
    never left the transport buffer inside the 2 s budget. Every drain timed
    out while the transfer was demonstrably working - the phone received
    131,072 bytes in that session.

    ``drain`` accepts ``slot_bytes`` and then overruns the scheduler's
    timeout, which is exactly what a slow-but-alive socket looks like to the
    writer: bytes move, the deadline is missed.
    """

    def __init__(self, slot_bytes=2048, overrun=0.05):
        self.slot_bytes = slot_bytes
        self.overrun = overrun
        self.buffered = 0
        self.bytes_written = 0
        self.accepted = 0
        self.frames = []
        self.drains = 0

    def write(self, data):
        self.frames.append(bytes(data))
        self.bytes_written += len(data)
        self.buffered += len(data)

    async def drain(self):
        self.drains += 1

        moved = min(self.buffered, self.slot_bytes)
        self.buffered -= moved
        self.accepted += moved

        # Deliberately slower than the scheduler's deadline: a drain this
        # link takes part in can never complete inside the budget.
        await asyncio.sleep(self.overrun)

    def buffered_bytes(self):
        return self.buffered


class MuxFairnessTest(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.link = _FakeLink(slot_bytes=16 * 1024)

        self.scheduler = MuxSendScheduler(
            write=self.link.write,
            drain=self.link.drain,
            buffered=self.link.buffered_bytes,
            frame=lambda envelope: _jcr(0x02, envelope),
        )

        await self.scheduler.start()

    async def asyncTearDown(self):
        await self.scheduler.stop()

    async def _settle(self, *, bulk=0, control=0, limit=200_000):
        """Run the loop until the scheduler has written the expected frames."""

        for _ in range(limit):
            metrics = self.scheduler.metrics

            if metrics.bulk_frames >= bulk and metrics.control_frames >= control:
                return

            await asyncio.sleep(0)

        self.fail(
            "scheduler did not drain: "
            f"bulk={self.scheduler.metrics.bulk_frames}/{bulk} "
            f"control={self.scheduler.metrics.control_frames}/{control}"
        )

    # ------------------------------------------------------------------
    # The measured defect: a small response must not queue behind the
    # bulk stream for more than one bulk frame beyond the write buffer.
    # ------------------------------------------------------------------

    async def test_control_response_is_not_queued_behind_bulk_stream(self):
        bulk_block = b"x" * (16 * 1024)
        produced = 0
        target = 8 * 1024 * 1024

        async def bulk_producer():
            nonlocal produced

            while produced < target:
                await self.scheduler.send_data(7, bulk_block, None)
                produced += len(bulk_block)

        task = asyncio.create_task(bulk_producer())

        # Enqueue the 260-byte poll responses one at a time while the
        # bulk stream owns the socket, exactly as the phone's timer does
        # in production, and wait for each to reach the wire before the
        # next one so each sample measures one poll's own wait.
        for _ in range(40):
            await self.scheduler.send_data(9, b"p" * 260, None)

            target = self.scheduler.metrics.control_frames + 1

            for _ in range(10_000):
                if self.scheduler.metrics.control_frames >= target:
                    break
                await asyncio.sleep(0)

        await asyncio.wait_for(task, 60)
        await asyncio.sleep(0)

        metrics = self.scheduler.metrics

        self.assertEqual(
            metrics.control_frames,
            40,
            "every control frame must reach the wire",
        )

        # One bulk frame (16 KB) plus the 64 KB write-buffer high-water
        # plus envelope overhead. This is the latency bound the design
        # promises; 60 KB-per-chunk serialisation cannot meet it.
        bound = (
            self.scheduler.high_water
            + self.scheduler.bulk_frame_bytes
            + 4 * 64
        )

        worst = max(ahead for _, ahead in metrics.control_samples)

        self.assertLessEqual(
            worst,
            bound,
            f"control frame waited behind {worst} bytes (bound {bound})",
        )

    async def test_bulk_stream_is_not_starved_by_control_traffic(self):
        bulk_block = b"y" * (16 * 1024)

        async def bulk_producer():
            for _ in range(200):
                await self.scheduler.send_data(3, bulk_block, None)

        task = asyncio.create_task(bulk_producer())

        for _ in range(200):
            await self.scheduler.send_data(4, b"c" * 260, None)

        await asyncio.wait_for(task, 60)
        await self._settle(bulk=200, control=200)

        bulk_bytes = sum(
            len(payload)
            for msg_type, mux_type, stream_id, payload in _decode(self.link.frames)
            if stream_id == 3 and mux_type == MUX_DATA
        )

        self.assertEqual(bulk_bytes, 200 * len(bulk_block))

    # ------------------------------------------------------------------
    # Correctness invariants that must survive the scheduling change.
    # ------------------------------------------------------------------

    async def test_per_stream_order_is_preserved(self):
        for index in range(50):
            await self.scheduler.send_data(1, b"A%03d" % index, None)
            await self.scheduler.send_data(2, b"B%03d" % index, None)

        await self.scheduler.send_data(1, b"", None)  # no-op by contract
        await self._settle(control=100)

        streams = {1: [], 2: []}

        for _msg_type, mux_type, stream_id, payload in _decode(self.link.frames):
            if mux_type == MUX_DATA:
                streams[stream_id].append(payload)

        self.assertEqual(streams[1], [b"A%03d" % i for i in range(50)])
        self.assertEqual(streams[2], [b"B%03d" % i for i in range(50)])

    async def test_small_tail_cannot_overtake_bulk_data(self):
        # A response body that ends with a partial frame must not have
        # that tail jump the control lane ahead of its own earlier DATA.
        await self.scheduler.send_data(21, b"B" * (16 * 1024), None)
        await self.scheduler.send_data(21, b"tail", None)
        await self.scheduler.send_half_close(21)
        await self._settle(bulk=2)

        stream_21 = [
            (mux_type, payload)
            for _msg_type, mux_type, stream_id, payload in _decode(self.link.frames)
            if stream_id == 21
        ]

        self.assertEqual(
            [mux_type for mux_type, _ in stream_21],
            [MUX_DATA, MUX_DATA, MUX_HALF_CLOSE],
        )
        self.assertEqual(stream_21[0][1], b"B" * (16 * 1024))
        self.assertEqual(stream_21[1][1], b"tail")

    async def test_half_close_follows_its_stream_data(self):
        await self.scheduler.send_data(5, b"first", None)
        await self.scheduler.send_data(5, b"second", None)
        await self.scheduler.send_half_close(5)
        await asyncio.sleep(0)

        stream_5 = [
            (mux_type, payload)
            for _msg_type, mux_type, stream_id, payload in _decode(self.link.frames)
            if stream_id == 5
        ]

        self.assertEqual(
            [mux_type for mux_type, _ in stream_5],
            [MUX_DATA, MUX_DATA, MUX_HALF_CLOSE],
        )
        self.assertEqual(stream_5[0][1], b"first")
        self.assertEqual(stream_5[1][1], b"second")

    async def test_abort_jumps_the_queue_and_drops_stream_backlog(self):
        # Fill stream 8's queue without letting the writer run.
        block = b"z" * (16 * 1024)

        for _ in range(8):
            await self.scheduler.send_data(8, block, None)

        self.scheduler.send_abort(8)
        await asyncio.sleep(0)

        decoded = _decode(self.link.frames)
        aborts = [i for i, item in enumerate(decoded) if item[1] == MUX_ABORT]

        self.assertTrue(aborts, "abort must reach the wire")
        self.assertEqual(decoded[aborts[0]][2], 8)

        # Nothing for stream 8 may follow its abort.
        after = [
            item for item in decoded[aborts[0] + 1:] if item[2] == 8
        ]
        self.assertEqual(after, [])

    async def test_queueing_stays_within_its_bounds(self):
        block = b"q" * (16 * 1024)

        async def producer(stream_id):
            for _ in range(400):
                await self.scheduler.send_data(stream_id, block, None)

        await asyncio.wait_for(
            asyncio.gather(producer(11), producer(12), producer(13)),
            60,
        )
        await asyncio.sleep(0)

        metrics = self.scheduler.metrics

        self.assertLessEqual(
            metrics.max_queued_bytes,
            self.scheduler.max_session_bytes,
            "session queue exceeded its cap",
        )
        self.assertLessEqual(
            metrics.max_stream_queued_bytes,
            self.scheduler.max_stream_bytes,
            "one stream exceeded its queue cap",
        )

    # ------------------------------------------------------------------
    # The residual defect: the wait was a blocked writer, not queue
    # priority. These two cases pin the two halves of that fix.
    # ------------------------------------------------------------------

    def _stalled_scheduler(self, **kwargs):
        """A scheduler on a link whose drain() never returns."""

        link = _StalledLink()

        scheduler = MuxSendScheduler(
            write=link.write,
            drain=link.drain,
            buffered=link.buffered_bytes,
            frame=lambda envelope: _jcr(0x02, envelope),
            **kwargs,
        )

        return scheduler, link

    async def test_control_frame_wait_is_bounded_when_the_link_stalls(self):
        """F1: a parked drain cannot make a control frame wait for it.

        The scheduler enters its first bounded drain while the stall is
        already in progress, so whatever wait the control envelope still
        sees must come from the bound itself - not from the link.
        """

        drain_timeout = 0.05
        scheduler, link = self._stalled_scheduler(
            drain_timeout=drain_timeout,
        )

        await scheduler.start()

        try:
            # One bulk frame past high_water, so the writer takes a drain
            # and parks in it - exactly the 14:38 session's condition.
            await scheduler.send_data(7, b"x" * (64 * 1024), None)

            # The control envelope arrives after that park, as it did in
            # the field: ``written_before`` is already far behind.
            await scheduler.send_data(9, b"p" * 260, None)

            await asyncio.sleep(0)

            metrics = scheduler.metrics

            # The control frame first: that is what F1 promises.
            deadline = time.monotonic() + 5.0

            while metrics.control_frames < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)

            # Then the bound: the writer takes its drain only after the
            # control frame is out, and that drain must time out rather
            # than park (F2). Waiting here is bounded by the timeout the
            # scheduler was built with, plus one loop turn of slack.
            deadline = time.monotonic() + (drain_timeout * 4) + 1.0

            while (
                metrics.drain_timeouts < 1 and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.01)

            # Not vacuous: the link really did stall, and the stall was
            # bounded rather than waited out.
            self.assertGreaterEqual(metrics.drain_calls, 1)
            self.assertGreaterEqual(metrics.drain_timeouts, 1)

            # The point of F1: the frame reached the wire anyway, because
            # the writer kept draining the queue instead of parking in
            # ``drain()`` while envelopes waited behind it.
            self.assertEqual(
                metrics.control_frames,
                1,
                "a stalled drain must not stop control frames reaching the wire",
            )

            worst = max(wait for wait, _ in metrics.control_samples)

            self.assertLessEqual(
                worst,
                drain_timeout * 4,
                f"control frame waited {worst * 1000:.0f} ms behind a stalled "
                f"drain (bound {drain_timeout * 4 * 1000:.0f} ms)",
            )
        finally:
            await scheduler.stop()

    async def test_slow_but_moving_link_is_not_closed_as_dead(self):
        """A link that keeps accepting bytes must never be called dead.

        Field reproduction: 2026-12-12 09:55, the phone pulled a 54 MB video
        over a mobile path measured at ~22 KiB/s. Every bulk drain timed out
        after 2 s, three consecutive timeouts closed the session, and the
        transfer restarted from byte 131,072 - over and over. Nothing was
        wrong with the link; it was simply slower than the guard's assumed
        32 KB/s floor.
        """

        drain_timeout = 0.02
        link = _SlowLink(slot_bytes=16 * 1024, overrun=drain_timeout * 2)

        scheduler = MuxSendScheduler(
            write=link.write,
            drain=link.drain,
            buffered=link.buffered_bytes,
            frame=lambda envelope: _jcr(0x02, envelope),
            drain_timeout=drain_timeout,
        )

        await scheduler.start()

        try:
            block = b"m" * (16 * 1024)

            for _ in range(200):
                await scheduler.send_data(41, block, None)
                await asyncio.sleep(0)

            # Give the writer many drain cycles on this slow link; the
            # session must still be open at the end of it.
            deadline = time.monotonic() + 1.2

            while time.monotonic() < deadline and not scheduler.closed:
                await asyncio.sleep(0.01)

            metrics = scheduler.metrics

            # Not vacuous: drains really did miss the deadline, repeatedly,
            # and the link really was moving bytes the whole time.
            self.assertGreaterEqual(
                metrics.drain_timeouts, 3,
                "the test must reproduce timed-out drains to be meaningful",
            )
            self.assertGreater(
                link.accepted, 0,
                "the test must reproduce a link that accepts bytes",
            )

            self.assertFalse(
                scheduler.closed,
                "a slow link must not be closed as dead",
            )

            # And it must still carry traffic, to the last byte queued.
            self.assertEqual(
                metrics.bulk_frames, 200,
                "every queued bulk frame must still reach the wire",
            )
        finally:
            await scheduler.stop()

    async def test_dead_link_does_not_close_or_park_the_session(self):
        """F2, corrected: backpressure is reported, never escalated.

        A drain timeout cannot distinguish a 22 KiB/s link from a dead one -
        both miss the deadline every time - so the scheduler must not use it
        to end the session. What it must still guarantee is that the writer
        never parks in ``drain()`` and never loses a control frame. Recovery
        from a genuinely dead link belongs to the read side's TCP keep-alive
        and to the phone's reconnect path.
        """

        drain_timeout = 0.02
        scheduler, link = self._stalled_scheduler(
            drain_timeout=drain_timeout,
        )

        await scheduler.start()

        try:
            block = b"s" * (64 * 1024)

            for _ in range(4):
                try:
                    await scheduler.send_data(31, block, None)
                except ConnectionError:  # pragma: no cover - must not happen
                    self.fail("the scheduler closed a session on backpressure")

                await asyncio.sleep(0)

            # A control frame must still get out while the link is down.
            await scheduler.send_data(32, b"p" * 260, None)

            deadline = time.monotonic() + 2.0
            metrics = scheduler.metrics

            # Let several bounded drain cycles elapse on the dead link.
            while (metrics.drain_timeouts < 3
                    and time.monotonic() < deadline):
                await asyncio.sleep(0.01)

            self.assertGreaterEqual(
                metrics.drain_timeouts, 3,
                "the dead link must keep producing bounded timeouts",
            )
            self.assertEqual(
                metrics.control_frames, 1,
                "a dead link must not stop control frames reaching the wire",
            )
            self.assertFalse(
                scheduler.closed,
                "the scheduler must never close the session on backpressure",
            )
            self.assertGreater(link.bytes_written, 0)
        finally:
            await scheduler.stop()


if __name__ == "__main__":
    unittest.main()
