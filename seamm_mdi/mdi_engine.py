# -*- coding: utf-8 -*-

"""Driver-side MDI engine facility for SEAMM.

``MDIEngine`` launches an MDI engine once and drives it for many energy/force
evaluations. The driver is the MDI *listener*: it binds a TCP port and the
engine connects back to it (the direction that works both locally and, later,
from a compute node dialing back to the JobServer). Unit conversions are handled
here, in one place, via ``seamm_util.Q_``.

Local mode only for now: the engine is launched as a subprocess on the same host
and dials back to 127.0.0.1 (:data:`LOCAL_HOST`). Remote/queue launching through the
SEAMM executor is planned.
"""

import ctypes
import json
import logging
import os
import re
import signal
import socket
import stat
import subprocess
import threading
import time

import numpy as np

import mdi
from seamm_util import Q_

logger = logging.getLogger(__name__)

# MDI-native units (what crosses the wire).
_MDI_LENGTH = "bohr"
_MDI_ENERGY = "hartree"
_MDI_FORCE = "hartree/bohr"
_MDI_HESSIAN = "hartree/bohr**2"
_MDI_STRESS = "hartree/bohr**3"

# A leading ``VAR=value`` token in an argv (env-assignment prefix).
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _split_env_prefix(argv):
    """Split leading ``VAR=value`` env-assignment tokens off an ``argv``.

    Some engines' ``get_mdi_engine_command`` return an argv carrying a leading
    ``OMP_NUM_THREADS=1``-style prefix, meant to be run through a shell (e.g.
    ``shlex.join``'d into a launch script). ``subprocess.Popen`` with no shell
    would treat ``VAR=value`` as the program name and fail, so pull those tokens
    into an environment overlay instead.

    Returns ``(argv, env)`` where ``env`` is ``None`` when there is no prefix
    (so ``Popen`` inherits the parent environment unchanged), otherwise a copy
    of ``os.environ`` with the assignments applied.
    """
    overrides = {}
    i = 0
    while i < len(argv) and _ENV_ASSIGNMENT.match(argv[i]):
        key, _, value = argv[i].partition("=")
        overrides[key] = value
        i += 1
    if not overrides:
        return argv, None
    env = dict(os.environ)
    env.update(overrides)
    return argv[i:], env


#: The address a local engine dials back to: the loopback address itself, not
#: "localhost", whose lookup can fail for a while when the resolver hiccups (macOS,
#: 2026-10-29: "[Errno 8] nodename nor servname provided, or not known" for about
#: 2.5 minutes, so that engines could not be started)
LOCAL_HOST = "127.0.0.1"


def _close_sockets_on_port(port):
    """Close this process's sockets whose local port is ``port``: the listening
    socket that MDI_Init opened for an engine and the connection it accepted.

    pymdi has no call to close them, and MDI_Init opens a new listener for each
    engine, so without this every engine start left two descriptors open, and a
    long loop of engines ran out of them (256 for a macOS JobServer: a job's ~100th
    engine could not be started). Only sockets on ``port`` are closed, so those of
    other code are not touched. Returns the number closed.
    """
    if port is None:
        return 0
    fd_dir = "/dev/fd" if os.path.isdir("/dev/fd") else f"/proc/{os.getpid()}/fd"
    try:
        fds = [int(name) for name in os.listdir(fd_dir) if name.isdigit()]
    except OSError:  # pragma: no cover - no way to list descriptors
        return 0
    closed = 0
    for fd in fds:
        try:
            if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                continue
            s = socket.socket(fileno=fd)
        except OSError:
            continue
        try:
            address = s.getsockname()
        except OSError:
            address = None
        finally:
            s.detach()  # leave the descriptor as it was
        if isinstance(address, tuple) and len(address) >= 2 and address[1] == port:
            try:
                os.close(fd)
                closed += 1
            except OSError:
                pass
    return closed


def _connections_on_port(port):
    """The descriptors of this process's *connected* sockets whose local port is
    ``port`` (the connections a listener on ``port`` accepted; the listener itself
    has no peer)."""
    if port is None:
        return set()
    fd_dir = "/dev/fd" if os.path.isdir("/dev/fd") else f"/proc/{os.getpid()}/fd"
    try:
        fds = [int(name) for name in os.listdir(fd_dir) if name.isdigit()]
    except OSError:  # pragma: no cover
        return set()
    found = set()
    for fd in fds:
        try:
            if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                continue
            s = socket.socket(fileno=fd)
        except OSError:
            continue
        try:
            address = s.getsockname()
            s.getpeername()  # raises for the listener
        except OSError:
            address = None
        finally:
            s.detach()
        if isinstance(address, tuple) and len(address) >= 2 and address[1] == port:
            found.add(fd)
    return found


def nodelay_wanted():
    """Whether to set TCP_NODELAY on MDI's connections: yes, unless the environment
    variable ``SEAMM_MDI_NODELAY`` is 0, no, false or off (for comparisons)."""
    value = os.environ.get("SEAMM_MDI_NODELAY", "1").strip().lower()
    return value not in ("0", "no", "false", "off")


def _set_nodelay(fds):
    """Set TCP_NODELAY on the TCP sockets among the descriptors ``fds``.

    MDI writes each message as a header and then a body, and sets no TCP_NODELAY,
    so the body waits until the header is acknowledged, which the other side
    delays by up to ~40 ms (Nagle's algorithm and delayed ACKs). On Linux a
    command and its reply cost ~82 ms that way (ARC Owl, 2026-12-21: a ``<ENERGY``
    round trip with a tblite engine; macOS shows a few ms), far more than a fast
    engine's own work. Both ends need it: the engines set it on their side too.
    Other descriptors are left alone. Returns the number of sockets set.
    """
    n = 0
    for fd in fds:
        try:
            s = socket.socket(fileno=fd)
        except OSError:
            continue
        try:
            if (
                s.family in (socket.AF_INET, socket.AF_INET6)
                and s.type == socket.SOCK_STREAM
            ):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                n += 1
        except OSError:
            pass
        finally:
            s.detach()  # leave the descriptor open
    return n


# --------------------------------------------------------------------------- #
# The process's MDI listener
#
# MDI keeps the driver's state per process. Calling MDI_Init once per engine, as
# seamm_mdi used to, numbered every engine's communicator 1, so with two engines
# live the first one's commands went to the second (an optimizer's cheap-level
# engine answered the expensive level's energies; Design, 2026-11-24). Now there
# is one listener (one MDI_Init) while any engine is live: each engine dials it,
# is accepted on its own communicator, and is started one at a time under the
# lock so that each communicator belongs to the engine just launched. When the
# last engine closes, the listener is closed too, so the next start initializes
# afresh on a new port, as before, and a long loop of engines leaks no sockets.
# --------------------------------------------------------------------------- #
_LOCK = threading.RLock()
_LISTENER = {"port": None, "hostname": None}
_LIVE = set()


def _listener_port(hostname, name):
    """The port of the process's MDI listener, initializing it if there is none."""
    with _LOCK:
        if _LISTENER["port"] is not None and _LISTENER["hostname"] != hostname:
            if _LIVE:
                raise RuntimeError(
                    f"An MDI listener for {_LISTENER['hostname']} is in use; engines "
                    f"for {hostname} cannot be started while it has live engines."
                )
            _reset_listener()
        if _LISTENER["port"] is None:
            port = _free_port(hostname)
            mdi.MDI_Init(f"-role DRIVER -name {name} -method TCP -port {port}")
            _LISTENER.update(port=port, hostname=hostname)
        return _LISTENER["port"]


def _reset_listener():
    """Close the listener when no engine is live (the next start initializes MDI
    again, on a new port)."""
    with _LOCK:
        if _LIVE or _LISTENER["port"] is None:
            return
        _close_sockets_on_port(_LISTENER["port"])
        _LISTENER.update(port=None, hostname=None)


def live_engines():
    """How many MDI engines are live in this process."""
    return len(_LIVE)


def _free_port(hostname=LOCAL_HOST):
    """Find a free TCP port on ``hostname`` (small TOCTOU race, fine locally)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((hostname, 0))
        return s.getsockname()[1]
    finally:
        s.close()


def complete_records(records):
    """Engine records with their fingerprints: a record that has "files" but no
    "fingerprint" (from an engine without seamm_util, e.g. xTB's tblite engine in
    its own environment) gets them from
    :func:`seamm_util.fingerprint.calculation_record`; others are unchanged."""
    if not isinstance(records, dict):
        return records
    from seamm_util.fingerprint import calculation_record

    out = {}
    for kind, record in records.items():
        if (
            isinstance(record, dict)
            and "fingerprint" not in record
            and isinstance(record.get("files"), dict)
        ):
            record = calculation_record(
                record.get("program", ""),
                record.get("version", ""),
                record["files"],
                element_blocks=record.get("element blocks"),
            )
        out[kind] = record
    return out


class MDIEngine:
    """Drive an MDI engine for repeated energy/force evaluations.

    Parameters
    ----------
    build_argv : callable(hostname, port) -> list[str]
        Builds the argv that launches the engine wrapper, pointed at the driver's
        ``hostname``/``port`` (e.g. from a program step's
        ``get_mdi_engine_command``). The engine must be ``-role ENGINE`` so it
        connects back to the driver.
    elements : sequence[int]
        Atomic numbers of the atoms, in coordinate order. Fixed for the session.
    name : str
        The MDI driver name.
    hostname : str
        The host the engine should dial: by default the loopback address
        127.0.0.1, which needs no name lookup.
    timeout : float
        Seconds to wait for the engine to connect before giving up.
    logger : logging.Logger

    Notes
    -----
    Several engines can be live at once in a process: they share one MDI
    listener, each on its own communicator (see the notes on the listener). Use as
    a context manager, or call :meth:`start` / :meth:`close` explicitly.
    """

    def __init__(
        self,
        build_argv,
        elements,
        *,
        name="SEAMM",
        hostname=LOCAL_HOST,
        timeout=60.0,
        logger=logger,
    ):
        self._build_argv = build_argv
        self._elements = [int(z) for z in elements]
        self._natoms = len(self._elements)
        self._name = name
        self._hostname = hostname
        self._timeout = timeout
        self.logger = logger

        self._comm = None
        self._process = None
        self._started = False
        self._port = None  # the listener's port, which the engine dialled
        self._fds = set()  # this engine's own connection(s), to close them

        # How many times to try to start the engine, the waits (s) before the
        # attempts after the first, and a factor for them (tests make them short)
        self.start_attempts = 4
        self.start_retry_waits = (2.0, 10.0, 30.0)
        self.start_retry_wait = 1.0

        # How many times the engine has been asked to evaluate the structure.
        self.n_energy_calls = 0
        self.n_force_calls = 0
        self.n_hessian_calls = 0

    # ----------------------------------------------------------------- #
    # Lifecycle
    # ----------------------------------------------------------------- #

    def start(self):
        """Listen, launch the engine, accept its connection, send the topology.

        Starting is tried up to :attr:`start_attempts` times, waiting
        :attr:`start_retry_waits` (2, 10 and 30 s) between them: an engine has
        occasionally failed to start when engines were started one after another
        (the first command, >NATOMS, failed on a connection that had just been
        accepted), and the next attempt, on a new port, succeeds; the longer waits
        ride out a short outage of the machine's networking. The error of the last
        attempt is raised if none does.
        """
        if self._started:
            return self

        for attempt in range(1, self.start_attempts + 1):
            try:
                return self._start_once()
            except Exception as e:
                self._kill_process()
                self._process = None
                self._comm = None
                self._close_sockets()
                if attempt == self.start_attempts:
                    raise RuntimeError(
                        f"The MDI engine could not be started in {attempt} "
                        f"attempts: {e}"
                    ) from e
                self.logger.warning(
                    f"The MDI engine did not start (attempt {attempt} of "
                    f"{self.start_attempts}): {e}. Trying again."
                )
                waits = self.start_retry_waits
                time.sleep(self.start_retry_wait * waits[min(attempt, len(waits)) - 1])

    def _start_once(self):
        """One attempt to start the engine (see :meth:`start`)."""
        # One engine at a time: the communicator accepted next belongs to the
        # engine launched now (see the listener notes above)
        with _LOCK:
            port = _listener_port(self._hostname, self._name)
            self._port = port

            argv = self._build_argv(self._hostname, port)
            # An engine's argv may carry a leading ``VAR=value`` env-assignment
            # prefix (e.g. ``OMP_NUM_THREADS=1``), which only a shell would honor;
            # apply it via ``env=`` since we launch without a shell.
            argv, env = _split_env_prefix(argv)
            self.logger.debug(f"Launching MDI engine: {argv}")
            before = _connections_on_port(port)
            self._process = subprocess.Popen(argv, env=env)

            try:
                self._comm = self._accept()
            except BaseException:
                self._kill_process()
                raise
            self._fds = _connections_on_port(port) - before
            _LIVE.add(self)

        if self._fds and nodelay_wanted():
            n = _set_nodelay(self._fds)
            self.logger.debug(f"TCP_NODELAY on {n} MDI connection(s)")

        # Fixed topology for the session.
        mdi.MDI_Send_Command(">NATOMS", self._comm)
        mdi.MDI_Send(self._natoms, 1, mdi.MDI_INT, self._comm)
        mdi.MDI_Send_Command(">ELEMENTS", self._comm)
        mdi.MDI_Send(self._elements, self._natoms, mdi.MDI_INT, self._comm)

        self._started = True
        return self

    def _accept(self):
        """Accept the engine connection, with a best-effort timeout (Unix)."""
        if self._timeout and hasattr(signal, "SIGALRM"):

            def _handler(signum, frame):
                if self._process is not None and self._process.poll() is not None:
                    raise RuntimeError(
                        "MDI engine exited (return code "
                        f"{self._process.returncode}) before connecting -- check "
                        "the engine launch command and its environment."
                    )
                raise TimeoutError(
                    f"MDI engine did not connect within {self._timeout} s"
                )

            try:
                old = signal.signal(signal.SIGALRM, _handler)
            except ValueError:
                # Not in the main thread; fall back to a plain (blocking) accept.
                return mdi.MDI_Accept_Communicator()
            signal.setitimer(signal.ITIMER_REAL, self._timeout)
            try:
                return mdi.MDI_Accept_Communicator()
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, old)
        return mdi.MDI_Accept_Communicator()

    def close(self):
        """Tell the engine to exit and reap the process."""
        if self._comm is not None:
            try:
                mdi.MDI_Send_Command("EXIT", self._comm)
            except Exception as e:
                self.logger.warning(f"Error sending EXIT to the MDI engine: {e}")
            self._comm = None
        if self._process is not None:
            try:
                self._process.wait(timeout=self._timeout)
            except Exception:
                self._kill_process()
            self._process = None
        self._close_sockets()
        self._started = False

    def _close_sockets(self):
        """Close this engine's connection; and, when no other engine is live, the
        listener (so the next start initializes MDI afresh, and a long loop of
        engines leaks no descriptors)."""
        with _LOCK:
            _LIVE.discard(self)
            n = 0
            for fd in self._fds:
                try:
                    os.close(fd)
                    n += 1
                except OSError:
                    pass
            self._fds = set()
            if not _LIVE:
                _reset_listener()
        if n:
            self.logger.debug(f"Closed {n} socket(s) of the MDI engine on {self._port}")
        self._port = None

    def _kill_process(self):
        if self._process is not None:
            try:
                self._process.terminate()
                self._process.wait(timeout=5)
            except Exception:
                try:
                    self._process.kill()
                except Exception:
                    pass

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.close()

    # ----------------------------------------------------------------- #
    # Driving
    # ----------------------------------------------------------------- #

    def set_coordinates(self, xyz, units=_MDI_LENGTH):
        """Send the atomic coordinates to the engine.

        Parameters
        ----------
        xyz : (n, 3) or (3n,) array-like
            The coordinates, in ``units``.
        units : str
            The units of ``xyz`` (default MDI-native bohr).
        """
        xyz = np.asarray(xyz, dtype=float).reshape(-1, 3)
        if xyz.shape[0] != self._natoms:
            raise ValueError(f"Expected {self._natoms} atoms, got {xyz.shape[0]}.")
        if units != _MDI_LENGTH:
            xyz = Q_(xyz, units).m_as(_MDI_LENGTH)
        mdi.MDI_Send_Command(">COORDS", self._comm)
        mdi.MDI_Send(xyz.ravel().tolist(), 3 * self._natoms, mdi.MDI_DOUBLE, self._comm)

    def set_cell(self, vectors, units=_MDI_LENGTH):
        """Send the periodic cell (lattice) vectors to the engine (``>CELL``).

        Parameters
        ----------
        vectors : (3, 3) array-like
            The three cell vectors as rows, in ``units``.
        units : str
            The units of ``vectors`` (default MDI-native bohr).

        Notes
        -----
        Not every engine understands ``>CELL``; check :meth:`supports` first when
        a molecular-only engine is a possibility. The MDI convention is that the
        engine treats the system as fully periodic once a cell is set.
        """
        cell = np.asarray(vectors, dtype=float).reshape(3, 3)
        if units != _MDI_LENGTH:
            cell = Q_(cell, units).m_as(_MDI_LENGTH)
        mdi.MDI_Send_Command(">CELL", self._comm)
        mdi.MDI_Send(cell.ravel().tolist(), 9, mdi.MDI_DOUBLE, self._comm)

    def energy(self, units=_MDI_ENERGY):
        """Return the total energy in ``units`` (default MDI-native hartree)."""
        self.n_energy_calls += 1
        mdi.MDI_Send_Command("<ENERGY", self._comm)
        raw = mdi.MDI_Recv(1, mdi.MDI_DOUBLE, self._comm)
        value = float(np.asarray(raw).flat[0])
        if units != _MDI_ENERGY:
            value = Q_(value, _MDI_ENERGY).m_as(units)
        return value

    def forces(self, units=_MDI_FORCE):
        """Return the forces as an (n, 3) array in ``units`` (default hartree/bohr)."""
        self.n_force_calls += 1
        mdi.MDI_Send_Command("<FORCES", self._comm)
        raw = mdi.MDI_Recv(3 * self._natoms, mdi.MDI_DOUBLE, self._comm)
        forces = np.asarray(raw, dtype=float).reshape(-1, 3)
        if units != _MDI_FORCE:
            forces = Q_(forces, _MDI_FORCE).m_as(units)
        return forces

    def stress(self, units=_MDI_STRESS):
        """Return the stress tensor as a (3, 3) array in ``units``
        (default hartree/bohr^3), via ``<STRESS``.

        The engine returns the MDI pressure-sign convention; a non-periodic
        engine typically returns zeros.
        """
        mdi.MDI_Send_Command("<STRESS", self._comm)
        raw = mdi.MDI_Recv(9, mdi.MDI_DOUBLE, self._comm)
        stress = np.asarray(raw, dtype=float).reshape(3, 3)
        if units != _MDI_STRESS:
            stress = Q_(stress, _MDI_STRESS).m_as(units)
        return stress

    def supports(self, command, node="@DEFAULT"):
        """Whether the engine supports an MDI ``command`` (e.g. ``"<HESSIAN"``).

        Lets a driver discover an optional capability at runtime rather than
        being told in advance -- e.g. use the analytic Hessian if the engine
        offers one, else finite-difference the forces."""
        try:
            return bool(mdi.MDI_Check_Command_Exists(node, command, self._comm))
        except Exception as e:  # pragma: no cover - conservative fallback
            logger.debug(f"MDI_Check_Command_Exists({command}) failed: {e}")
            return False

    def fingerprints(self):
        """The fingerprints of the settings of the engine's last calculations,
        or None if the engine does not give them.

        Via the engine's custom ``<FINGERPRINT_LENGTH`` and ``<FINGERPRINT``
        commands, which return JSON: ``{"energy": record, "hessian": record}``,
        each the record of the last energy/gradient or analytic-Hessian run (None
        until there has been one), as from
        :func:`seamm_util.fingerprint.calculation_record`. A step stores them
        with the results with ``Node.store_calculation_record()``. An engine that
        runs where seamm_util is not installed may send a record without its
        fingerprints (program, version and the hashed files only); it is
        completed here (:func:`complete_records`), so every code hashes the same
        way.
        """
        if not self.supports("<FINGERPRINT"):
            return None
        mdi.MDI_Send_Command("<FINGERPRINT_LENGTH", self._comm)
        raw = mdi.MDI_Recv(1, mdi.MDI_INT, self._comm)
        n = int(np.asarray(raw).flat[0])
        mdi.MDI_Send_Command("<FINGERPRINT", self._comm)
        # pymdi receives a string into a buffer of exactly n characters, with no
        # terminating NUL, then reads it as a C string: past its end, into whatever
        # follows, which it then decodes and may fail on (0xff ...). So receive into
        # a buffer of our own with room for the NUL, and decode exactly n bytes.
        buffer = (ctypes.c_char * (n + 1))()
        mdi.MDI_Recv(n, mdi.MDI_CHAR, self._comm, buf=buffer)
        return complete_records(json.loads(buffer.raw[:n].decode("utf-8")))

    def spin(self):
        """``(S2, S2_ideal)`` of the engine's energy/gradient at the current
        geometry, or None if the engine does not give them.

        Via the engine's custom ``<SPIN`` command: the expectation value <S**2> of
        the last SCF and its ideal value S(S+1), so a driver can store the spin
        contamination of an open-shell calculation whose output stays with the
        engine. Both are None for a closed-shell (spin-restricted) calculation,
        for which the engine sends NaN.
        """
        if not self.supports("<SPIN"):
            return None
        mdi.MDI_Send_Command("<SPIN", self._comm)
        raw = mdi.MDI_Recv(2, mdi.MDI_DOUBLE, self._comm)
        s2, ideal = (float(x) for x in np.asarray(raw, dtype=float).ravel()[:2])
        if np.isnan(s2) or np.isnan(ideal):
            return None, None
        return s2, ideal

    def _optional(self, command):
        """Send an optional, data-less custom ``command`` if the engine has it;
        whether it did."""
        if not self.supports(command):
            return False
        mdi.MDI_Send_Command(command, self._comm)
        return True

    def save_guess(self):
        """Keep the orbitals of the engine's last SCF as its reference guess
        (custom ``SAVE_GUESS``; ORCA's engine first). False if the engine cannot.

        With :meth:`restore_guess` before each displaced structure, every point of
        a finite difference starts its SCF from the same reference orbitals, not
        from the previous point's: otherwise the converged state, and so the
        finite difference, depends on the path (the warm-engine Hessian of
        4-hydroxy-TEMPO, SEAMM job 6074, 2026-11-26)."""
        return self._optional("SAVE_GUESS")

    def restore_guess(self):
        """Start the next SCF from the orbitals saved by :meth:`save_guess`
        (custom ``RESTORE_GUESS``). False if the engine cannot."""
        return self._optional("RESTORE_GUESS")

    def tight_scf(self, tight=True):
        """Tighten the engine's SCF for finite differences, or go back to its own
        settings (custom ``TIGHT_SCF`` / ``NORMAL_SCF``; for ORCA, VeryTightSCF and
        exact exchange, as ``precision="tight"`` gives a batch calculation). The
        next energy or forces are computed again. False if the engine cannot."""
        return self._optional("TIGHT_SCF" if tight else "NORMAL_SCF")

    def hessian(self, units=_MDI_HESSIAN):
        """Return the analytic Cartesian Hessian as a (3n, 3n) array in ``units``
        (default hartree/bohr^2), via the engine's custom ``<HESSIAN`` command.

        Raises ``NotImplementedError`` if the engine does not support ``<HESSIAN``
        -- the caller should then finite-difference :meth:`forces` instead."""
        if not self.supports("<HESSIAN"):
            raise NotImplementedError(
                "This MDI engine does not provide an analytic Hessian (<HESSIAN)."
            )
        self.n_hessian_calls += 1
        n = 3 * self._natoms
        mdi.MDI_Send_Command("<HESSIAN", self._comm)
        raw = mdi.MDI_Recv(n * n, mdi.MDI_DOUBLE, self._comm)
        hessian = np.asarray(raw, dtype=float).reshape(n, n)
        if units != _MDI_HESSIAN:
            hessian = Q_(hessian, _MDI_HESSIAN).m_as(units)
        return hessian

    def fd_hessian(self, delta=None, units=_MDI_HESSIAN):
        """The engine's own finite-difference Hessian of its gradient, as a
        (3n, 3n) array in ``units`` (default hartree/bohr^2), via the custom
        ``<FD_HESSIAN`` command (the tblite engine first, xtb_step 2026-12-21).

        The engine takes central differences of its gradient at the current
        coordinates, every displaced point's SCF started from the reference
        structure's, and leaves itself at the reference: one command instead of
        two or three per point over MDI (2 x 3n points), whose round trips cost
        more than a cheap engine's gradients (Design 2026-12-21). It is a
        numerical Hessian: ``<HESSIAN`` stays for analytic ones (:meth:`hessian`).
        A point whose SCF did not converge gives NaN in its column, and NaN as its
        energy in :meth:`fd_energies`.

        Parameters
        ----------
        delta : float, optional
            The displacement, bohr (``>FD_DELTA``); the engine's default (0.01)
            if not given.
        units : str

        Raises
        ------
        NotImplementedError
            If the engine has no ``<FD_HESSIAN``: finite-difference :meth:`forces`
            instead.
        """
        if not self.supports("<FD_HESSIAN"):
            raise NotImplementedError(
                "This MDI engine does not give its own finite-difference Hessian "
                "(<FD_HESSIAN)."
            )
        if delta is not None:
            mdi.MDI_Send_Command(">FD_DELTA", self._comm)
            mdi.MDI_Send(float(delta), 1, mdi.MDI_DOUBLE, self._comm)
        self.n_hessian_calls += 1
        n = 3 * self._natoms
        mdi.MDI_Send_Command("<FD_HESSIAN", self._comm)
        raw = mdi.MDI_Recv(n * n, mdi.MDI_DOUBLE, self._comm)
        hessian = np.asarray(raw, dtype=float).reshape(n, n)
        if units != _MDI_HESSIAN:
            hessian = Q_(hessian, _MDI_HESSIAN).m_as(units)
        return hessian

    def fd_energies(self, units=_MDI_ENERGY):
        """The energies of the displaced points of the engine's last
        :meth:`fd_hessian`, (2 x 3n,) in ``units`` (default hartree), in the order
        (coordinate j, +delta), (j, -delta); NaN for a point whose SCF did not
        converge. None if the engine does not give them (``<FD_ENERGIES``)."""
        if not self.supports("<FD_ENERGIES"):
            return None
        n = 6 * self._natoms
        mdi.MDI_Send_Command("<FD_ENERGIES", self._comm)
        raw = mdi.MDI_Recv(n, mdi.MDI_DOUBLE, self._comm)
        energies = np.asarray(raw, dtype=float).reshape(-1)
        if units != _MDI_ENERGY:
            energies = Q_(energies, _MDI_ENERGY).m_as(units)
        return energies
