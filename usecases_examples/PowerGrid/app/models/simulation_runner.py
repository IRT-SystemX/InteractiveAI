"""Run the simulation independently of the dashboard's HTTP connection.

The simulation used to advance only while the browser kept its
/start_simulation event stream open: the stream *was* the simulation loop.
When a gateway or proxy closed that long-lived connection, the simulation
stopped silently at its next message.

SimulationRunner runs Simulator.run_simulator in a background thread and keeps
the messages it produces, numbered. Each dashboard connection reads them from
where it left off (the EventSource Last-Event-ID), so a dropped connection is
resumed by the browser without losing or repeating messages, and without
stopping the simulation.
"""
import threading

from config.config import logging

KEEPALIVE = ": keepalive\n\n"


class SimulationRunner:
    """Owns the simulation thread and the messages it has produced."""

    MAX_MESSAGES = 5000

    def __init__(self, simulator, com):
        self._simulator = simulator
        self._com = com
        self._cond = threading.Condition()
        self._messages = []          # [(message id, SSE text)], ids increase across runs
        self._next_id = 1
        self._run_first_id = 1       # id of the first message of the current run
        self._thread = None
        self._stop_requested = False
        self._finished = True

    def is_running(self):
        """Whether a simulation thread is alive."""
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self):
        """Start a run unless one is already running. Returns True if it started one."""
        with self._cond:
            if self.is_running():
                return False
            self._messages.clear()
            self._run_first_id = self._next_id
            self._stop_requested = False
            self._finished = False
            self._thread = threading.Thread(
                target=self._run, name="simulation-run", daemon=True)
            self._thread.start()
            return True

    def stop(self, timeout=60.0):
        """Ask the running simulation to stop and wait for its thread to end.

        The simulation checks the request between two of its messages; while it
        waits in a pause it produces a keepalive every second, so it stops
        within about a second there, and after the current step otherwise.
        """
        with self._cond:
            self._stop_requested = True
            self._cond.notify_all()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                logging.error("The simulation did not stop within %.0f s", timeout)

    def _run(self):
        generator = self._simulator.run_simulator(self._com)
        try:
            for chunk in generator:
                if self._stop_requested:
                    logging.info("Simulation stopped on request.")
                    break
                if chunk == KEEPALIVE:
                    continue  # each connection sends its own keepalives
                with self._cond:
                    self._messages.append((self._next_id, chunk))
                    self._next_id += 1
                    if len(self._messages) > self.MAX_MESSAGES:
                        del self._messages[0]
                    self._cond.notify_all()
        except Exception:
            logging.exception("The simulation stopped on an error")
        finally:
            generator.close()
            with self._cond:
                self._finished = True
                self._cond.notify_all()

    def has_messages_after(self, last_id):
        """Whether a connection that has read up to last_id has anything left to read."""
        with self._cond:
            return bool(self._messages) and self._messages[-1][0] > last_id

    def stream(self, last_id=None):
        """Yield this run's messages after last_id as SSE events, then wait for new ones.

        Without last_id (a new connection), the whole current run is replayed,
        so a dashboard opened during a run shows its events. Ends when the run
        has ended and every message has been sent.
        """
        cursor = self._run_first_id - 1 if last_id is None else last_id
        while True:
            with self._cond:
                pending = [m for m in self._messages if m[0] > cursor]
                if not pending:
                    if self._finished:
                        return
                    self._cond.wait(1.0)
                    pending = [m for m in self._messages if m[0] > cursor]
            if not pending:
                yield KEEPALIVE
                continue
            for message_id, chunk in pending:
                cursor = message_id
                yield f"id: {message_id}\n{chunk}"
