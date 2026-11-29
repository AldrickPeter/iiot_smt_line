"""L1 additions for the OPC UA server (ARCHITECTURE §4): event and board listeners.

Each hook fires exactly once per event or board, in order, and does not change
the run (TESTING.md §4, "L1 Simulator").
"""

from smt_sim import Simulator
from smt_sim.board import Board
from smt_sim.config import load_config
from smt_sim.events import Event


def test_event_listener_sees_every_new_event_once_in_order():
    sim = Simulator(seed=4)
    initial = list(sim.event_log.events)          # logged while building the line
    seen: list[Event] = []
    sim.event_log.add_listener(seen.append)
    sim.run(3600)
    assert initial and all(e.sim_time_s == 0.0 and e.old_state is None for e in initial)
    assert initial + seen == sim.event_log.events


def test_board_listener_fires_once_per_finished_board():
    sim = Simulator(seed=4)
    seen: list[Board] = []
    sim.add_board_listener(seen.append)
    sim.run(4 * 3600)
    finished = sim.sink.boards() + sim.rejected_boards()
    assert len(seen) == len(finished) == len({b.serial for b in seen})
    assert {b.serial for b in seen} == {b.serial for b in finished}
    assert any(b.rejected_at for b in seen) and any(b.rejected_at is None for b in seen)


def test_board_listener_keeps_order_tracking_working():
    config = load_config()
    config["orders"] = [{"id": "PO-1", "product": "CTRL-BOARD-A", "quantity": 20, "due_h": 8}]
    config["production_plan"] = {"jobs": [{"product": "CTRL-BOARD-A", "order": "PO-1"}]}
    sim = Simulator(config, seed=2)
    seen: list[Board] = []
    sim.add_board_listener(seen.append)
    assert sim.run_until_orders_done(max_s=8 * 3600)
    assert seen and all(b.order_id == "PO-1" for b in seen)


def test_listeners_do_not_change_the_run():
    plain, hooked = Simulator(seed=9), Simulator(seed=9)
    hooked.event_log.add_listener(lambda e: None)
    hooked.add_board_listener(lambda b: None)
    plain.run(3600)
    hooked.run(3600)
    assert plain.event_log.events == hooked.event_log.events
    assert [b.serial for b in plain.sink.boards()] == [b.serial for b in hooked.sink.boards()]
