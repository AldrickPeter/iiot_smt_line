"""Turns what happens on one simulated line into I2 stream objects.

One `LineStream` per line. After every tick, `collect(tick_time_s)` returns the
`LastEvent` and `LastBoard` JSON objects (docs/INTERFACES.md §3.1, §3.2) for
everything that happened in that tick, in order, with `seq` numbers.

This is plain Python with no OPC UA in it, so it can be checked directly
against `tools/oracle.py` (`run_oracle(...).i2_events` / `i2_boards`).

Timing rules (INTERFACES.md §3):
- An event's `product` is the station's product at the END of the tick in
  which the event happened. That is why events are collected during the tick
  and only turned into JSON afterwards.
- A board's `ts` is the sim time of the tick in which it reached the line exit
  or a reject bin (the time the tick ran at, not the time after it).
- `seq` starts at 1 per line and per stream.
"""

from datetime import datetime

from smt_sim.board import Board
from smt_sim.events import Event
from smt_sim.sim import Simulator
from tools.oracle import iso


class LineStream:
    def __init__(self, line: str, sim: Simulator, epoch: datetime) -> None:
        self.line, self.sim, self.epoch = line, sim, epoch
        self.event_seq = 0
        self.board_seq = 0
        # Each station logs its initial state when the line is built, before
        # anyone can listen. Those events go out with the first tick.
        self._pending_events: list[Event] = list(sim.event_log.events)
        self._pending_boards: list[Board] = []
        sim.event_log.add_listener(self._pending_events.append)
        sim.add_board_listener(self._pending_boards.append)

    def collect(self, tick_time_s: float) -> tuple[list[dict], list[dict]]:
        """LastEvent and LastBoard objects for the tick that ran at `tick_time_s`."""
        events = [self._last_event(e) for e in self._pending_events]
        boards = [self._last_board(b, tick_time_s) for b in self._pending_boards]
        self._pending_events.clear()
        self._pending_boards.clear()
        return events, boards

    def _last_event(self, e: Event) -> dict:
        self.event_seq += 1
        return {
            "seq": self.event_seq, "line": self.line, "station": e.station,
            "ts": iso(self.epoch, e.sim_time_s), "sim_time_s": e.sim_time_s,
            "old_state": e.old_state.value if e.old_state else None,
            "new_state": e.new_state.value, "reason_code": e.reason_code or None,
            "product": self.sim.station(e.station).current_product,
        }

    def _last_board(self, board: Board, tick_time_s: float) -> dict:
        # Observed data only: never board.true_defects (ARCHITECTURE §8).
        self.board_seq += 1
        return {
            "seq": self.board_seq, "ts": iso(self.epoch, tick_time_s), "sim_time_s": tick_time_s,
            "line": self.line, "serial": board.serial, "product": board.product,
            "disposition": board.disposition, "rejected_at": board.rejected_at,
            "detected_defects": [{"type": d.type, "detected_at": d.detected_at,
                                  "attributed_origin": d.attributed_origin} for d in board.detected_defects],
            "false_calls": [{"type": d.type, "detected_at": d.detected_at} for d in board.false_calls],
            "order_id": board.order_id,
        }
