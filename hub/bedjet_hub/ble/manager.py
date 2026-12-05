"""BLE connection manager for BedJet V2 and V3 devices.

Handles discovery, connection lifecycle, command queuing, automatic
reconnection, and notification parsing. Uses bleak-retry-connector
for robust connection establishment with service caching.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakNotFoundError,
    establish_connection,
)

from . import protocol_v2, protocol_v3
from .const import (
    BEDJET3_BIODATA_FULL_UUID,
    BEDJET3_COMMAND_UUID,
    BEDJET3_NAME_UUID,
    BEDJET3_SERVICE_UUID,
    BEDJET3_STATUS_UUID,
    BEDJET_V2_COMMAND_UUID,
    BEDJET_V2_SERVICE_UUID,
    BEDJET_V2_STATUS_UUID,
    RECONNECT_DELAY,
    STALE_DATA_TIMEOUT_SECONDS,
    V2_WAKE_PACKET,
    BiodataRequestType,
    ButtonCode,
    OperatingMode,
)
from .state import DeviceMetadata, DeviceState, JitterSuppressor

logger = logging.getLogger(__name__)


class BleManager:
    """Manages the BLE connection to a single BedJet device.

    Supports both V2 (ISSC-based) and V3 (Nordic-based) protocol
    variants. Uses ``bleak-retry-connector``'s ``establish_connection``
    for robust connection with automatic retry and service caching.
    Command writes are serialized through an async queue to avoid
    interleaving on the single GATT characteristic.
    """

    def __init__(self, address: str = "") -> None:
        self._address = address
        self._client: BleakClient | None = None
        self._ble_device: BLEDevice | None = None
        self._connected = False
        self._model = "v3"
        self._state = DeviceState()
        self._metadata = DeviceMetadata(address=address, model="v3")
        self._subscribers: list[Callable[[DeviceState], None]] = []
        self._metadata_subscribers: list[Callable[[DeviceMetadata], None]] = []
        self._connection_subscribers: list[Callable[[bool], None]] = []
        self._jitter = JitterSuppressor()
        self._command_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._connect_lock = asyncio.Lock()
        self._mode_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task[None] | None = None
        self._command_worker_task: asyncio.Task[None] | None = None
        self._last_activity = datetime.now(UTC)
        self._last_notification_time: datetime | None = None
        self._reconnect_delay: float = RECONNECT_DELAY
        self._shutdown = False
        self.on_connect: Callable[[], None] | None = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    def get_state(self) -> DeviceState:
        return self._state

    def get_metadata(self) -> DeviceMetadata:
        return self._metadata

    def subscribe(self, cb: Callable[[DeviceState], None]) -> Callable[[], None]:
        """Register a callback for state changes. Returns an unsubscribe function."""
        self._subscribers.append(cb)

        def unsub() -> None:
            if cb in self._subscribers:
                self._subscribers.remove(cb)

        return unsub

    def subscribe_metadata(self, cb: Callable[[DeviceMetadata], None]) -> Callable[[], None]:
        """Register a callback for metadata changes. Returns an unsubscribe function."""
        self._metadata_subscribers.append(cb)

        def unsub() -> None:
            if cb in self._metadata_subscribers:
                self._metadata_subscribers.remove(cb)

        return unsub

    def subscribe_connection(self, cb: Callable[[bool], None]) -> Callable[[], None]:
        """Register a callback for BLE connection state changes."""
        self._connection_subscribers.append(cb)

        def unsub() -> None:
            if cb in self._connection_subscribers:
                self._connection_subscribers.remove(cb)

        return unsub

    def _notify_connection_subscribers(self, connected: bool) -> None:
        for cb in list(self._connection_subscribers):
            try:
                cb(connected)
            except Exception:
                logger.exception("Connection subscriber failed")

    def _flush_command_queue(self) -> None:
        while not self._command_queue.empty():
            try:
                self._command_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def reset_activity_timer(self) -> None:
        self._last_activity = datetime.now(UTC)

    async def _resolve_ble_device(self) -> BLEDevice:
        """Obtain a BLEDevice for the configured address, or scan for one.

        Returns the cached device if still valid, otherwise performs
        a fresh lookup via BleakScanner.
        """
        if self._address:
            device = await BleakScanner.find_device_by_address(self._address, timeout=10.0)
            if device is None:
                raise RuntimeError(f"BedJet at {self._address} not found")
            self._ble_device = device
            return device

        devs = await BleakScanner.discover(timeout=10.0)
        for d in devs:
            if d.name and "bedjet" in d.name.lower():
                self._address = d.address
                self._metadata.address = d.address
                self._ble_device = d
                return d
            if d.metadata.get("uuids"):
                for u in d.metadata["uuids"]:
                    if u.lower() in (BEDJET3_SERVICE_UUID.lower(), BEDJET_V2_SERVICE_UUID.lower()):
                        self._address = d.address
                        self._metadata.address = d.address
                        self._ble_device = d
                        return d
        raise RuntimeError("No BedJet found during scan")

    def _on_disconnect(self, client: BleakClient) -> None:
        """Callback passed to establish_connection; fires on unexpected disconnect."""
        logger.warning("BLE device disconnected unexpectedly")
        self._connected = False
        self._flush_command_queue()
        self._notify_connection_subscribers(False)
        if self._address:
            import subprocess

            def _bt_disconnect(addr: str) -> None:
                subprocess.run(["bluetoothctl", "disconnect", addr], capture_output=True)

            try:
                loop = asyncio.get_running_loop()
                loop.create_task(asyncio.to_thread(_bt_disconnect, self._address))
            except RuntimeError:
                _bt_disconnect(self._address)

    async def connect(self) -> None:
        """Establish a BLE connection via establish_connection.

        Uses ``BleakClientWithServiceCache`` for GATT service caching
        and automatic retry with backoff. Cleans up partial state on
        post-connection failures (e.g. start_notify).
        """
        async with self._connect_lock:
            if self._connected:
                return

            device = await self._resolve_ble_device()
            name = self._metadata.name or device.name or device.address

            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                name=name,
                disconnected_callback=self._on_disconnect,
                max_attempts=4,
            )
            try:
                v2s = any(
                    ch.uuid.lower() == BEDJET_V2_STATUS_UUID.lower()
                    for svc in client.services
                    for ch in svc.characteristics
                )
                if v2s:
                    self._model = "v2"
                    self._metadata.model = "v2"
                    self._metadata.name = "BedJet V2"
                    self._metadata.firmware_version = "ISSC V2"
                    await client.write_gatt_char(BEDJET_V2_COMMAND_UUID, V2_WAKE_PACKET)
                else:
                    self._model = "v3"
                su = BEDJET_V2_STATUS_UUID if self._model == "v2" else BEDJET3_STATUS_UUID
                await client.start_notify(su, self._on_notification)
            except Exception:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                self._client = None
                raise
            self._client = client
            self._connected = True
            self._notify_connection_subscribers(True)
            self.reset_activity_timer()
            if self._model == "v3":
                await self._perform_v3_initial_reads()
            # Publish the handshake metadata now that it is complete: a client that
            # attached to the IPC socket before the reads finished is holding the
            # empty snapshot, and nothing else would ever correct it.
            self._notify_metadata_subscribers()
            await self._wait_for_ready()
            if self._command_worker_task and not self._command_worker_task.done():
                self._command_worker_task.cancel()
            self._command_worker_task = asyncio.create_task(self._command_worker())

    async def disconnect(self):
        self._shutdown = True
        self._flush_command_queue()
        if self._command_worker_task:
            self._command_worker_task.cancel()
        if self._reconnect_task:
            self._reconnect_task.cancel()
        if self._client and self._connected:
            try:
                su = BEDJET_V2_STATUS_UUID if self._model == "v2" else BEDJET3_STATUS_UUID
                await self._client.stop_notify(su)
            except Exception:
                pass
            try:
                await self._client.disconnect()
            except Exception:
                pass
        was_connected = self._connected
        self._connected = False
        self._client = None
        if was_connected:
            self._notify_connection_subscribers(False)

    async def set_mode(self, mode):
        async with self._mode_lock:
            if self._model == "v2":
                await self._set_mode_v2(mode)
                return
            preserve = self._runtime_to_preserve(mode)
            await self._enqueue_command(protocol_v3.encode_button(self._mode_to_button(mode)))
            await self._wait_for_mode_change(mode)
            if preserve is not None:
                # The firmware wipes the runtime back to the mode default on
                # every mode change. Put the remaining time back so that only
                # an explicit set_runtime() call may change the timer.
                await asyncio.sleep(1.0)
                minutes = preserve // 60
                await self.set_runtime(minutes // 60, minutes % 60)

    # Modes in which the device is actively running a timed session.
    _RUNNING_MODES = (
        OperatingMode.HEAT,
        OperatingMode.TURBO,
        OperatingMode.EXTENDED_HEAT,
        OperatingMode.COOL,
        OperatingMode.DRY,
    )

    def _runtime_to_preserve(self, target_mode):
        """Remaining seconds to restore after a mode change, or None.

        Preserves the running timer when switching between operating
        modes so the run continues on its original schedule. Returns
        None when starting from off (the firmware default applies), when
        switching the device off, and for devices without a standalone
        runtime write (V2).
        """
        if self._model != "v3":
            return None
        if target_mode not in self._RUNNING_MODES:
            return None
        if self._state.mode not in self._RUNNING_MODES:
            return None
        # Floor to whole minutes (the protocol has 1-minute resolution)
        # with a one-minute floor, so a mode change can never extend the
        # running timer by more than rounding noise.
        return max(60, (self._remaining_seconds() // 60) * 60)

    def _remaining_seconds(self):
        """Best estimate of the running timer's remaining seconds."""
        end = self._state.run_end_time
        if end is not None:
            return max(0, int((end - datetime.now(UTC)).total_seconds()))
        return max(0, int(self._state.runtime_remaining_seconds))

    async def set_fan_speed(self, pct):
        if self._model == "v2":
            await self._set_fan_v2(pct)
        else:
            await self._enqueue_command(protocol_v3.encode_set_fan(pct))

    async def set_temperature(self, c):
        if self._model == "v2":
            inner = protocol_v2.encode_temperature(c, self._state.beeps_muted or False)
            await self._enqueue_command(protocol_v2.wrap_command(inner))
        else:
            await self._enqueue_command(protocol_v3.encode_set_temperature(c))

    async def set_led(self, en):
        if self._model == "v2":
            inner = protocol_v2.encode_settings(en, self._state.beeps_muted or False)
            await self._enqueue_command(protocol_v2.wrap_command(inner))
        else:
            await self._enqueue_command(protocol_v3.encode_button(ButtonCode.LED_ON if en else ButtonCode.LED_OFF))
        self._state.led_enabled = en
        self._notify_subscribers(self._state)

    async def set_muted(self, m):
        if self._model == "v2":
            inner = protocol_v2.encode_settings(self._state.led_enabled or True, m)
            await self._enqueue_command(protocol_v2.wrap_command(inner))
        else:
            await self._enqueue_command(protocol_v3.encode_button(ButtonCode.MUTE if m else ButtonCode.UNMUTE))
        self._state.beeps_muted = m
        self._notify_subscribers(self._state)

    async def sync_clock(self):
        if self._model != "v3":
            return
        now = datetime.now()
        await self._enqueue_command(protocol_v3.encode_set_clock(now.hour, now.minute))

    async def set_runtime(self, h, m):
        if self._model != "v3":
            return
        await self._enqueue_command(protocol_v3.encode_set_runtime(h, m))

    async def activate_memory(self, slot):
        if self._model != "v3":
            return
        await self._enqueue_command(
            protocol_v3.encode_button({1: ButtonCode.M1, 2: ButtonCode.M2, 3: ButtonCode.M3}[slot])
        )

    async def activate_biorhythm(self, slot):
        if self._model != "v3":
            return
        await self._enqueue_command(
            protocol_v3.encode_button(
                {1: ButtonCode.BIORHYTHM_1, 2: ButtonCode.BIORHYTHM_2, 3: ButtonCode.BIORHYTHM_3}[slot]
            )
        )

    async def _enqueue_command(self, cmd):
        if not self._connected:
            raise RuntimeError("Not connected")
        await self._command_queue.put(cmd)

    async def _command_worker(self):
        while not self._shutdown:
            try:
                cmd = await asyncio.wait_for(self._command_queue.get(), timeout=1.0)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            try:
                await self._write_command(cmd)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("BLE command write failed; marking device disconnected")
                self._connected = False
                self._flush_command_queue()
                self._notify_connection_subscribers(False)

    async def _process_command_queue_once(self):
        try:
            cmd = self._command_queue.get_nowait()
        except asyncio.QueueEmpty:
            return
        try:
            await self._write_command(cmd)
        except Exception:
            pass

    async def _write_command(self, cmd):
        if not self._client or not self._connected:
            raise RuntimeError("Not connected")
        cu = BEDJET_V2_COMMAND_UUID if self._model == "v2" else BEDJET3_COMMAND_UUID
        await self._client.write_gatt_char(cu, cmd)
        self.reset_activity_timer()

    def _on_notification(self, sender, data):
        self._last_notification_time = datetime.now(UTC)
        self.reset_activity_timer()
        try:
            raw = (
                protocol_v2.decode_status_notification(data)
                if self._model == "v2"
                else protocol_v3.decode_status_notification(data)
            )
        except ValueError:
            return
        now = datetime.now(UTC)
        prev_mode = self._state.mode
        prev_target = self._state.target_temperature_c
        prev_fan = self._state.fan_speed_percent
        acc, ct = self._jitter.update_temperature(raw.current_temperature_c, now)
        self._state.current_temperature_c = ct
        self._state.ambient_temperature_c = raw.ambient_temperature_c
        self._state.target_temperature_c = raw.target_temperature_c
        self._state.mode = raw.mode
        self._state.fan_speed_percent = raw.fan_speed_percent
        self._state.runtime_remaining_seconds = raw.runtime_remaining_seconds
        self._state.maximum_runtime_seconds = raw.maximum_runtime_seconds
        self._state.turbo_time_seconds = raw.turbo_time_seconds
        self._state.min_temperature_c = raw.min_temperature_c
        self._state.max_temperature_c = raw.max_temperature_c
        self._state.shutdown_reason = raw.shutdown_reason
        ne = now + timedelta(seconds=raw.runtime_remaining_seconds) if raw.runtime_remaining_seconds > 0 else None
        ea, et = self._jitter.update_end_time(ne, now)
        self._state.run_end_time = et
        control_changed = (
            raw.mode != prev_mode
            or raw.target_temperature_c != prev_target
            or raw.fan_speed_percent != prev_fan
        )
        if acc or ea or control_changed:
            self._notify_subscribers(self._state)

    def _notify_subscribers(self, state):
        for cb in self._subscribers:
            try:
                cb(state)
            except Exception:
                pass

    def _notify_metadata_subscribers(self):
        """Publish the current metadata to every registered subscriber.

        Metadata is discovered once per connection, but consumers cache it: the
        hub only receives a snapshot when it attaches to the IPC socket, which
        happens before these reads finish. Publishing on change is what keeps
        that cache correct.
        """
        for cb in list(self._metadata_subscribers):
            try:
                cb(self._metadata)
            except Exception:
                logger.exception("Metadata subscriber failed")

    async def _perform_v3_initial_reads(self):
        try:
            nd = await self._client.read_gatt_char(BEDJET3_NAME_UUID)
            self._metadata.name = nd.decode("utf-8", errors="replace").strip("\x00")
            sd = await self._client.read_gatt_char(BEDJET3_STATUS_UUID)
            fs = protocol_v3.decode_status_read(sd)
            self._state.led_enabled = fs.led_enabled
            self._state.beeps_muted = fs.beeps_muted
            self._state.dual_zone = fs.dual_zone
            self._state.units_setup = fs.units_setup
            self._state.connection_test_passed = fs.connection_test_passed
            for rt in [
                BiodataRequestType.FIRMWARE_VERSIONS,
                BiodataRequestType.MEMORY_NAMES,
                BiodataRequestType.BIORHYTHM_NAMES,
            ]:
                r = await self._read_biodata(rt)
                if r:
                    if rt == BiodataRequestType.FIRMWARE_VERSIONS and r.get("versions"):
                        self._metadata.firmware_version = r["versions"][0]
                    elif rt == BiodataRequestType.MEMORY_NAMES:
                        self._metadata.memory_names = r["names"]
                    elif rt == BiodataRequestType.BIORHYTHM_NAMES:
                        self._metadata.biorhythm_names = r["names"]
        except Exception as e:
            logger.warning(f"Initial reads failed: {e}")

        if not self._metadata.firmware_version and not any(self._metadata.memory_names):
            logger.warning(
                "Initial reads returned no metadata; firmware, memory and biorhythm "
                "names will stay blank until the next successful read."
            )

    async def _read_biodata(self, rt):
        for tag in (0, 1):
            try:
                await self._client.write_gatt_char(BEDJET3_COMMAND_UUID, protocol_v3.encode_get_bio(rt, tag))
                await asyncio.sleep(0.1)
                data = await self._client.read_gatt_char(BEDJET3_BIODATA_FULL_UUID)
                r = protocol_v3.decode_biodata(data)
                if r.get("type") != "unknown":
                    return r
            except Exception as exc:
                logger.warning(f"Biodata read failed for {rt} (tag {tag}): {exc}")
        return None

    async def _wait_for_ready(self):
        dl = datetime.now(UTC) + timedelta(seconds=5)
        while not self._state.is_ready and datetime.now(UTC) < dl:
            await asyncio.sleep(0.1)

    async def _wait_for_mode_change(self, target):
        to = 5 if self._model == "v2" else 1
        dl = datetime.now(UTC) + timedelta(seconds=to)
        while self._state.mode != target and datetime.now(UTC) < dl:
            await asyncio.sleep(0.05)

    async def _set_mode_v2(self, mode):
        if mode == OperatingMode.STANDBY:
            cur = self._state.mode
            if cur == OperatingMode.STANDBY:
                return
            btn = {
                OperatingMode.TURBO: protocol_v2.V2Mode.TURBO,
                OperatingMode.HEAT: protocol_v2.V2Mode.HEAT,
                OperatingMode.COOL: protocol_v2.V2Mode.COOL,
            }.get(cur)
            if btn:
                await self._enqueue_command(protocol_v2.wrap_command(protocol_v2.encode_mode_button(btn)))
                await self._wait_for_mode_change(OperatingMode.STANDBY)
        else:
            if self._state.mode == mode and mode != OperatingMode.TURBO:
                return
            vm = {
                OperatingMode.TURBO: protocol_v2.V2Mode.TURBO,
                OperatingMode.HEAT: protocol_v2.V2Mode.HEAT,
                OperatingMode.COOL: protocol_v2.V2Mode.COOL,
            }.get(mode)
            if vm:
                await self._enqueue_command(protocol_v2.wrap_command(protocol_v2.encode_mode_button(vm)))
                await self._wait_for_mode_change(mode)

    async def _set_fan_v2(self, pct):
        cm = {
            OperatingMode.TURBO: protocol_v2.V2Mode.TURBO,
            OperatingMode.HEAT: protocol_v2.V2Mode.HEAT,
            OperatingMode.COOL: protocol_v2.V2Mode.COOL,
        }.get(self._state.mode, protocol_v2.V2Mode.HEAT)
        h = self._state.runtime_remaining_seconds // 3600
        m = (self._state.runtime_remaining_seconds % 3600) // 60
        inner = protocol_v2.encode_fan(
            pct, cm, self._state.target_temperature_c, self._state.beeps_muted or False, h, m
        )
        await self._enqueue_command(protocol_v2.wrap_command(inner))

    async def start_auto_reconnect(self) -> None:
        """Start the background reconnection loop if not already running."""
        if self._reconnect_task and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        """Continuously attempt reconnection when disconnected.

        ``establish_connection`` handles per-attempt retry internally.
        This outer loop covers reconnection after an unexpected
        disconnect, using a fixed delay between rounds.
        """
        while not self._shutdown:
            if self._connected:
                await asyncio.sleep(1)
                continue
            await asyncio.sleep(self._reconnect_delay)
            try:
                await self.connect()
                logger.info("BLE reconnection successful")
                self._notify_subscribers(self._state)
                if self.on_connect:
                    self.on_connect()
            except BleakNotFoundError:
                logger.warning("BLE reconnect failed: device not found")
            except Exception as exc:
                logger.warning("BLE reconnect failed: %s", exc)

    async def check_stale_data(self):
        if self._last_notification_time is None:
            return False
        return (datetime.now(UTC) - self._last_notification_time).total_seconds() > STALE_DATA_TIMEOUT_SECONDS

    @staticmethod
    def _mode_to_button(mode):
        return {
            OperatingMode.STANDBY: ButtonCode.OFF,
            OperatingMode.COOL: ButtonCode.COOL,
            OperatingMode.HEAT: ButtonCode.HEAT,
            OperatingMode.TURBO: ButtonCode.TURBO,
            OperatingMode.DRY: ButtonCode.DRY,
            OperatingMode.EXTENDED_HEAT: ButtonCode.EXTENDED_HEAT,
        }[mode]
