#!/usr/bin/env python3
"""Cross-platform XR backend launch client.

This command-line client is a configuration-driven replacement for the rigid
start_all_shm.sh cascade.  It starts capture/host-side services first, waits for
capture streams, runs the external startup gate, and only then starts tracking
and runtime backends.

New services/backends should be added in JSON config, not hard-coded here.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
import json
import math
import os
import queue
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from .common import env_truthy, expand_path, log, registry_has_stream, registry_primary_camera_pair, registry_tcp_input
    from .config_reader import (
        ClientConfig,
        GateSpec,
        PrestartControlSpec,
        PrestartOptionSpec,
        ServiceSpec,
        WaitStream,
        default_config_dict,
        load_config,
        resolve_config_argument,
    )
    from .manual_controls import ManualControlPoller
    from .startup_rules import load_startup_rules
    from .process_manager import RunningProcess, cleanup_ble_connections, terminate_one_process_tree, terminate_running_processes
    from .tap_controls import ImuTapControlsSpec, ImuTapDetector, TapEvent, _load_capture_client
except ImportError:
    from common import env_truthy, expand_path, log, registry_has_stream, registry_primary_camera_pair, registry_tcp_input
    from config_reader import (
        ClientConfig,
        GateSpec,
        PrestartControlSpec,
        PrestartOptionSpec,
        ServiceSpec,
        WaitStream,
        default_config_dict,
        load_config,
        resolve_config_argument,
    )
    from manual_controls import ManualControlPoller
    from startup_rules import load_startup_rules
    from process_manager import RunningProcess, cleanup_ble_connections, terminate_one_process_tree, terminate_running_processes
    from tap_controls import ImuTapControlsSpec, ImuTapDetector, TapEvent, _load_capture_client

IS_POSIX = os.name == "posix"
IS_WINDOWS = os.name == "nt"

BASALT_MODE_OPTION = "--mode"
BASALT_LEGACY_MODE_FLAGS = ("--no-imu", "--vo", "--vio")
DEFAULT_CAMERA_STREAMS = ("camera0", "camera1")
CONTROLLER_IMU_ALIGNMENT_STATUS = re.compile(
    rb"^\[xr_runtime_adapter\]\[imu-alignment\] "
    rb"controller_left_acceleration_yaw_valid=(yes|no) "
    rb"controller_right_acceleration_yaw_valid=(yes|no)"
    rb"(?: controller_left_acceleration_translation_yaw_calibrated=(yes|no) "
    rb"controller_right_acceleration_translation_yaw_calibrated=(yes|no))?$"
)
CONTROLLER_IMU_CALIBRATION_PROGRESS = re.compile(
    rb"^\[xr_runtime_adapter\]\[imu-calibration\] side=(?P<side>left|right) "
    rb"yaw=[a-z_]+ translation=(?P<translation>[a-z_]+)(?: [a-z_]+=[a-z0-9.+/-]+)*$"
)
CONTROLLER_IMU_GYRO_FLAGS = re.compile(
    rb"\bcontroller_(left|right)_imu_data_flags=(\d+)\b"
)


class StartupGateFailure(RuntimeError):
    def __init__(self, message: str, *, producer_failed: bool = False) -> None:
        super().__init__(message)
        self.producer_failed = producer_failed


def normalize_basalt_mode(value: str) -> str:
    mode = str(value).strip().lower()
    if mode not in ("vio", "vo"):
        raise ValueError(f"Basalt mode must be 'vio' or 'vo', got: {value!r}")
    return mode


def command_option_value(command: Sequence[str], option: str) -> Optional[str]:
    prefix = option + "="
    for index, argument in enumerate(command):
        if argument == option:
            if index + 1 < len(command):
                return str(command[index + 1])
            return None
        if argument.startswith(prefix):
            return argument[len(prefix):]
    return None


def replace_command_option(
        command: Sequence[str],
        option: str,
        value: str,
        *,
        remove_flags: Sequence[str] = (),
) -> List[str]:
    """Replace one command option while preserving unrelated arguments."""
    result: List[str] = []
    skip_next = False
    option_prefix = option + "="
    remove = set(remove_flags)
    for argument in command:
        if skip_next:
            skip_next = False
            continue
        if argument == option:
            skip_next = True
            continue
        if argument.startswith(option_prefix):
            continue
        if argument in remove:
            continue
        result.append(argument)
    result.extend([option, value])
    return result


def basalt_mode_from_command(command: Sequence[str], default: str = "vio") -> str:
    explicit = command_option_value(command, BASALT_MODE_OPTION)
    if explicit is not None:
        try:
            return normalize_basalt_mode(explicit)
        except ValueError:
            return normalize_basalt_mode(default)
    if "--no-imu" in command or "--vo" in command:
        return "vo"
    if "--vio" in command:
        return "vio"
    return normalize_basalt_mode(default)


@contextmanager
def defer_stop_signals():
    """Let the caller register a new subprocess before a signal unwinds it."""
    if not IS_POSIX or threading.current_thread() is not threading.main_thread():
        yield
        return
    handlers = {}
    pending = None

    def defer(signum, frame):
        nonlocal pending
        if pending is None:
            pending = (signum, frame)

    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            handler = signal.getsignal(signum)
            if callable(handler):
                handlers[signum] = handler
                signal.signal(signum, defer)
        yield
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        if pending is not None:
            handlers[pending[0]](*pending)


class Launcher:
    def __init__(self, cfg: ClientConfig, *, dry_run: bool = False, auto_tcp_basalt_mode: bool = True) -> None:
        self.cfg = cfg
        self.dry_run = dry_run
        self.auto_tcp_basalt_mode = auto_tcp_basalt_mode
        self._tcp_camera_only = False
        self.startup_rules = getattr(cfg, "service_startup_rules", None)
        if self.startup_rules is None:
            self.startup_rules = load_startup_rules()
        self.log_dir = Path(cfg.log_dir)
        self.running: List[RunningProcess] = []
        self.stop_requested = False
        self.control_events: "queue.Queue[TapEvent]" = queue.Queue()
        self.tap_detector: Optional[ImuTapDetector] = None
        self.manual_controls: Optional[ManualControlPoller] = None
        self._prestart_message_printed = False
        self._selected_prestart_option: Optional[PrestartOptionSpec] = None
        self._last_gate_visual_hint: Optional[Tuple[int, int]] = None
        self._last_gate_imu_hint: Optional[Tuple[int, int]] = None
        self._last_gate_hint_time_s = 0.0
        self._gate_visual_ready = False
        self._gate_imu_ready = False
        self._gate_quality_ready = False
        self._controller_imu_console_suppressed = False
        self._controller_gyro_zero_pending = False
        self._last_gate_quality_hint: Optional[Tuple[int, int, int]] = None
        self.restart_history: Dict[str, List[float]] = {}

    def fail(self, message: str) -> None:
        raise RuntimeError(message)

    def command_exists(self, command: Sequence[str]) -> bool:
        if not command:
            return False
        exe = command[0]
        if os.path.isabs(exe) or os.sep in exe or (IS_WINDOWS and "/" in exe):
            return Path(exe).exists()
        import shutil
        return shutil.which(exe) is not None

    def running_process_by_name(self, name: str) -> Optional[RunningProcess]:
        for item in self.running:
            if item.spec.name == name:
                return item
        return None

    def is_service_running(self, name: str) -> bool:
        item = self.running_process_by_name(name)
        return bool(item is not None and item.process.poll() is None)


    def print_prestart_message(self, spec: PrestartControlSpec) -> None:
        if self._prestart_message_printed or not spec.start_message:
            return
        self._prestart_message_printed = True
        print("", flush=True)
        for line in spec.start_message:
            print(line, flush=True)

    def find_prestart_option(self, spec: PrestartControlSpec, value: str) -> Optional[PrestartOptionSpec]:
        value_norm = str(value).strip().lower()
        for option in spec.options:
            names = [option.id, option.choice, option.label, *getattr(option, "aliases", [])]
            if value_norm in (str(name).strip().lower() for name in names):
                return option
        return None

    def select_prestart_option(self, spec: PrestartControlSpec) -> Optional[PrestartOptionSpec]:
        if not spec.options:
            return None
        selected = str(spec.selected_option).strip()
        if selected and selected.lower() not in ("", "prompt", "ask", "interactive"):
            option = self.find_prestart_option(spec, selected)
            if option is None:
                self.fail(f"Unknown prestart option {selected!r}")
            return option
        if not spec.prompt or not sys.stdin.isatty():
            option = self.find_prestart_option(spec, spec.default_option)
            return option or spec.options[0]

        default_option = self.find_prestart_option(spec, spec.default_option) or spec.options[0]
        while True:
            print("", flush=True)
            if spec.title:
                print(spec.title, flush=True)
            print(spec.prompt_message, flush=True)
            for option in spec.options:
                suffix = f" - {option.description}" if option.description else ""
                print(f"  {option.choice} - {option.label}{suffix}", flush=True)
            raw = input(f"Enter choice [{default_option.choice}]: ").strip()
            if not raw:
                raw = default_option.choice
            option = self.find_prestart_option(spec, raw)
            if option is not None:
                return option
            valid = ", ".join(option.choice for option in spec.options)
            print(f"Invalid choice. Use one of: {valid}.", flush=True)

    def wait_prestart_readiness(self, name: str, log_path: Path, patterns: Sequence[str], timeout_s: float, min_alive_s: float, status_interval_s: float, *, startup_rule: Optional[str] = None) -> None:
        if not patterns and min_alive_s <= 0.0:
            return
        log(f"Waiting for {name} readiness in {log_path}")
        deadline = time.monotonic() + max(0.0, timeout_s) if timeout_s > 0.0 else None
        start = time.monotonic()
        last_status = start
        offset = 0
        rule = self.startup_rules.get(name, startup_rule)
        readback = rule.confirmation_regex if rule.enabled and patterns else None
        require_confirmation = readback is not None
        expected_values = set()
        if readback is not None and rule.match_expected_value:
            expected_values = {match.group(1) for pattern in patterns
                               for match in [readback.search(pattern)] if match is not None}

        def ready_line(line: str) -> bool:
            if readback is not None:
                match = readback.search(line)
                if match is None or (expected_values and match.group(1) not in expected_values):
                    return False
            return any(pattern in line for pattern in patterns)

        while True:
            running = self.is_service_running(name)
            if not running:
                self.print_log_tail(log_path)
                self.fail(f"{name} stopped before readiness confirmation")
            if log_path.exists():
                try:
                    text = log_path.read_text(errors="replace")
                except Exception:
                    text = ""
                if offset < len(text):
                    chunk = text[offset:]
                    offset = len(text)
                    for line in chunk.splitlines():
                        if ready_line(line):
                            log(f"OK: {name} ready: {line}")
                            return
                if patterns and any(ready_line(line) for line in text.splitlines()):
                    log(f"OK: {name} ready")
                    return
            elapsed = time.monotonic() - start
            if not require_confirmation and min_alive_s > 0.0 and elapsed >= min_alive_s:
                log(f"OK: {name} is still running after {elapsed:.1f}s; continuing without log readiness confirmation")
                return
            now = time.monotonic()
            if status_interval_s > 0.0 and now - last_status >= status_interval_s:
                size = log_path.stat().st_size if log_path.exists() else 0
                log(f"Still waiting for {name} readiness ({elapsed:.1f}s elapsed, log_size={size} bytes)")
                last_status = now
            if deadline is not None and now >= deadline:
                self.print_log_tail(log_path)
                self.fail(f"Timeout waiting for {name} readiness patterns: {list(patterns)}")
            time.sleep(0.25)

    def run_prestart_control(self) -> None:
        spec = self.cfg.prestart_control
        if spec is None or not spec.enabled:
            return
        self.print_prestart_message(spec)
        option = self._selected_prestart_option or self.select_prestart_option(spec)
        if option is None:
            return
        self._selected_prestart_option = option
        log(f"Selected prestart option: {option.id} ({option.label})")
        if option.command:
            service_name = option.service_name or option.id
            command = list(option.command)
            rule = self.startup_rules.get(service_name, option.startup_rule)
            if sys.platform.startswith("linux") and rule.enabled and rule.line_buffered_output:
                stdbuf = shutil.which("stdbuf")
                if stdbuf is None:
                    self.fail(f"{service_name} readiness needs line-buffered helper output; install coreutils (stdbuf)")
                command = [stdbuf, "-oL", "-eL", *command]
            service = ServiceSpec(
                name=service_name,
                command=command,
                enabled=True,
                optional=False,
                cwd=option.cwd or self.cfg.root_project,
                env=option.env,
                start_delay_s=0.3,
                stop_timeout_s=option.stop_timeout_s,
            )
            started = self.start_service(service)
            if self.dry_run:
                log(f"DRY-RUN wait for {service.name} readiness")
            elif started:
                self.wait_prestart_readiness(
                    service.name,
                    self.log_dir / f"{service.name}.log",
                    option.wait_log_any,
                    option.wait_timeout_s,
                    option.readiness_min_alive_s,
                    option.readiness_status_interval_s,
                    startup_rule=option.startup_rule,
                    )
        if spec.pre_capture_wait_s > 0.0:
            log(f"Waiting {spec.pre_capture_wait_s:.1f}s before starting capture_service")
            if not self.dry_run:
                time.sleep(spec.pre_capture_wait_s)

    def clean_registries(self) -> None:
        if not self.cfg.clean_registries:
            return
        log("Cleaning old registry files")
        for registry in self.cfg.registries_to_clean:
            base = Path(registry)
            candidates = [base, Path(str(base) + ".lock")]
            candidates.extend(base.parent.glob(base.name + ".tmp*"))
            for path in candidates:
                try:
                    if path.exists():
                        if self.dry_run:
                            log(f"DRY-RUN remove {path}")
                        else:
                            path.unlink()
                except FileNotFoundError:
                    pass

    def _trim_service_log(self, item: RunningProcess) -> None:
        with item.log_lock:
            if (item.limiter_stop.is_set() or not item.log_path.exists()
                    or item.log_path.stat().st_size <= self.cfg.log_max_bytes):
                return
            data = item.log_path.read_bytes()
            tail = data[-self.cfg.log_max_bytes:]
            item.log_path.write_bytes(tail)
            # Readers must shift their physical cursor past the removed prefix,
            # rather than interpreting retained history as fresh backend output.
            item.log_trimmed_bytes += len(data) - len(tail)

    def start_log_limiter(self, item: RunningProcess) -> None:
        if self.cfg.log_max_bytes <= 0:
            return

        def worker() -> None:
            while not item.limiter_stop.is_set() and item.process.poll() is None:
                try:
                    self._trim_service_log(item)
                except Exception:
                    pass
                item.limiter_stop.wait(max(0.1, self.cfg.log_trim_interval_s))

        thread = threading.Thread(target=worker, name=f"{item.spec.name}-log-limiter", daemon=True)
        thread.start()

    def popen_kwargs(self) -> Dict[str, Any]:
        if IS_POSIX:
            return {"start_new_session": True}
        if IS_WINDOWS:
            return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
        return {}

    def forward_controller_imu_status(self, item: RunningProcess) -> None:
        """Follow alignment transitions and throttled calibration progress."""
        pending = b""
        last_status = None
        last_ready = (False, False)
        translation_disabled = set()
        last_gyro_ready = {}
        trimmed_bytes_seen = 0
        try:
            with item.log_path.open("rb") as source:
                while not item.limiter_stop.is_set():
                    with getattr(item, "log_lock", nullcontext()):
                        trimmed_bytes = getattr(item, "log_trimmed_bytes", 0)
                        if trimmed_bytes != trimmed_bytes_seen:
                            offset = source.tell() - (trimmed_bytes - trimmed_bytes_seen)
                            source.seek(max(0, offset))
                            if offset < 0:
                                # The reader fell behind the retained tail.
                                pending = b""
                                last_status = None
                                last_ready = (False, False)
                                translation_disabled.clear()
                            trimmed_bytes_seen = trimmed_bytes
                        if os.fstat(source.fileno()).st_size < source.tell():
                            # Also tolerate external truncation without limiter metadata.
                            source.seek(0)
                            pending = b""
                        chunk = source.read(64 * 1024)
                    if chunk:
                        lines = (pending + chunk).split(b"\n")
                        pending = lines.pop()
                        # A partial verbose frame never grows without bound.
                        if len(pending) > 16 * 1024:
                            pending = pending[-16 * 1024:]
                        console_updated = False
                        for line in lines:
                            if self._controller_imu_console_suppressed:
                                last_status = None
                                last_ready = (False, False)
                                translation_disabled.clear()
                                last_gyro_ready.clear()
                                continue
                            line = line.rstrip(b"\r")
                            if b"controller IMU state reset: reason=transport_discontinuity" in line:
                                last_gyro_ready.clear()
                                self._controller_gyro_zero_pending = True
                            if line.startswith(b"[xr_runtime_adapter] frame="):
                                previous_both = all(last_gyro_ready.get(side) is True
                                                    for side in (b"left", b"right"))
                                for side, flags in CONTROLLER_IMU_GYRO_FLAGS.findall(line):
                                    if b"controller_" + side + b"_connected=yes" not in line:
                                        last_gyro_ready.pop(side, None)
                                        continue
                                    ready = bool(int(flags) & 32) and bool(int(flags) & 8)
                                    if last_gyro_ready.get(side) is ready:
                                        continue
                                    last_gyro_ready[side] = ready
                                    label = side.decode("ascii").capitalize()
                                    log(f"{label} controller gyroscope zeroed." if ready else
                                        f"{label} controller: keep it still on a stable surface while the gyroscope is zeroed.",
                                        color="green" if ready else "yellow")
                                    console_updated = True
                                if not previous_both and all(last_gyro_ready.get(side) is True
                                                           for side in (b"left", b"right")):
                                    log("Both controller gyroscopes zeroed. Take the controllers in your hands and continue optical calibration.",
                                        color="green")
                                    console_updated = True
                                continue
                            match = CONTROLLER_IMU_ALIGNMENT_STATUS.fullmatch(line)
                            if match is not None and match.groups() != last_status:
                                last_status = match.groups()
                                log(line.decode("ascii").rstrip())
                                # A ready fit is not yet a confirmed calibration.
                                # Older runtimes report only the two yaw flags.
                                ready = tuple(
                                    last_status[index] == b"yes" and (
                                        last_status[index + 2] in (None, b"yes") or
                                        side in translation_disabled
                                    )
                                    for index, side in enumerate((b"left", b"right"))
                                )
                                if any(current and not previous
                                       for current, previous in zip(ready, last_ready)):
                                    label = ("Both controllers" if all(ready) else
                                             "Left controller" if ready[0] else "Right controller")
                                    log(f"{label} calibrated. IMU prediction is active.", color="green")
                                last_ready = ready
                                console_updated = True
                            else:
                                progress = CONTROLLER_IMU_CALIBRATION_PROGRESS.fullmatch(line)
                                if progress is None:
                                    continue
                                side = progress.group("side")
                                if (last_gyro_ready.get(side) is False or
                                        (self._controller_gyro_zero_pending and
                                         last_gyro_ready.get(side) is not True)):
                                    continue
                                if last_ready[0 if side == b"left" else 1]:
                                    # Completion owns the side until a fresh
                                    # alignment status actually resets it.
                                    continue
                                # Runtime already limits this to one line per
                                # pending side every three seconds. A repeated
                                # reason is useful when the user must act.
                                log(line.decode("ascii"))
                                if progress.group("translation") == b"disabled":
                                    translation_disabled.add(side)
                                log(
                                    f"Calibrating {side.decode('ascii')} controller: keep the hand and controller "
                                    "visible to the cameras and keep your head steady. Gently move the controller "
                                    "10-20 cm forward/back or side to side, with clear starts and stops. "
                                    "Avoid fast wrist rotations. Continue until calibration is confirmed.",
                                    color="yellow",
                                )
                                console_updated = True
                        if console_updated and self.manual_controls is not None and not self.manual_controls.stop_requested:
                            self.manual_controls.redraw_prompt()
                        continue
                    if item.limiter_stop.is_set() or item.process.poll() is not None:
                        return
                    item.limiter_stop.wait(0.1)
        except OSError as exc:
            log(f"[xr_client][WARN] cannot follow controller IMU status: {exc}")

    def start_service(self, spec: ServiceSpec) -> bool:
        if not spec.enabled:
            log(f"Skipping {spec.name}: disabled")
            return False
        if not spec.command:
            if spec.optional:
                log(f"Skipping {spec.name}: empty optional command")
                return False
            self.fail(f"{spec.name} command is empty")
        if not self.dry_run and not self.command_exists(spec.command):
            if spec.optional:
                log(f"Skipping {spec.name}: optional executable not found: {spec.command[0]}")
                return False
            self.fail(f"{spec.name} executable not found: {spec.command[0]}")

        log_path = self.log_dir / f"{spec.name}.log"
        log(f"Starting {spec.name}")
        log(f"  log: {log_path}")
        log(f"  cmd: {' '.join(spec.command)}")
        if self.dry_run:
            return True

        env = os.environ.copy()
        env.update(spec.env)
        if spec.name in ("basalt_vio", "mercury_hand_tracking"):
            transport = env.get("TRANSPORT", "shm")
            registry = env.get("CAPTURE_REGISTRY", "/tmp/capture_service_streams.json")
            if spec.name == "basalt_vio":
                transport = env.get("BASALT_TRANSPORT", transport)
            else:
                registry = env.get("REGISTRY", registry)
            if (command_option_value(spec.command, "--transport") or transport) == "shm":
                pair = registry_primary_camera_pair(registry)
                if pair:
                    for key, stream in zip(("CAM0_STREAM", "CAM1_STREAM"), pair):
                        if not env.get(key):
                            env[key] = stream
                    if spec.name == "mercury_hand_tracking":
                        env["REGISTRY"] = registry
        if spec.name == "frame_body_tracking":
            basalt = self.service_spec_by_name("basalt_vio")
            if basalt is not None:
                default_mode = basalt.env.get("BASALT_MODE", env.get("BASALT_MODE", "vio"))
                env["BASALT_MODE"] = basalt_mode_from_command(basalt.command, default_mode)
                if "BASALT_CALIB" in basalt.env and "BASALT_CALIB" not in spec.env:
                    env["BASALT_CALIB"] = basalt.env["BASALT_CALIB"]
        # The limiter truncates the same inode while the child keeps its fd.
        # Append mode makes subsequent child writes follow the new EOF instead
        # of creating a sparse NUL-filled gap at the old file offset.
        log_file = log_path.open("ab", buffering=0)
        log_file.truncate(0)
        with defer_stop_signals():
            ble_cleanup_file = None
            try:
                if sys.platform.startswith("linux") and spec.name == "override_controller":
                    fd, name = tempfile.mkstemp(prefix="xr-gate-gearvr-", suffix=".cleanup")
                    os.close(fd)
                    ble_cleanup_file = Path(name)
                    env["OVERRIDE_CONTROLLER_BLE_CLEANUP_FILE"] = name
                proc = subprocess.Popen(
                    spec.command,
                    cwd=spec.cwd or self.cfg.root_project,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    **self.popen_kwargs(),
                )
            except Exception:
                log_file.close()
                if ble_cleanup_file is not None:
                    ble_cleanup_file.unlink(missing_ok=True)
                raise

            item = RunningProcess(spec=spec, process=proc, log_path=log_path, log_file=log_file,
                                  ble_cleanup_file=ble_cleanup_file)
            self.running.append(item)
        if spec.name == "override_controller":
            self._controller_imu_console_suppressed = False
            self._controller_gyro_zero_pending = True
            log("Keep IMU controllers still on a stable surface until their gyroscopes are zeroed.", color="yellow")
        if spec.name == "xr_runtime_adapter":
            threading.Thread(
                target=self.forward_controller_imu_status,
                args=(item,),
                name="controller-imu-status",
                daemon=True,
            ).start()
        time.sleep(spec.start_delay_s)
        if proc.poll() is not None:
            self.print_log_tail(log_path)
            self.fail(f"{spec.name} exited immediately with code {proc.returncode}")
        if spec.name == "basalt_vio":
            basalt_mode = basalt_mode_from_command(spec.command)
            if basalt_mode == "vo":
                log(
                    "IMPORTANT: Basalt stereo VO is initializing. Look at a textured "
                    "scene and gently rotate your head for a couple of seconds. "
                    "Avoid fast turns, shaking, or large movements.",
                    color="red",
                )
            else:
                log(
                    "IMPORTANT: Basalt VIO is initializing. Keep the headset steady "
                    "until IMU initialization completes, then move gently.",
                    color="red",
                )
        self.start_log_limiter(item)
        return True

    def print_log_tail(self, path: Path, lines: int = 80) -> None:
        try:
            if not path.exists():
                return
            print(f"----- tail: {path} -----", file=sys.stderr)
            content = path.read_text(errors="replace").splitlines()[-lines:]
            for line in content:
                print(line, file=sys.stderr)
            print("-----------------------", file=sys.stderr)
        except Exception:
            pass

    def is_running(self, name: str) -> bool:
        for item in self.running:
            if item.spec.name == name:
                return item.process.poll() is None
        return False

    @staticmethod
    def resolve_capture_wait(producer_name: str, wait: WaitStream) -> WaitStream:
        if producer_name == "capture_service" and wait.stream in DEFAULT_CAMERA_STREAMS:
            pair = registry_primary_camera_pair(wait.registry)
            if pair:
                return replace(wait, stream=pair[DEFAULT_CAMERA_STREAMS.index(wait.stream)])
        return wait

    def wait_stream(self, producer_name: str, wait: WaitStream) -> None:
        log(f"Waiting for stream '{wait.stream}' in {wait.registry}")
        start = time.monotonic()
        capture = self.running_process_by_name("capture_service") if producer_name != "capture_service" else None
        while True:
            if capture is not None and capture.process.poll() is not None:
                self.print_log_tail(capture.log_path)
                self.fail(f"capture_service stopped while waiting for '{wait.stream}'")
            if not self.is_running(producer_name):
                for item in self.running:
                    if item.spec.name == producer_name:
                        self.print_log_tail(item.log_path)
                self.fail(f"{producer_name} stopped before stream '{wait.stream}' appeared")
            resolved = self.resolve_capture_wait(producer_name, wait)
            if registry_has_stream(resolved.registry, resolved.stream):
                log(f"OK: stream '{resolved.stream}' is registered")
                return
            if time.monotonic() - start >= wait.timeout_s:
                for item in self.running:
                    if item.spec.name == producer_name:
                        self.print_log_tail(item.log_path)
                self.fail(f"Timeout waiting for stream '{resolved.stream}' in {resolved.registry}")
            time.sleep(0.25)

    def wait_for_stream_activity(self, spec: ServiceSpec, waits: Sequence[WaitStream]) -> None:
        """Require sustained fresh samples and synchronized camera pairs."""
        if spec.stream_activity_timeout_s <= 0.0 or not waits:
            return
        CaptureClient = _load_capture_client(self.cfg.root_project)
        clients: Dict[str, Any] = {}
        pending: Dict[Tuple[str, str], int] = {}
        stereo_readers: Dict[str, Any] = {}
        stable_s = max(0.0, spec.stream_activity_stable_s)
        stable_since: Optional[float] = None
        last_good: Optional[float] = None
        pair = None
        try:
            for wait in waits:
                if wait.registry not in clients:
                    streams = [item.stream for item in waits if item.registry == wait.registry]
                    clients[wait.registry] = CaptureClient.from_shm_registry(wait.registry, required_streams=streams)
                pending[(wait.registry, wait.stream)] = clients[wait.registry].latest_sequence(wait.stream)
            if stable_s > 0.0:
                from capture_client import StereoPairReader
                gate = getattr(self.cfg, "gate", None)
                delta_ms = command_option_value(gate.command, "--stereo-max-delta-ms") if gate else None
                max_delta_ns = int(float(delta_ms if delta_ms is not None else 1.0) * 1_000_000)
                for registry, client in clients.items():
                    infos = client.list_streams()
                    cameras = [wait.stream for wait in waits if wait.registry == registry
                               and str(infos[wait.stream].kind).upper() in ("IMAGE", "1")]
                    if len(cameras) == 2:
                        stereo_readers[registry] = StereoPairReader(client, cameras[0], cameras[1],
                                                                  max_timestamp_delta_ns=max_delta_ns)
            log(f"Waiting for fresh data from {spec.name}: {', '.join(wait.stream for wait in waits)}")
            if stable_s > 0.0:
                log(f"Waiting for {stable_s:.1f}s of stable capture data"
                    + (" and synchronized stereo pairs" if stereo_readers else ""))
            deadline = time.monotonic() + spec.stream_activity_timeout_s
            sequences = dict(pending)
            while True:
                if not self.is_running(spec.name):
                    self.fail(f"{spec.name} stopped before fresh stream data arrived")
                missing = []
                current = {}
                for key, sequence in sequences.items():
                    registry, stream = key
                    current[key] = clients[registry].latest_sequence(stream)
                    if current[key] <= sequence:
                        missing.append(stream)
                pairs_ready = True
                for reader in stereo_readers.values():
                    pair = reader.read_next_pair(timeout_s=0.05, copy_payload=False)
                    if pair is None:
                        pairs_ready = False
                    pair = None
                now = time.monotonic()
                if not missing and pairs_ready:
                    if stable_since is None or (last_good is not None and now - last_good > 0.5):
                        stable_since = now
                    last_good = now
                    sequences = current
                    if now - stable_since >= stable_s:
                        log(f"OK: {spec.name} streams are producing fresh data"
                            + (f"; stable for {stable_s:.1f}s" if stable_s > 0.0 else "")
                            + (", stereo synchronized" if stereo_readers else ""))
                        return
                elif last_good is not None and now - last_good > 0.5:
                    stable_since = None
                if time.monotonic() >= deadline:
                    detail = ", ".join(missing) if missing else "stereo synchronization/stability"
                    log(f"Capture readiness timeout: sequences={current}; stable_for="
                        f"{0.0 if stable_since is None else now - stable_since:.2f}s")
                    self.fail(f"{spec.name} has no fresh data on streams: {detail}")
                time.sleep(0.05)
        finally:
            pair = None
            for client in clients.values():
                client.close()

    def wait_for_tcp_capture(self, spec: ServiceSpec, registry: str) -> Optional[Dict[str, Any]]:
        status = registry_tcp_input(registry)
        self._tcp_camera_only = False
        if status is None:
            return None
        log("Waiting for TCP capture input")
        basalt = self.service_spec_by_name("basalt_vio")
        while self.is_running(spec.name):
            if status is not None and (not status.get("camera") or status.get("stereo_ready")):
                available = status.get("imu_available")
                if isinstance(available, bool):
                    self._tcp_camera_only = not available
                    mode = self.configured_basalt_mode()
                    if basalt is not None and status.get("camera") and self.auto_tcp_basalt_mode:
                        mode = "vio" if available else "vo"
                    if basalt is not None and basalt.enabled and mode == "vio" and not available:
                        self.fail("Basalt VIO requires IMU samples, but TCP capture has no IMU")
                    needs_imu = mode == "vio" and available and not getattr(spec, "no_imu", False)
                    if not needs_imu or status.get("imu_ready"):
                        if basalt is not None and status.get("camera") and self.auto_tcp_basalt_mode:
                            apply_basalt_mode(self.cfg, mode)
                            log(f"Basalt mode from TCP input: {mode}")
                        return status
            time.sleep(0.1)
            status = registry_tcp_input(registry)
        self.fail(f"{spec.name} stopped while waiting for TCP capture input")

    def wait_for_service_streams(self, spec: ServiceSpec) -> None:
        imu_stream_names = {"imu0"}
        for env_name in ("IMU_STREAM", "CAPTURE_IMU_STREAM"):
            configured = str(spec.env.get(env_name, "")).strip()
            if configured:
                imu_stream_names.add(configured)

        camera_wait = None
        if not self.dry_run and spec.name == "capture_service":
            camera_wait = next((wait for wait in spec.wait_streams if wait.stream in DEFAULT_CAMERA_STREAMS), None)
            if camera_wait is not None:
                self.wait_stream(spec.name, camera_wait)
                status = self.wait_for_tcp_capture(spec, camera_wait.registry)
                if status is not None and isinstance(status.get("imu_stream"), str):
                    imu_stream_names.add(status["imu_stream"])

        basalt_vo = self.configured_basalt_mode() == "vo"

        def skip_reason(wait: WaitStream) -> Optional[str]:
            if wait.stream not in imu_stream_names:
                return None
            if bool(getattr(spec, "no_imu", False)):
                return "no_imu=true"
            if basalt_vo:
                return "Basalt mode=vo"
            if spec.name == "capture_service" and self._tcp_camera_only:
                return "TCP capture has no IMU"
            return None

        if self.dry_run:
            for wait in spec.wait_streams:
                reason = skip_reason(wait)
                if reason:
                    log(
                        f"DRY-RUN skip stream '{wait.stream}' for {spec.name}: "
                        f"{reason}"
                    )
                    continue
                log(f"DRY-RUN wait for stream '{wait.stream}' in {wait.registry}")
            if spec.ready_message:
                log(spec.ready_message)
            return

        active_waits = []
        for wait in spec.wait_streams:
            reason = skip_reason(wait)
            if reason:
                log(
                    f"Skipping stream '{wait.stream}' for {spec.name}: "
                    f"{reason}"
                )
                continue
            if wait is not camera_wait:
                self.wait_stream(spec.name, wait)
            active_waits.append(self.resolve_capture_wait(spec.name, wait))
        self.wait_for_stream_activity(spec, active_waits)
        if spec.ready_message:
            log(spec.ready_message)

    def start_service_with_gate_recovery(self, spec: ServiceSpec) -> bool:
        """Retry device startup failures as well as failures of the quality check."""
        gate = self.cfg.gate
        recover = bool(gate and gate.enabled and spec.name in gate.restart_services_on_failure)
        max_attempts = max(1, gate.max_attempts) if recover else 1
        for attempt in range(1, max_attempts + 1):
            try:
                started = self.start_service(spec)
                if started:
                    self.wait_for_service_streams(spec)
                return started
            except (RuntimeError, OSError) as exc:
                if not recover:
                    raise
                self.print_log_tail(self.log_dir / f"{spec.name}.log", lines=40)
                self.stop_service_names([spec.name])
                self.clean_registry_paths(gate.restart_clean_registries)
                if attempt >= max_attempts:
                    raise
                log(
                    f"Startup recovery: {spec.name} is not ready ({exc}); "
                    f"waiting for device reconnect before retry ({attempt}/{max_attempts})",
                    color="yellow",
                )
                time.sleep(max(0.0, gate.restart_backoff_s))
        return False


    def _describe_control_action(self, event_name: str, action: Dict[str, Any]) -> str:
        description = str(action.get("description") or "").strip()
        if description:
            return description
        action_type = str(action.get("type", "none"))
        if action_type == "restart_services":
            services = ", ".join(self._service_names_from_action(action))
            return f"Restart services: {services}" if services else "Restart configured services"
        if action_type == "toggle_service":
            service = str(action.get("service") or "")
            return f"Start/stop {service}" if service else "Start/stop configured service"
        if action_type == "toggle_service_command_flag":
            service = str(action.get("service") or "")
            flag = str(action.get("flag") or "")
            if service and flag:
                return f"Restart {service} and toggle {flag}"
            return "Restart a service and toggle a command-line flag"
        if action_type == "toggle_service_command_mode":
            service = str(action.get("service") or "")
            option = str(action.get("option") or BASALT_MODE_OPTION)
            if service:
                return f"Restart {service} and switch {option}"
            return "Restart a service and switch a command-line mode"
        if action_type == "toggle_exclusive_services":
            primary = str(action.get("primary_service") or action.get("sixdof_service") or "primary")
            secondary = str(action.get("secondary_service") or action.get("threedof_service") or "secondary")
            return f"Switch between {primary} and {secondary}"
        if action_type == "recenter_3dof":
            return "Recenter the 3DoF yaw origin"
        if action_type in ("toggle_imu_tap_controls", "toggle_shake_controls"):
            return "Enable/disable IMU tap controls for this session"
        if action_type == "external_command":
            return "Run configured external command"
        if action_type in ("none", "noop", "no-op"):
            return "No operation"
        return action_type

    def log_imu_tap_actions(self, controls: ImuTapControlsSpec) -> None:
        actions = controls.actions or {}
        imu_actions = [(name, action) for name, action in sorted(actions.items()) if not name.startswith("manual-")]
        manual_actions = [(name, action) for name, action in sorted(actions.items()) if name.startswith("manual-")]

        log("Configured IMU tap actions:")
        if not imu_actions:
            log("  none")
        for name, action in imu_actions:
            log(f"  {name}: {self._describe_control_action(name, action)}")

        if manual_actions:
            log("Configured manual control actions:")
            for name, action in manual_actions:
                log(f"  {name}: {self._describe_control_action(name, action)}")

    def start_imu_tap_controls(self) -> None:
        controls = self.cfg.imu_tap_controls
        if controls is None or not controls.enabled:
            log("IMU tap controls disabled")
            return
        if self.tap_detector is not None:
            log("IMU tap controls already enabled")
            return
        if self.dry_run:
            log("DRY-RUN start IMU tap controls")
            self.log_imu_tap_actions(controls)
            return
        self.tap_detector = ImuTapDetector(controls, self.cfg.root_project, self.control_events, logger=log)
        self.tap_detector.start()
        log(
            "IMU tap controls enabled: "
            f"threshold={controls.detector.tap_accel_threshold} "
            f"double={controls.detector.double_min_interval_ms}-{controls.detector.double_max_interval_ms}ms "
            f"triple={controls.detector.triple_min_interval_ms}-{controls.detector.triple_max_interval_ms}ms "
            f"quadruple={controls.detector.quadruple_min_interval_ms}-{controls.detector.quadruple_max_interval_ms}ms "
            f"cooldown={controls.detector.cooldown_ms}ms"
        )
        self.log_imu_tap_actions(controls)

    def stop_imu_tap_controls(self) -> None:
        if self.tap_detector is None:
            log("IMU tap controls already disabled")
            return
        self.tap_detector.stop()
        self.tap_detector = None
        log("IMU tap controls disabled for this session")

    def service_spec_by_name(self, name: str) -> Optional[ServiceSpec]:
        for spec in self.pre_gate_services_iter() + self.post_gate_services_iter() + self.foreground_services_iter():
            if spec.name == name:
                return spec
        return None

    def pre_gate_services_iter(self) -> List[ServiceSpec]:
        return list(self.cfg.pre_gate_services)

    def post_gate_services_iter(self) -> List[ServiceSpec]:
        return list(self.cfg.post_gate_services)

    def foreground_services_iter(self) -> List[ServiceSpec]:
        return list(self.cfg.foreground_services)

    def configured_basalt_mode(self) -> str:
        """Return the currently selected Basalt mode from the service command."""
        for spec in (
                self.pre_gate_services_iter()
                + self.post_gate_services_iter()
                + self.foreground_services_iter()
        ):
            if spec.name == "basalt_vio":
                return basalt_mode_from_command(spec.command)
        return "vio"

    def running_items_by_name(self, names: Sequence[str]) -> List[RunningProcess]:
        wanted = set(names)
        return [item for item in self.running if item.spec.name in wanted]

    def stop_service_names(self, names: Sequence[str]) -> None:
        wanted = set(names)
        items = [item for item in self.running if item.spec.name in wanted]
        if not items:
            log(f"No running services to stop for: {', '.join(names)}")
            return
        log(f"Stopping services: {', '.join(item.spec.name for item in items)}")
        suppress_controller = "override_controller" in wanted
        if suppress_controller:
            self._controller_imu_console_suppressed = True
        if not terminate_running_processes(items, log_fn=log):
            if suppress_controller:
                self._controller_imu_console_suppressed = False
            self.fail(f"Services did not stop: {', '.join(names)}")
        self.running = [item for item in self.running if item.spec.name not in wanted]
        log(f"Stopped services: {', '.join(names)}")

    def clean_registry_paths(self, paths: Sequence[str]) -> None:
        if not paths:
            return
        log("Cleaning selected registry files")
        for registry in paths:
            expanded = expand_path(str(registry), self.cfg.root_project)
            base = Path(expanded)
            candidates = [base, Path(str(base) + ".lock")]
            candidates.extend(base.parent.glob(base.name + ".tmp*"))
            for path in candidates:
                try:
                    if path.exists():
                        log(f"  remove {path}")
                        path.unlink()
                except FileNotFoundError:
                    pass

    def _event_prefix(self, event: TapEvent) -> str:
        return "[manual]" if event.side == "manual" or event.name.startswith("manual-") else "[imu_tap]"

    def _service_names_from_action(self, action: Dict[str, Any], key: str = "services") -> List[str]:
        raw = action.get(key, [])
        if isinstance(raw, str):
            return [raw]
        return [str(x) for x in raw]

    def remove_registry_streams(self, registry: str, streams: Sequence[str]) -> None:
        stream_names = {str(x) for x in streams if str(x)}
        if not stream_names:
            return
        path = Path(expand_path(str(registry), self.cfg.root_project))
        if self.dry_run:
            log(f"DRY-RUN remove streams {sorted(stream_names)} from {path}")
            return
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return
        except Exception as exc:
            log(f"[xr_control][WARN] cannot read registry {path}: {exc}")
            return

        changed = False

        def remove_from_obj(obj: Any) -> Any:
            nonlocal changed
            if isinstance(obj, dict):
                for stream in list(stream_names):
                    if stream in obj:
                        obj.pop(stream, None)
                        changed = True
                streams_obj = obj.get("streams")
                if isinstance(streams_obj, dict):
                    for stream in list(stream_names):
                        if stream in streams_obj:
                            streams_obj.pop(stream, None)
                            changed = True
                elif isinstance(streams_obj, list):
                    before = len(streams_obj)
                    obj["streams"] = [
                        item for item in streams_obj
                        if not (
                                isinstance(item, dict)
                                and any(item.get(k) in stream_names for k in ("stream", "stream_id", "stream_name", "name", "id"))
                        )
                    ]
                    changed = changed or len(obj["streams"]) != before
                for key, value in list(obj.items()):
                    obj[key] = remove_from_obj(value)
                return obj
            if isinstance(obj, list):
                before = len(obj)
                filtered = []
                for item in obj:
                    if isinstance(item, dict) and any(item.get(k) in stream_names for k in ("stream", "stream_id", "stream_name", "name", "id")):
                        changed = True
                        continue
                    filtered.append(remove_from_obj(item))
                changed = changed or len(filtered) != before
                return filtered
            return obj

        data = remove_from_obj(data)
        if not changed:
            return
        tmp = path.with_name(path.name + ".tmp.xr_client")
        try:
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            tmp.replace(path)
            log(f"Removed streams {sorted(stream_names)} from {path}")
        except Exception as exc:
            log(f"[xr_control][WARN] cannot update registry {path}: {exc}")
            try:
                tmp.unlink()
            except Exception:
                pass

    def clean_stream_entries(self, items: Sequence[Dict[str, Any]]) -> None:
        for item in items or []:
            registry = item.get("registry")
            streams = item.get("streams", [])
            if isinstance(streams, str):
                streams = [streams]
            if registry:
                self.remove_registry_streams(str(registry), [str(x) for x in streams])

    def _start_service_by_name_for_action(self, name: str, event: TapEvent, *, wait_streams: bool = True) -> bool:
        prefix = self._event_prefix(event)
        spec = self.service_spec_by_name(name)
        if spec is None:
            log(f"{prefix}[WARN] no service spec named {name!r}")
            return False
        if self.is_service_running(name):
            log(f"{prefix} {name} is already running")
            return True
        try:
            started = self.start_service(spec)
            if started and wait_streams:
                self.wait_for_service_streams(spec)
            return started
        except Exception as exc:
            if spec.optional:
                log(f"{prefix}[WARN] optional service {name} failed to start: {exc}")
                self.stop_service_names([name])
                return False
            raise

    def restart_services_action(self, action: Dict[str, Any], event: TapEvent) -> None:
        prefix = self._event_prefix(event)
        service_names = self._service_names_from_action(action)
        if not service_names:
            log(f"{prefix} action {event.name}: restart_services has empty services list")
            return
        if bool(action.get("running_only", False)):
            service_names = [name for name in service_names if self.is_service_running(name)]
        if not service_names:
            log(f"{prefix} action {event.name}: no matching running services to restart")
            return
        log(f"{prefix} action {event.name}: restart services {service_names}")
        self.stop_service_names(service_names)
        self.clean_registry_paths([str(x) for x in action.get("clean_registries", [])])
        self.clean_stream_entries([dict(x) for x in action.get("clean_streams", [])])
        if bool(action.get("run_gate", False)):
            self.run_gate(self.cfg.gate)
        wait_streams = bool(action.get("wait_streams", True))
        for name in service_names:
            self._start_service_by_name_for_action(name, event, wait_streams=wait_streams)
        log(f"{prefix} action {event.name}: restart complete")

    def toggle_service_action(self, action: Dict[str, Any], event: TapEvent) -> None:
        prefix = self._event_prefix(event)
        service_name = str(action.get("service") or "")
        if not service_name:
            log(f"{prefix} action {event.name}: toggle_service has empty service")
            return
        if self.is_service_running(service_name):
            log(f"{prefix} action {event.name}: stop {service_name}")
            self.stop_service_names([service_name])
            self.clean_registry_paths([str(x) for x in action.get("clean_registries_on_stop", [])])
            self.clean_stream_entries([dict(x) for x in action.get("clean_streams_on_stop", [])])
            return
        log(f"{prefix} action {event.name}: start {service_name}")
        self.clean_registry_paths([str(x) for x in action.get("clean_registries_on_start", [])])
        self.clean_stream_entries([dict(x) for x in action.get("clean_streams_on_start", [])])
        self._start_service_by_name_for_action(service_name, event, wait_streams=bool(action.get("wait_streams", True)))

    def _apply_service_env_overrides(self, spec: ServiceSpec, values: Any) -> None:
        if not isinstance(values, dict):
            return
        for raw_key, raw_value in values.items():
            key = str(raw_key)
            if raw_value is None:
                spec.env.pop(key, None)
            else:
                spec.env[key] = expand_path(str(raw_value), self.cfg.root_project)

    def toggle_service_command_flag_action(self, action: Dict[str, Any], event: TapEvent) -> None:
        """Toggle one command flag and restart the selected service when active.

        The service spec is mutated only for the current xr_client session. If
        the service is stopped, the selected mode is remembered for its next
        start without implicitly switching away from another tracking backend.
        """
        prefix = self._event_prefix(event)
        service_name = str(action.get("service") or "")
        flag = str(action.get("flag") or "")
        if not service_name or not flag:
            log(f"{prefix} action {event.name}: toggle_service_command_flag requires service and flag")
            return

        spec = self.service_spec_by_name(service_name)
        if spec is None:
            log(f"{prefix}[WARN] no service spec named {service_name!r}")
            return

        flag_is_present = flag in spec.command
        target_flag_present = not flag_is_present
        target_label = str(
            action.get("flag_present_label" if target_flag_present else "flag_absent_label")
            or (f"{flag} enabled" if target_flag_present else f"{flag} disabled")
        )
        was_running = self.is_service_running(service_name)
        old_command = list(spec.command)
        old_env = dict(spec.env)

        if was_running:
            log(f"{prefix} action {event.name}: restart {service_name} in {target_label} mode")
            self.stop_service_names([service_name])
        else:
            log(f"{prefix} action {event.name}: select {target_label} mode for {service_name}")

        if target_flag_present:
            if flag not in spec.command:
                spec.command.append(flag)
            self._apply_service_env_overrides(spec, action.get("env_when_flag_present", {}))
        else:
            spec.command = [arg for arg in spec.command if arg != flag]
            self._apply_service_env_overrides(spec, action.get("env_when_flag_absent", {}))

        start_if_stopped = bool(action.get("start_if_stopped", False))
        if not was_running and not start_if_stopped:
            log(
                f"{prefix} action {event.name}: {service_name} is not running; "
                f"the next start will use {target_label} mode"
            )
            return

        clean_registries = [str(x) for x in action.get("clean_registries_before_start", [])]
        clean_streams = [dict(x) for x in action.get("clean_streams_before_start", [])]
        self.clean_registry_paths(clean_registries)
        self.clean_stream_entries(clean_streams)

        try:
            started = self._start_service_by_name_for_action(
                service_name,
                event,
                wait_streams=bool(action.get("wait_streams", True)),
            )
            if not started:
                raise RuntimeError(f"{service_name} did not start")
        except Exception as exc:
            # Remove a failed child entry, restore the previous spec, and try to
            # recover the old tracking mode instead of leaving the HMD without
            # a pose producer after a manual mode switch.
            self.stop_service_names([service_name])
            spec.command = old_command
            spec.env = old_env
            log(
                f"{prefix}[WARN] failed to start {service_name} in {target_label} mode: {exc}; "
                "restoring the previous mode"
            )
            if was_running:
                self.clean_registry_paths(clean_registries)
                self.clean_stream_entries(clean_streams)
                try:
                    self._start_service_by_name_for_action(
                        service_name,
                        event,
                        wait_streams=bool(action.get("wait_streams", True)),
                    )
                except Exception as restore_exc:
                    self.fail(
                        f"failed to restore {service_name} after mode switch failure: {restore_exc}"
                    )
            return

        log(f"{prefix} action {event.name}: {service_name} is running in {target_label} mode")

    def toggle_service_command_mode_action(self, action: Dict[str, Any], event: TapEvent) -> None:
        """Cycle a command option through configured values and restart a service.

        The selected value is stored only in the in-memory ServiceSpec, so a
        stopped service remembers the requested mode for its next start.
        """
        prefix = self._event_prefix(event)
        service_name = str(action.get("service") or "")
        option = str(action.get("option") or BASALT_MODE_OPTION)
        raw_values = action.get("values", ["vio", "vo"])
        values = [str(value).strip().lower() for value in raw_values if str(value).strip()]
        if not service_name or not option or len(values) < 2:
            log(
                f"{prefix} action {event.name}: toggle_service_command_mode "
                "requires service, option and at least two values"
            )
            return

        spec = self.service_spec_by_name(service_name)
        if spec is None:
            log(f"{prefix}[WARN] no service spec named {service_name!r}")
            return

        default_value = str(action.get("default_value") or values[0]).strip().lower()
        current_value = command_option_value(spec.command, option)
        if current_value is None and service_name == "basalt_vio":
            current_value = basalt_mode_from_command(spec.command, default_value)
        current_value = str(current_value or default_value).strip().lower()
        if current_value not in values:
            current_value = default_value if default_value in values else values[0]

        target_index = (values.index(current_value) + 1) % len(values)
        target_value = values[target_index]
        labels = action.get("labels", {})
        if not isinstance(labels, dict):
            labels = {}
        target_label = str(labels.get(target_value) or target_value)

        remove_flags_raw = action.get("remove_flags", [])
        if not isinstance(remove_flags_raw, list):
            remove_flags_raw = []
        remove_flags = [str(value) for value in remove_flags_raw]

        was_running = self.is_service_running(service_name)
        old_command = list(spec.command)
        old_env = dict(spec.env)

        if was_running:
            log(f"{prefix} action {event.name}: restart {service_name} in {target_label} mode")
            self.stop_service_names([service_name])
        else:
            log(f"{prefix} action {event.name}: select {target_label} mode for {service_name}")

        spec.command = replace_command_option(
            spec.command,
            option,
            target_value,
            remove_flags=remove_flags,
        )

        env_by_value = action.get("env_by_value", {})
        if isinstance(env_by_value, dict):
            self._apply_service_env_overrides(spec, env_by_value.get(target_value, {}))

        start_if_stopped = bool(action.get("start_if_stopped", False))
        if not was_running and not start_if_stopped:
            log(
                f"{prefix} action {event.name}: {service_name} is not running; "
                f"the next start will use {target_label} mode"
            )
            return

        clean_registries = [str(x) for x in action.get("clean_registries_before_start", [])]
        clean_streams = [dict(x) for x in action.get("clean_streams_before_start", [])]
        self.clean_registry_paths(clean_registries)
        self.clean_stream_entries(clean_streams)

        try:
            started = self._start_service_by_name_for_action(
                service_name,
                event,
                wait_streams=bool(action.get("wait_streams", True)),
            )
            if not started:
                raise RuntimeError(f"{service_name} did not start")
        except Exception as exc:
            self.stop_service_names([service_name])
            spec.command = old_command
            spec.env = old_env
            log(
                f"{prefix}[WARN] failed to start {service_name} in {target_label} mode: "
                f"{exc}; restoring the previous mode"
            )
            if was_running:
                self.clean_registry_paths(clean_registries)
                self.clean_stream_entries(clean_streams)
                try:
                    self._start_service_by_name_for_action(
                        service_name,
                        event,
                        wait_streams=bool(action.get("wait_streams", True)),
                    )
                except Exception as restore_exc:
                    self.fail(
                        f"failed to restore {service_name} after mode switch failure: "
                        f"{restore_exc}"
                    )
            return

        log(f"{prefix} action {event.name}: {service_name} is running in {target_label} mode")

    def toggle_exclusive_services_action(self, action: Dict[str, Any], event: TapEvent) -> None:
        prefix = self._event_prefix(event)
        primary = str(action.get("primary_service") or action.get("sixdof_service") or "basalt_vio")
        secondary = str(action.get("secondary_service") or action.get("threedof_service") or "imu_3dof_backend")
        primary_running = self.is_service_running(primary)
        secondary_running = self.is_service_running(secondary)

        if secondary_running:
            stop_name = secondary
            start_name = primary
            stop_clean = [dict(x) for x in action.get("secondary_clean_streams_on_stop", [])]
            start_clean = [dict(x) for x in action.get("primary_clean_streams_on_start", [])]
            log(f"{prefix} action {event.name}: switch {secondary} -> {primary}")
        elif primary_running:
            stop_name = primary
            start_name = secondary
            stop_clean = [dict(x) for x in action.get("primary_clean_streams_on_stop", [])]
            start_clean = [dict(x) for x in action.get("secondary_clean_streams_on_start", [])]
            log(f"{prefix} action {event.name}: switch {primary} -> {secondary}")
        else:
            start_name = str(action.get("start_when_none") or secondary)
            stop_name = ""
            start_clean = [dict(x) for x in action.get("secondary_clean_streams_on_start", [])]
            stop_clean = []
            log(f"{prefix} action {event.name}: neither {primary} nor {secondary} is running; start {start_name}")

        wait_streams = bool(action.get("wait_streams", True))
        make_before_break = bool(action.get("make_before_break", True))

        if stop_name and make_before_break:
            # Do not create a pose-output gap while switching HMD backends.
            # Start the target backend, wait until its stream is registered,
            # and only then stop the old backend / remove its stream entry.
            # This prevents SteamVR from entering a grey/standby state during
            # 6DoF <-> 3DoF switching.
            self.clean_stream_entries(start_clean)
            started = self._start_service_by_name_for_action(start_name, event, wait_streams=wait_streams)
            if not started:
                log(
                    f"{prefix} action {event.name}: [WARN] failed to start {start_name}; "
                    f"keeping {stop_name} running"
                )
                return
            self.stop_service_names([stop_name])
            self.clean_stream_entries(stop_clean)
            return

        if stop_name:
            self.stop_service_names([stop_name])
            self.clean_stream_entries(stop_clean)
        self.clean_stream_entries(start_clean)
        self._start_service_by_name_for_action(start_name, event, wait_streams=wait_streams)

    def recenter_3dof_action(self, action: Dict[str, Any], event: TapEvent) -> None:
        prefix = self._event_prefix(event)
        service_name = str(action.get("service", "imu_3dof_backend"))
        if bool(action.get("only_if_service_running", True)) and not self.is_service_running(service_name):
            log(f"{prefix} action {event.name}: ignored; {service_name} is not running")
            return
        control_file = Path(expand_path(str(action.get("control_file", "/tmp/xr_backend_control.json")), self.cfg.root_project))
        counter_key = str(action.get("counter_key", "imu_3dof_recenter_counter"))
        if self.dry_run:
            log(f"DRY-RUN increment {counter_key} in {control_file}")
            return
        try:
            data = json.loads(control_file.read_text()) if control_file.exists() else {}
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data[counter_key] = int(data.get(counter_key, 0)) + 1
        control_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = control_file.with_name(control_file.name + ".tmp.xr_client")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        tmp.replace(control_file)
        log(f"{prefix} action {event.name}: recenter requested; {counter_key}={data[counter_key]}")

    def external_command_action(self, action: Dict[str, Any], event: TapEvent) -> None:
        raw_command = action.get("command") or []
        if isinstance(raw_command, str):
            raw_command = [raw_command]
        command = [
            expand_path(str(x), self.cfg.root_project)
            .replace("{event}", event.name)
            .replace("{side}", event.side)
            .replace("{confidence}", f"{event.confidence:.3f}")
            for x in raw_command
        ]
        if not command:
            log(f"{self._event_prefix(event)} action {event.name}: external_command has empty command")
            return
        cwd = expand_path(str(action.get("cwd", self.cfg.root_project)), self.cfg.root_project)
        env = os.environ.copy()
        env.update({str(k): expand_path(str(v), self.cfg.root_project) for k, v in dict(action.get("env", {})).items()})
        env.update({
            "XR_TAP_EVENT": event.name,
            "XR_TAP_SIDE": event.side,
            "XR_TAP_CONFIDENCE": f"{event.confidence:.3f}",
        })
        wait = bool(action.get("wait", True))
        log(f"{self._event_prefix(event)} action {event.name}: external command {' '.join(command)}")
        if self.dry_run:
            return
        if wait:
            code = subprocess.call(command, cwd=cwd, env=env)
            if code != 0 and not bool(action.get("ignore_failure", False)):
                self.fail(f"external command for {event.name} failed with code {code}")
        else:
            subprocess.Popen(command, cwd=cwd, env=env, **self.popen_kwargs())

    def toggle_imu_tap_controls_action(self, action: Dict[str, Any], event: TapEvent) -> None:
        prefix = self._event_prefix(event)
        controls = self.cfg.imu_tap_controls
        if controls is None:
            log(f"{prefix} action {event.name}: IMU tap controls are not configured")
            return
        if self.tap_detector is not None:
            log(f"{prefix} action {event.name}: disable IMU tap controls")
            self.stop_imu_tap_controls()
            controls.enabled = False
            return
        log(f"{prefix} action {event.name}: enable IMU tap controls")
        controls.enabled = True
        if "debug" in action:
            controls.debug = bool(action.get("debug"))
        self.start_imu_tap_controls()

    def handle_tap_event(self, event: TapEvent) -> None:
        controls = self.cfg.imu_tap_controls
        if controls is None:
            return
        action = controls.actions.get(event.name) or controls.actions.get("*")
        if action is None:
            log(f"{self._event_prefix(event)} event={event.name} side={event.side} action=none/unconfigured")
            return
        action_type = str(action.get("type", "none"))
        log(f"{self._event_prefix(event)} event={event.name} side={event.side} confidence={event.confidence:.2f} action={action_type}")
        if action_type in ("none", "noop", "no-op"):
            return
        if action_type == "restart_services":
            self.restart_services_action(action, event)
            return
        if action_type == "toggle_service":
            self.toggle_service_action(action, event)
            return
        if action_type == "toggle_service_command_flag":
            self.toggle_service_command_flag_action(action, event)
            return
        if action_type == "toggle_service_command_mode":
            self.toggle_service_command_mode_action(action, event)
            return
        if action_type == "toggle_exclusive_services":
            self.toggle_exclusive_services_action(action, event)
            return
        if action_type == "recenter_3dof":
            self.recenter_3dof_action(action, event)
            return
        if action_type == "external_command":
            self.external_command_action(action, event)
            return
        if action_type in ("toggle_imu_tap_controls", "toggle_shake_controls"):
            self.toggle_imu_tap_controls_action(action, event)
            return
        log(f"{self._event_prefix(event)}[WARN] unknown action type {action_type!r} for {event.name}")

    def start_manual_control_loop(self) -> None:
        if self.manual_controls is not None:
            return
        if not ManualControlPoller.available():
            return
        self.manual_controls = ManualControlPoller()
        self.manual_controls.print_menu()

    def drain_control_events(self) -> None:
        if self.manual_controls is not None:
            for event in self.manual_controls.poll_events():
                self.control_events.put(event)
            if self.manual_controls.stop_requested:
                self.stop_requested = True
        while True:
            try:
                event = self.control_events.get_nowait()
            except queue.Empty:
                return
            self.handle_tap_event(event)


    def _emit_gate_hint(self, gate: GateSpec, message: str, *, force: bool = False) -> None:
        now = time.monotonic()
        interval = max(0.0, gate.progress_interval_s)
        if not force and interval > 0.0 and now - self._last_gate_hint_time_s < interval:
            return
        self._last_gate_hint_time_s = now
        log(message)

    def _format_gate_hint(self, template: str, *, good: int, target: int, percent: float) -> str:
        try:
            return template.format(good=good, target=target, percent=percent)
        except Exception:
            return f"Startup check: {percent:.0f}% ({good}/{target})."

    def handle_gate_output_line(self, gate: GateSpec, line: str) -> None:
        if not gate.user_hints:
            return

        quality_match = re.search(
            r"stream quality gate:\s*elapsed=([0-9.]+)/([0-9.]+)s\s+seen=(\d+)\s+defective=(\d+)/(\d+)",
            line,
        )
        if quality_match:
            elapsed = float(quality_match.group(1))
            total = max(0.001, float(quality_match.group(2)))
            seen = int(quality_match.group(3))
            defective = int(quality_match.group(4))
            max_defective = int(quality_match.group(5))
            hint_key = (seen, defective, max_defective)
            if hint_key == self._last_gate_quality_hint:
                return
            self._last_gate_quality_hint = hint_key
            percent = min(100.0, max(0.0, 100.0 * elapsed / total))
            try:
                message = gate.quality_progress_template.format(
                    percent=percent,
                    seen=seen,
                    defective=defective,
                    max_defective=max_defective,
                )
            except Exception:
                message = f"Startup stream quality: {percent:.0f}% — defective frames {defective}/{max_defective}."
            self._emit_gate_hint(gate, message)
            return

        quality_result_match = re.search(
            r"stream quality gate result:.*seen=(\d+)\s+defective=(\d+)/(\d+).*passed=true",
            line,
        )
        if quality_result_match:
            self._gate_quality_ready = True
            self._emit_gate_hint(gate, gate.quality_ready_template, force=True)
            return

        visual_match = re.search(r"startup visual gate:\s*seen=(\d+)\s+good=(\d+)/(\d+)", line)
        if visual_match:
            good = int(visual_match.group(2))
            target = max(1, int(visual_match.group(3)))
            hint_key = (good, target)
            if hint_key == self._last_gate_visual_hint:
                return
            self._last_gate_visual_hint = hint_key
            percent = min(100.0, max(0.0, 100.0 * float(good) / float(target)))
            visual_ready_now = good >= target
            force = visual_ready_now and not self._gate_visual_ready
            self._gate_visual_ready = self._gate_visual_ready or visual_ready_now
            template = gate.visual_ready_template if visual_ready_now else gate.visual_progress_template
            self._emit_gate_hint(
                gate,
                self._format_gate_hint(template, good=good, target=target, percent=percent),
                force=force,
            )
            return

        imu_match = re.search(r"startup IMU gate:\s*seen=(\d+)\s+good=(\d+)/(\d+)", line)
        if imu_match:
            good = int(imu_match.group(2))
            target = max(1, int(imu_match.group(3)))
            hint_key = (good, target)
            if hint_key == self._last_gate_imu_hint:
                return
            self._last_gate_imu_hint = hint_key
            percent = min(100.0, max(0.0, 100.0 * float(good) / float(target)))
            imu_ready_now = good >= target
            was_imu_ready = self._gate_imu_ready
            self._gate_imu_ready = self._gate_imu_ready or imu_ready_now
            # Do not print the final IMU-ready message while the visual gate is still
            # failing. Otherwise the UI can show a misleading "Startup check: ready."
            # even though cameras are not ready yet. The timeout countdown remains
            # visible during that period.
            if not self._gate_visual_ready:
                return
            force = imu_ready_now and not was_imu_ready
            template = gate.imu_ready_template if imu_ready_now else gate.imu_progress_template
            self._emit_gate_hint(
                gate,
                self._format_gate_hint(template, good=good, target=target, percent=percent),
                force=force,
            )
            return

    def _release_startup_gate_process(self, process: subprocess.Popen) -> None:
        terminate_one_process_tree(process)

    def _emit_gate_timeout_countdown(self, gate: GateSpec, deadline_s: Optional[float], *, force: bool = False) -> None:
        if deadline_s is None:
            return
        now = time.monotonic()
        remaining_s = max(0.0, deadline_s - now)
        interval = max(0.1, float(getattr(gate, "timeout_status_interval_s", 1.0)))
        last = getattr(self, "_last_gate_timeout_hint_time_s", 0.0)
        remaining_i = int(math.ceil(remaining_s))
        last_remaining = getattr(self, "_last_gate_timeout_remaining_i", None)
        if not force and now - last < interval and remaining_i == last_remaining:
            return
        self._last_gate_timeout_hint_time_s = now
        self._last_gate_timeout_remaining_i = remaining_i
        log(f"Startup gate timeout in {remaining_i}s", color="yellow")

    def _restart_services_for_gate_retry(self, gate: GateSpec) -> None:
        names = list(getattr(gate, "restart_services_on_failure", []) or [])
        if not names:
            return
        log(f"Startup gate recovery: restarting services: {', '.join(names)}", color="yellow")
        self.stop_service_names(names)
        self.clean_registry_paths(getattr(gate, "restart_clean_registries", []) or [])
        if not self.dry_run:
            time.sleep(max(0.0, gate.restart_backoff_s))
        for name in names:
            spec = self.service_spec_by_name(name)
            if spec is None:
                self.fail(f"Startup gate recovery service not found: {name}")
            self.start_service_with_gate_recovery(spec)

    def _prompt_after_gate_failure(self, gate: GateSpec, reason: str, max_attempts: int) -> str:
        log(
            f"Startup gate failed after {max_attempts} attempt(s): {reason}. "
            "Press R then Enter to restart startup/check again, or Enter to start without gate.",
            color="yellow",
        )
        if not gate.timeout_prompt or not sys.stdin.isatty():
            log("Startup gate failure prompt is unavailable; starting without gate", color="yellow")
            return "skip"
        while True:
            prompt = "Startup gate action [Enter=start without gate, R=restart/check again]: "
            raw = (self.manual_controls.read_line(prompt) if self.manual_controls is not None else input(prompt)).strip().lower()
            if raw == "":
                return "skip"
            if raw == "r":
                return "retry"
            print("Invalid choice. Press Enter to start without gate, or R then Enter to restart/check again.", flush=True)

    def _prompt_after_gate_timeout(self, gate: GateSpec, timeout_s: float) -> str:
        log(
            f"Startup gate timed out after {timeout_s:.0f}s: conditions are not suitable. "
            "Press R then Enter to retry, or Enter to start without gate.",
            color="yellow",
        )
        if not gate.timeout_prompt or not sys.stdin.isatty():
            log("Startup gate timeout prompt is unavailable; starting without gate", color="yellow")
            return "skip"
        while True:
            prompt = "Startup gate action [Enter=start without gate, R=retry]: "
            raw = (self.manual_controls.read_line(prompt) if self.manual_controls is not None else input(prompt)).strip().lower()
            if raw == "":
                return "skip"
            if raw == "r":
                return "retry"
            print("Invalid choice. Press Enter to start without gate, or R then Enter to retry.", flush=True)

    def _read_gate_stdout(self, process: subprocess.Popen, out_queue: "queue.Queue[Optional[str]]") -> None:
        try:
            assert process.stdout is not None
            for line in process.stdout:
                out_queue.put(line)
        except Exception as exc:
            out_queue.put(f"[xr_backend_client][gate-reader-error] {exc}\n")
        finally:
            if process.stdout is not None:
                process.stdout.close()
            out_queue.put(None)

    def run_gate(self, gate: Optional[GateSpec], *, single_attempt: bool = False) -> None:
        if gate is None or not gate.enabled:
            log("Startup gate disabled")
            return
        if not gate.command:
            self.fail("Startup gate command is empty")
        if not self.dry_run and not self.command_exists(gate.command):
            self.fail(f"Startup gate executable not found: {gate.command[0]}")

        log_path = self.log_dir / f"{gate.log_name}.log"
        max_attempts = max(1, int(getattr(gate, "max_attempts", 1)))
        attempt = 0
        while True:
            attempt += 1
            self._last_gate_visual_hint = None
            self._last_gate_imu_hint = None
            self._last_gate_hint_time_s = 0.0
            self._last_gate_timeout_hint_time_s = 0.0
            self._last_gate_timeout_remaining_i = None
            self._gate_visual_ready = False
            self._gate_imu_ready = False
            self._gate_quality_ready = False
            self._last_gate_quality_hint = None
            timeout_s = max(0.0, float(getattr(gate, "timeout_s", 30.0)))
            deadline_s = time.monotonic() + timeout_s if timeout_s > 0.0 else None

            command = gate.command
            if self._tcp_camera_only:
                command = [argument for argument in command if argument != "--imu-gate"]
            registry = command_option_value(command, "--registry")
            if registry and command_option_value(command, "--transport") == "shm":
                pair = registry_primary_camera_pair(registry)
                if pair:
                    for index, stream in enumerate(pair):
                        option = f"--cam{index}-stream"
                        if (stream != DEFAULT_CAMERA_STREAMS[index]
                                and command_option_value(command, option) == DEFAULT_CAMERA_STREAMS[index]):
                            command = replace_command_option(command, option, stream)
            log("Running startup gate" if attempt == 1 else "Retrying startup gate")
            log(f"  log: {log_path}")
            log(f"  cmd: {' '.join(command)}")
            if self.dry_run:
                return

            env = os.environ.copy()
            env.update(gate.env)
            gate_ready_from_output = False
            gate_pass_line_seen = False
            gate_timed_out = False
            producer_failure = ""
            code: Optional[int] = None
            process: Optional[subprocess.Popen] = None
            line_queue: "queue.Queue[Optional[str]]" = queue.Queue()

            with log_path.open("wb" if attempt == 1 else "ab") as log_file, ExitStack() as cleanup:
                if attempt > 1:
                    log_file.write(f"\n[xr_backend_client] --- startup gate retry {attempt} ---\n".encode("utf-8"))
                with defer_stop_signals():
                    process = subprocess.Popen(
                        command,
                        cwd=gate.cwd or self.cfg.root_project,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1,
                        **self.popen_kwargs(),
                    )
                    cleanup.callback(self._release_startup_gate_process, process)
                threading.Thread(
                    target=self._read_gate_stdout,
                    args=(process, line_queue),
                    name="startup-gate-stdout-reader",
                    daemon=True,
                ).start()
                self._emit_gate_timeout_countdown(gate, deadline_s, force=True)

                while True:
                    failed_producers = [
                        item for item in self.running_items_by_name(gate.restart_services_on_failure)
                        if item.process.poll() is not None
                    ]
                    if failed_producers:
                        producer_failure = ", ".join(
                            f"{item.spec.name} exited with code {item.process.returncode}"
                            for item in failed_producers
                        )
                        code = 1
                        break
                    now = time.monotonic()
                    if deadline_s is not None and now >= deadline_s:
                        gate_timed_out = True
                        break
                    timeout = 0.2
                    if deadline_s is not None:
                        timeout = min(timeout, max(0.0, deadline_s - now))
                    try:
                        line = line_queue.get(timeout=timeout)
                    except queue.Empty:
                        self._emit_gate_timeout_countdown(gate, deadline_s)
                        continue

                    if line is None:
                        break

                    if gate.debug_output:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                    self.handle_gate_output_line(gate, line)
                    log_file.write(line.encode("utf-8", errors="replace"))
                    log_file.flush()

                    if "[xr_startup_gate] startup gate passed:" in line:
                        gate_pass_line_seen = True

                    if gate_pass_line_seen or (self._gate_visual_ready and self._gate_imu_ready):
                        gate_ready_from_output = True
                        code = 0
                        break

                    self._emit_gate_timeout_countdown(gate, deadline_s)

                if not gate_timed_out and code is None:
                    try:
                        code = process.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        code = 1

            if gate_ready_from_output or code == 0:
                log("Startup gate passed")
                return

            if producer_failure:
                reason = producer_failure
            elif gate_timed_out:
                reason = f"timeout after {timeout_s:.0f}s"
            else:
                if code is None:
                    code = 1
                reason = f"exit code {code}"

            if single_attempt:
                self.print_log_tail(log_path, lines=40)
                raise StartupGateFailure(reason, producer_failed=bool(producer_failure))

            if attempt < max_attempts:
                self.print_log_tail(log_path, lines=40)
                log(
                    f"Startup gate did not pass ({reason}); retrying with capture restart "
                    f"({attempt}/{max_attempts})",
                    color="yellow",
                )
                self._restart_services_for_gate_retry(gate)
                continue

            if gate_timed_out:
                choice = self._prompt_after_gate_failure(gate, reason, max_attempts)
            elif code != 0:
                self.print_log_tail(log_path)
                choice = self._prompt_after_gate_failure(gate, reason, max_attempts)
            else:
                log("Startup gate passed")
                return

            if choice == "retry":
                attempt = 0
                self._restart_services_for_gate_retry(gate)
                continue
            log("Startup gate skipped by user after failed quality check", color="yellow")
            return

    def unregister_running_item(self, item: RunningProcess) -> None:
        item.limiter_stop.set()
        cleanup_ble_connections(item, log_fn=log)
        try:
            item.log_file.close()
        except Exception:
            pass
        self.running = [x for x in self.running if x is not item]

    def restart_allowed_for_exit(self, spec: ServiceSpec, code: int) -> Tuple[bool, str]:
        if not spec.restart_on_exit:
            return False, "restart_on_exit=false"
        if spec.restart_on_error_only and code == 0:
            return False, "process exited normally"
        if spec.restart_max_attempts <= 0:
            return False, "restart_max_attempts<=0"
        now = time.monotonic()
        window = max(0.0, spec.restart_window_s)
        history = self.restart_history.setdefault(spec.name, [])
        if window > 0.0:
            history[:] = [t for t in history if now - t <= window]
        if len(history) >= spec.restart_max_attempts:
            return False, f"restart limit reached: {len(history)}/{spec.restart_max_attempts} in {window:.1f}s"
        history.append(now)
        return True, "allowed"

    def handle_restartable_exit(self, item: RunningProcess, code: int) -> bool:
        spec = item.spec
        allowed, reason = self.restart_allowed_for_exit(spec, code)
        if not allowed:
            return False

        log(
            f"{spec.name} exited with code {code}; restarting "
            f"({len(self.restart_history.get(spec.name, []))}/{spec.restart_max_attempts})"
            , color="yellow")
        self.print_log_tail(item.log_path, lines=40)
        self.unregister_running_item(item)

        if spec.restart_backoff_s > 0.0:
            log(f"Waiting {spec.restart_backoff_s:.1f}s before restarting {spec.name}")
            time.sleep(spec.restart_backoff_s)

        if spec.restart_clean_registries:
            self.clean_registry_paths(spec.restart_clean_registries)
        if spec.restart_run_gate:
            self.run_gate(self.cfg.gate)

        started = self.start_service(spec)
        if started and spec.restart_wait_streams:
            self.wait_for_service_streams(spec)
        log(f"{spec.name} restarted successfully", color="green")
        return True

    def run_foreground_service(self, spec: ServiceSpec) -> None:
        if not spec.enabled:
            log(f"Skipping {spec.name}: disabled")
            return
        log(f"Running foreground service {spec.name}")
        log(f"  cmd: {' '.join(spec.command)}")
        if self.dry_run:
            return
        env = os.environ.copy()
        env.update(spec.env)
        if sys.stdin.isatty():
            code = subprocess.call(spec.command, cwd=spec.cwd or self.cfg.root_project, env=env)
        else:
            with ExitStack() as cleanup:
                with defer_stop_signals():
                    process = subprocess.Popen(spec.command, cwd=spec.cwd or self.cfg.root_project,
                                               env=env, **self.popen_kwargs())
                    cleanup.callback(terminate_one_process_tree, process)
                code = process.wait()
        if code != 0:
            self.fail(f"Foreground service {spec.name} exited with code {code}")

    def _start_pre_gate_services(self, *, recover_individually: bool) -> None:
        for spec in self.cfg.pre_gate_services:
            if not spec.start_on_launch:
                log(f"Skipping {spec.name}: start_on_launch=false")
                continue
            if recover_individually:
                self.start_service_with_gate_recovery(spec)
            elif self.start_service(spec):
                self.wait_for_service_streams(spec)

    def _save_startup_attempt_logs(self, paths: Sequence[Path], session: str, attempt: int) -> None:
        destination = self.log_dir / "startup_attempts" / session / f"attempt-{attempt}"
        try:
            destination.mkdir(parents=True, exist_ok=True)
            for path in set(paths):
                if path.is_file():
                    shutil.copy2(path, destination / path.name)
            log(f"Failed startup logs: {destination}")
        except OSError as exc:
            log(f"[WARN] Cannot preserve failed startup logs: {exc}")

    def run_startup(self) -> None:
        gate = self.cfg.gate
        full_retry = bool(gate and gate.enabled and gate.restart_full_startup_on_failure)
        if not full_retry:
            self.clean_registries()
            self.run_prestart_control()
            self._start_pre_gate_services(recover_individually=True)
            self.run_gate(gate)
            return

        max_attempts = max(1, int(gate.max_attempts))
        attempt = 0
        total_attempts = 0
        session = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
        while True:
            attempt += 1
            total_attempts += 1
            gate_started = False
            log(f"Full startup attempt {attempt}/{max_attempts}")
            try:
                self.clean_registries()
                self.run_prestart_control()
                self._start_pre_gate_services(recover_individually=False)
                gate_started = True
                self.run_gate(gate, single_attempt=True)
                return
            except (RuntimeError, OSError) as exc:
                # Preserve skip/retry for a failed quality check with a live
                # capture source. Missing/dead capture cannot be skipped.
                manual_retry = False
                if (attempt >= max_attempts and isinstance(exc, StartupGateFailure)
                        and not exc.producer_failed):
                    choice = self._prompt_after_gate_failure(gate, str(exc), max_attempts)
                    if choice == "skip":
                        log("Startup gate skipped by user after failed quality check", color="yellow")
                        return
                    manual_retry = True

                failed_items = list(self.running)
                paths = [item.log_path for item in failed_items]
                if gate_started:
                    paths.append(self.log_dir / f"{gate.log_name}.log")
                else:
                    for path in paths:
                        self.print_log_tail(path, lines=40)
                log(f"Full startup attempt {attempt}/{max_attempts} failed: {exc}", color="yellow")
                # Do not call stop_all(): that also sets the supervisor's quit
                # flag. Here every owned child must stop before a fresh attempt.
                if not terminate_running_processes(self.running, log_fn=log):
                    self.fail("Cannot retry startup: previous service processes did not stop")
                for item in failed_items:
                    # Finish a trim already in progress before reusing its path.
                    with item.log_lock:
                        pass
                self._save_startup_attempt_logs(paths, session, total_attempts)
                self.clean_registry_paths(gate.restart_clean_registries)
                self.restart_history.clear()
                self._controller_imu_console_suppressed = False
                if attempt >= max_attempts and not manual_retry:
                    self.clean_registries()
                    raise RuntimeError(f"Startup failed after {max_attempts} full attempt(s): {exc}") from exc
                if manual_retry:
                    attempt = 0
                log(
                    f"Retrying full startup in {max(0.0, gate.restart_backoff_s):.1f}s: "
                    "display helper, capture and startup gate",
                    color="yellow",
                )
                if not self.dry_run:
                    time.sleep(max(0.0, gate.restart_backoff_s))

    def run(self, *, once: bool = False) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        os.chdir(self.cfg.root_project)
        log(f"ROOT_PROJECT={self.cfg.root_project}")
        log(f"LOG_DIR={self.log_dir}")
        log(f"LOG_MAX_BYTES={self.cfg.log_max_bytes}")
        log(f"LOG_TRIM_INTERVAL_SEC={self.cfg.log_trim_interval_s}")
        self.run_startup()

        self.start_imu_tap_controls()

        for spec in self.cfg.post_gate_services:
            if not spec.start_on_launch:
                log(f"Skipping {spec.name}: start_on_launch=false")
                continue
            try:
                started = self.start_service(spec)
                if started:
                    self.wait_for_service_streams(spec)
            except (OSError, RuntimeError) as exc:
                if not spec.optional:
                    raise
                log(f"[WARN] optional service {spec.name} failed to start: {exc}")
                self.stop_service_names([spec.name])

        log("Cascade started successfully")
        log("All systems are ready. You can now use SteamVR/XR.")
        log(f"Logs: {self.log_dir}")

        for spec in self.cfg.foreground_services:
            self.run_foreground_service(spec)

        if not once:
            self.start_manual_control_loop()

        if once:
            log("--once requested; leaving services running and exiting")
            return

        log("Keeping services alive. Press Ctrl+C to stop.")
        while not self.stop_requested:
            self.drain_control_events()
            for item in list(self.running):
                code = item.process.poll()
                if code is not None:
                    try:
                        if self.handle_restartable_exit(item, int(code)):
                            continue
                    except (OSError, RuntimeError) as exc:
                        if not item.spec.optional:
                            raise
                        log(f"[WARN] optional service {item.spec.name} failed to restart: {exc}")
                        self.stop_service_names([item.spec.name])
                        continue
                    if int(code) == 0 and item.spec.allow_normal_exit:
                        log(f"{item.spec.name} exited normally; leaving service stopped")
                        self.unregister_running_item(item)
                        continue
                    self.print_log_tail(item.log_path)
                    if item.spec.optional:
                        log(f"[WARN] optional service {item.spec.name} exited with code {code}")
                        self.unregister_running_item(item)
                        continue
                    self.fail(f"{item.spec.name} exited with code {code}")
            time.sleep(1.0)

    def stop_all(self) -> None:
        self.stop_requested = True
        if self.tap_detector is not None:
            self.tap_detector.stop()
            self.tap_detector = None
        if self.manual_controls is not None:
            self.manual_controls.stop_requested = True
            self.manual_controls.close()
        terminate_running_processes(self.running, log_fn=log)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Start XR capture/host apps, wait for startup gate, then start backends/runtime.")
    ap.add_argument("--config", help="JSON config path or packaged profile name, for example xreal_ultra")
    ap.add_argument("--config-path", help="Directory with JSON configs; shows an interactive menu when more than one config exists")
    ap.add_argument("--root", help="Override root_project")
    ap.add_argument("--print-default-config", action="store_true", help="Print default JSON config and exit")
    ap.add_argument("--dry-run", action="store_true", help="Print actions without launching processes")
    ap.add_argument("--no-gate", action="store_true", help="Skip startup gate")
    basalt_mode_group = ap.add_mutually_exclusive_group()
    basalt_mode_group.add_argument(
        "--basalt-mode",
        choices=("vio", "vo"),
        help="Select Basalt estimator mode explicitly: VIO with IMU or stereo VO without IMU",
    )
    basalt_mode_group.add_argument(
        "--no-imu",
        action="store_true",
        help="Compatibility alias for --basalt-mode vo",
    )
    ap.add_argument("--prestart-option", help="Override prestart control option id/choice")
    ap.add_argument("--display-mode", choices=["prompt", "60hz", "90hz", "current", "skip"], help="Compatibility alias for --prestart-option")
    ap.add_argument("--gate-debug", action="store_true", help="Print raw startup gate output to the terminal")
    ap.add_argument("--tap-debug", action="store_true", help="Enable IMU tap controls in debug/log mode")
    ap.add_argument("--no-tap-controls", action="store_true", help="Disable IMU tap controls even if config enables them")
    ap.add_argument("--once", action="store_true", help="Start cascade, then exit instead of supervising services")
    return ap.parse_args(argv)


def replace_root_in_spec(spec: ServiceSpec, old_root: str, new_root: str) -> None:
    spec.command = [arg.replace(old_root, new_root) for arg in spec.command]
    if spec.cwd:
        spec.cwd = spec.cwd.replace(old_root, new_root)
    spec.env = {k: v.replace(old_root, new_root) for k, v in spec.env.items()}
    spec.wait_streams = [
        WaitStream(registry=w.registry.replace(old_root, new_root), stream=w.stream, timeout_s=w.timeout_s)
        for w in spec.wait_streams
    ]



def replace_root_in_value(value: Any, old_root: str, new_root: str) -> Any:
    if isinstance(value, str):
        return value.replace(old_root, new_root)
    if isinstance(value, list):
        return [replace_root_in_value(x, old_root, new_root) for x in value]
    if isinstance(value, dict):
        return {k: replace_root_in_value(v, old_root, new_root) for k, v in value.items()}
    return value

def apply_root_override(cfg: ClientConfig, new_root_raw: Optional[str]) -> None:
    if not new_root_raw:
        return
    old_root = cfg.root_project
    new_root = expand_path(new_root_raw)
    cfg.root_project = new_root
    cfg.log_dir = cfg.log_dir.replace(old_root, new_root)
    cfg.registries_to_clean = [x.replace(old_root, new_root) for x in cfg.registries_to_clean]
    for spec in cfg.pre_gate_services + cfg.post_gate_services + cfg.foreground_services:
        replace_root_in_spec(spec, old_root, new_root)
    if cfg.gate is not None:
        cfg.gate.command = [arg.replace(old_root, new_root) for arg in cfg.gate.command]
        if cfg.gate.cwd:
            cfg.gate.cwd = cfg.gate.cwd.replace(old_root, new_root)
        cfg.gate.env = {k: v.replace(old_root, new_root) for k, v in cfg.gate.env.items()}
    if cfg.prestart_control is not None:
        for option in cfg.prestart_control.options:
            option.command = [arg.replace(old_root, new_root) for arg in option.command]
            if option.cwd:
                option.cwd = option.cwd.replace(old_root, new_root)
            option.env = {k: v.replace(old_root, new_root) for k, v in option.env.items()}
    if cfg.imu_tap_controls is not None:
        cfg.imu_tap_controls.source.registry = cfg.imu_tap_controls.source.registry.replace(old_root, new_root)
        cfg.imu_tap_controls.actions = {
            name: replace_root_in_value(action, old_root, new_root)
            for name, action in cfg.imu_tap_controls.actions.items()
        }



def apply_basalt_mode(
        cfg: ClientConfig,
        mode: str,
        *,
        require_service: bool = False,
) -> None:
    """Pass an explicit VO/VIO mode to every basalt_vio launcher."""
    normalized = normalize_basalt_mode(mode)
    matches = [
        spec
        for spec in cfg.pre_gate_services + cfg.post_gate_services + cfg.foreground_services
        if spec.name == "basalt_vio"
    ]
    if not matches:
        if require_service:
            raise RuntimeError(
                f"--basalt-mode {normalized} was requested, but the selected config "
                "has no basalt_vio service"
            )
        return

    for spec in matches:
        spec.command = replace_command_option(
            spec.command,
            BASALT_MODE_OPTION,
            normalized,
            remove_flags=BASALT_LEGACY_MODE_FLAGS,
        )
        if normalized == "vo":
            spec.env["STARTUP_GATE_IMU"] = "0"
        else:
            spec.env.pop("STARTUP_GATE_IMU", None)

    for spec in cfg.post_gate_services:
        if spec.name == "frame_body_tracking":
            spec.env["BASALT_MODE"] = normalized


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.print_default_config:
        print(json.dumps(default_config_dict(), indent=2, ensure_ascii=False))
        return 0

    launcher: Optional[Launcher] = None
    previous_stop_handlers: Dict[int, Any] = {}

    def stop_on_signal(signum: int, _frame: Any) -> None:
        # Exit through finally so the children and Gear VR links are cleaned
        # up even when the terminal closes or a supervisor sends SIGTERM.
        for stop_signal in previous_stop_handlers:
            signal.signal(stop_signal, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    try:
        selected_config = resolve_config_argument(args)
        cfg = load_config(selected_config)
        apply_root_override(cfg, args.root)
        requested_basalt_mode: Optional[str] = None
        require_basalt_service = False

        if args.no_imu:
            requested_basalt_mode = "vo"
            require_basalt_service = True
        elif args.basalt_mode:
            requested_basalt_mode = args.basalt_mode
            require_basalt_service = True
        elif any(
            bool(getattr(spec, "no_imu", False))
            for spec in cfg.pre_gate_services
        ):
            # A camera-only capture service cannot satisfy VIO. Select stereo
            # VO automatically so start_basalt receives --mode vo and the
            # native backend receives --no-imu.
            requested_basalt_mode = "vo"

        # With no explicit CLI mode and no camera-only service, preserve the
        # mode already configured in the service command instead of forcing VIO.
        if requested_basalt_mode is not None:
            apply_basalt_mode(
                cfg,
                requested_basalt_mode,
                require_service=require_basalt_service,
            )
        if args.no_gate and cfg.gate is not None:
            cfg.gate.enabled = False
        if args.gate_debug and cfg.gate is not None:
            cfg.gate.debug_output = True
        if cfg.prestart_control is not None:
            selected_prestart = args.prestart_option or args.display_mode
            if selected_prestart:
                cfg.prestart_control.selected_option = selected_prestart
                cfg.prestart_control.prompt = str(selected_prestart).lower() in ("prompt", "ask", "interactive")
        if args.no_tap_controls and cfg.imu_tap_controls is not None:
            cfg.imu_tap_controls.enabled = False
        if args.tap_debug:
            if cfg.imu_tap_controls is None:
                cfg.imu_tap_controls = ImuTapControlsSpec(enabled=True, debug=True)
            else:
                cfg.imu_tap_controls.enabled = True
                cfg.imu_tap_controls.debug = True
        launcher = Launcher(cfg, dry_run=args.dry_run, auto_tcp_basalt_mode=requested_basalt_mode is None)
        if IS_POSIX:
            stop_signals = [signal.SIGTERM]
            if hasattr(signal, "SIGHUP"):
                stop_signals.append(signal.SIGHUP)
            for stop_signal in stop_signals:
                previous_stop_handlers[stop_signal] = signal.signal(stop_signal, stop_on_signal)
        launcher.run(once=bool(args.once))
        return 0
    except KeyboardInterrupt:
        print("", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[xr_backend_client][ERROR] {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        try:
            if launcher is not None and not args.once:
                launcher.stop_all()
        finally:
            for stop_signal, previous_handler in previous_stop_handlers.items():
                signal.signal(stop_signal, previous_handler)


if __name__ == "__main__":
    raise SystemExit(main())
