#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Userspace driver for the 8BitDo Ultimate 3 for Xbox: L4/R4/PL/PR as real buttons.

In Xbox (GIP) mode the controller sends an empty input report when one of the
extra buttons is pressed. After a "report enable" message, and as long as a
heartbeat follows every 400 ms, it additionally sends its physical key state.
Both messages are transient, nothing is stored on the controller.

This program takes the controller away from xpad while it runs, keeps the key
reports enabled and passes everything on as a virtual gamepad with four paddles:
  L4 -> BTN_GRIPL   R4 -> BTN_GRIPR   PL -> BTN_GRIPL2   PR -> BTN_GRIPR2
  Share -> KEY_RECORD
Rumble is forwarded to the controller. On exit xpad gets the controller back.

The battery level from the controller's status messages is written to
$XDG_RUNTIME_DIR/8bitdo-u3-battery.json, for tray icons and status bars.

By default the virtual gamepad identifies itself as an Xbox Elite Series 2, which
Steam knows to have four paddles; --native keeps the 8BitDo USB IDs.

Needs python-evdev, python-pyusb, write access to the USB device (udev rule) and
to /dev/uinput.
"""
import argparse
import glob
import json
import os
import select
import signal
import struct
import sys
import threading
import time

import usb.core
import usb.util
from evdev import AbsInfo, UInput, ecodes as e

VENDOR = 0x2DC8
PRODUCTS = (0x2073, 0x2072)
ELITE_ID = (0x045E, 0x0B00, 0x0511)

CMD_ACK, CMD_STATUS, CMD_GUIDE, CMD_RUMBLE = 0x01, 0x03, 0x07, 0x09
CMD_VENDOR_IN, CMD_VENDOR_OUT, CMD_INPUT = 0x12, 0x13, 0x20
OP_REPORT_ENABLE, OP_HEARTBEAT = 0x07, 0x55
HEARTBEAT_SECONDS = 0.4
REPLY_TIMEOUT = 3.0
KERNEL_INIT_SECONDS = 1.0

BATTERY_FILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                            "8bitdo-u3-battery.json")

KEY_REPORT = b"\x04\x00\x03"
PADDLES = {
    e.BTN_GRIPL: 0x00200000,
    e.BTN_GRIPR: 0x40000000,
    e.BTN_GRIPL2: 0x02000000,
    e.BTN_GRIPR2: 0x04000000,
}
BUTTONS = {  # bits of the first two payload bytes of an input report
    e.BTN_START: 0x0004, e.BTN_SELECT: 0x0008,
    e.BTN_A: 0x0010, e.BTN_B: 0x0020, e.BTN_X: 0x0040, e.BTN_Y: 0x0080,
    e.BTN_TL: 0x1000, e.BTN_TR: 0x2000, e.BTN_THUMBL: 0x4000, e.BTN_THUMBR: 0x8000,
}
STICK = AbsInfo(0, -32768, 32767, 16, 128, 0)
TRIGGER = AbsInfo(0, 0, 1023, 0, 0, 0)
HAT = AbsInfo(0, -1, 1, 0, 0, 0)
CAPABILITIES = {
    e.EV_KEY: [*BUTTONS, e.BTN_MODE, *PADDLES, e.KEY_RECORD],
    e.EV_ABS: [(e.ABS_X, STICK), (e.ABS_Y, STICK), (e.ABS_RX, STICK), (e.ABS_RY, STICK),
               (e.ABS_Z, TRIGGER), (e.ABS_RZ, TRIGGER), (e.ABS_HAT0X, HAT), (e.ABS_HAT0Y, HAT)],
    e.EV_FF: [e.FF_RUMBLE, e.FF_GAIN],
}


def log(text):
    print(text, flush=True)


def write_battery(status):
    """Status byte: bits 0-1 level (low..full), bits 2-3 battery type (0 = none)."""
    try:
        with open(BATTERY_FILE + ".tmp", "w") as f:
            json.dump({"level": status & 0x03, "type": status >> 2 & 0x03}, f)
        os.replace(BATTERY_FILE + ".tmp", BATTERY_FILE)
    except OSError as err:
        log(f"cannot write {BATTERY_FILE}: {err}")


def remove_battery():
    try:
        os.remove(BATTERY_FILE)
    except FileNotFoundError:
        pass


class Gamepad:
    """Virtual gamepad: turns GIP messages into events and effects into rumble."""

    def __init__(self, native_id=None):
        vendor, product, version = native_id or ELITE_ID
        name = "8BitDo Ultimate 3" if native_id else "Microsoft X-Box One Elite 2 pad"
        self.ui = UInput(CAPABILITIES, name=name, vendor=vendor, product=product,
                         version=version, bustype=e.BUS_USB, phys="8bitdo-u3", max_effects=16)
        self.state = {}
        self.effects = {}   # id -> (strong, weak, seconds or None)
        self.playing = {}   # id -> end time or None
        self.gain = 1.0

    def close(self):
        self.ui.close()

    def emit(self, values):
        changed = [(key, value) for key, value in values.items() if self.state.get(key) != value]
        for (etype, code), value in changed:
            self.state[(etype, code)] = value
            self.ui.write(etype, code, value)
        if changed:
            self.ui.syn()

    def handle_message(self, kind, payload):
        if kind == CMD_INPUT and len(payload) >= 14:
            bits, lt, rt, lx, ly, rx, ry = struct.unpack_from("<HHHhhhh", payload)
            values = {(e.EV_KEY, code): int(bool(bits & mask)) for code, mask in BUTTONS.items()}
            values.update({
                (e.EV_ABS, e.ABS_Z): lt, (e.EV_ABS, e.ABS_RZ): rt,
                (e.EV_ABS, e.ABS_X): lx, (e.EV_ABS, e.ABS_Y): ~ly,
                (e.EV_ABS, e.ABS_RX): rx, (e.EV_ABS, e.ABS_RY): ~ry,
                (e.EV_ABS, e.ABS_HAT0X): bool(bits & 0x0800) - bool(bits & 0x0400),
                (e.EV_ABS, e.ABS_HAT0Y): bool(bits & 0x0200) - bool(bits & 0x0100),
            })
            if len(payload) >= 32:
                values[(e.EV_KEY, e.KEY_RECORD)] = payload[-18] & 1
            self.emit(values)
        elif kind == CMD_GUIDE and payload:
            self.emit({(e.EV_KEY, e.BTN_MODE): int(bool(payload[0] & 3))})
        elif kind == CMD_VENDOR_IN and payload[:3] == KEY_REPORT and len(payload) >= 20:
            keys = struct.unpack_from("<I", payload, 16)[0]
            self.emit({(e.EV_KEY, code): int(bool(keys & mask)) for code, mask in PADDLES.items()})

    def handle_feedback(self):
        """Process pending force feedback requests from games."""
        for event in self.ui.read():
            if event.type == e.EV_UINPUT and event.code == e.UI_FF_UPLOAD:
                upload = self.ui.begin_upload(event.value)
                effect = upload.effect
                if effect.type == e.FF_RUMBLE:
                    rumble = effect.u.ff_rumble_effect
                    length = effect.ff_replay.length
                    self.effects[effect.id] = (rumble.strong_magnitude, rumble.weak_magnitude,
                                               length / 1000 if length else None)
                upload.retval = 0
                self.ui.end_upload(upload)
            elif event.type == e.EV_UINPUT and event.code == e.UI_FF_ERASE:
                erase = self.ui.begin_erase(event.value)
                self.effects.pop(erase.effect_id, None)
                self.playing.pop(erase.effect_id, None)
                erase.retval = 0
                self.ui.end_erase(erase)
            elif event.type == e.EV_FF and event.code == e.FF_GAIN:
                self.gain = min(event.value, 0xFFFF) / 0xFFFF
            elif event.type == e.EV_FF and event.code in self.effects:
                if event.value > 0:
                    seconds = self.effects[event.code][2]
                    self.playing[event.code] = seconds and time.monotonic() + seconds * event.value
                else:
                    self.playing.pop(event.code, None)

    def rumble(self):
        """Current motor strength (strong, weak), expired effects removed."""
        now = time.monotonic()
        self.playing = {i: end for i, end in self.playing.items() if end is None or end > now}
        active = [self.effects[i] for i in self.playing if i in self.effects]
        return tuple(min(0xFFFF, int(sum(effect[n] for effect in active) * self.gain)) for n in (0, 1))

    def next_rumble_end(self):
        return min((end for end in self.playing.values() if end is not None), default=None)


class Session:
    """One connected controller, from takeover to disconnect."""

    def __init__(self, dev, native):
        self.dev = dev
        self.native = native
        self.sequence = 0
        self.send_lock = threading.Lock()
        self.error = None
        self.last_reply = None
        self.battery = None
        self.stopping = False
        self.wake_r, self.wake_w = os.pipe()

    def send(self, build):
        with self.send_lock:
            self.sequence = self.sequence % 255 + 1
            self.dev.write(self.ep_out, build(self.sequence), 500)

    def send_vendor(self, opcode, parameter=0):
        payload = struct.pack("<BHH", 4, opcode, parameter).ljust(60, b"\0")
        self.send(lambda seq: bytes((CMD_VENDOR_OUT, 0, seq, len(payload))) + payload)

    def send_rumble(self, strong, weak):
        motors = (0x00, 0x0F, 0, 0, strong >> 9, weak >> 9, 0xFF, 0x00, 0xFF)
        self.send(lambda seq: bytes((CMD_RUMBLE, 0, seq, len(motors), *motors)))

    def handle_packet(self, data):
        if len(data) < 4:
            return
        kind, flags, sequence, length = data[:4]
        if flags & 0x80 or length & 0x80:
            return  # fragmented messages carry no input
        if flags & 0x10:
            ack = struct.pack("<7BHHH", CMD_ACK, 0x20, sequence, 9, 0, kind,
                              0x20 | flags & 0x0F, length, 0, 0)
            with self.send_lock:
                self.dev.write(self.ep_out, ack, 500)
        if kind == CMD_VENDOR_IN:
            self.last_reply = time.monotonic()
        if kind == CMD_STATUS and length >= 4 and len(data) >= 8:
            if data[4] != self.battery:
                self.battery = data[4]
                log(f"status: {data[4:4 + length].hex(' ')}")
                write_battery(self.battery)
        self.pad.handle_message(kind, data[4:4 + length])

    def read_loop(self):
        try:
            while not self.stopping:
                try:
                    data = self.dev.read(self.ep_in, 64, 500)
                except usb.core.USBTimeoutError:
                    continue
                self.handle_packet(bytes(data))
        except Exception as err:  # reported by the main thread
            self.error = err
            os.write(self.wake_w, b"x")

    def main_loop(self, stop_fd):
        """Returns True if the program should end."""
        self.send_vendor(OP_REPORT_ENABLE, 1)
        next_beat = time.monotonic()
        sent_rumble = (0, 0)
        while True:
            now = time.monotonic()
            if now >= next_beat:
                self.send_vendor(OP_HEARTBEAT)
                next_beat = now + HEARTBEAT_SECONDS
                if self.last_reply and now - self.last_reply > REPLY_TIMEOUT:
                    raise RuntimeError("controller stopped answering")
            wait_until = min(next_beat, self.pad.next_rumble_end() or next_beat)
            ready = select.select([self.pad.ui.fd, self.wake_r, stop_fd], [], [],
                                  max(0.0, wait_until - now))[0]
            if stop_fd in ready:
                return True
            if self.wake_r in ready:
                raise self.error
            if self.pad.ui.fd in ready:
                self.pad.handle_feedback()
            rumble = self.pad.rumble()
            if rumble != sent_rumble:
                self.send_rumble(*rumble)
                sent_rumble = rumble

    def run(self, stop_fd):
        dev = self.dev
        intf = dev.get_active_configuration()[(0, 0)]
        self.ep_in = next(ep.bEndpointAddress for ep in intf if ep.bEndpointAddress & 0x80)
        self.ep_out = next(ep.bEndpointAddress for ep in intf if not ep.bEndpointAddress & 0x80)
        self.pad = None
        reader = None
        if dev.is_kernel_driver_active(0):
            dev.detach_kernel_driver(0)
        try:
            usb.util.claim_interface(dev, 0)
            native_id = (dev.idVendor, dev.idProduct, dev.bcdDevice) if self.native else None
            self.pad = Gamepad(native_id)
            reader = threading.Thread(target=self.read_loop, daemon=True)
            reader.start()
            log(f"connected: {dev.idVendor:04x}:{dev.idProduct:04x} firmware {dev.bcdDevice:04x} "
                f"-> {self.pad.ui.device.path if self.pad.ui.device else 'virtual gamepad'}")
            return self.main_loop(stop_fd)
        finally:
            self.stopping = True
            if reader:
                reader.join(2)
            if self.pad:
                self.pad.close()
            remove_battery()
            try:
                usb.util.release_interface(dev, 0)
                dev.attach_kernel_driver(0)
            except usb.core.USBError:
                pass  # unplugged or switched off
            usb.util.dispose_resources(dev)
            os.close(self.wake_r)
            os.close(self.wake_w)


def find_controller():
    """(bus, device) of a connected controller, read from sysfs without touching USB."""
    for path in glob.glob("/sys/bus/usb/devices/*/idProduct"):
        base = os.path.dirname(path)
        try:
            vendor, product, bus, dev = (
                open(f"{base}/{name}").read().strip()
                for name in ("idVendor", "idProduct", "busnum", "devnum"))
        except OSError:
            continue
        if int(vendor, 16) == VENDOR and int(product, 16) in PRODUCTS:
            return int(bus), int(dev)
    return None


def main():
    parser = argparse.ArgumentParser(description="L4/R4/PL/PR for the 8BitDo Ultimate 3 for Xbox")
    parser.add_argument("--native", action="store_true",
                        help="keep the 8BitDo USB IDs instead of posing as an Xbox Elite Series 2")
    args = parser.parse_args()

    if not os.access("/dev/uinput", os.W_OK):
        sys.exit("no write access to /dev/uinput, is the udev rule installed?")

    stop_r, stop_w = os.pipe()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: os.write(stop_w, b"x"))

    log("waiting for controller")
    reported = None
    while not select.select([stop_r], [], [], 1.0)[0]:
        where = find_controller()
        if where is None:
            reported = None
            continue
        node = "/dev/bus/usb/{:03d}/{:03d}".format(*where)
        if not os.access(node, os.W_OK):
            if reported != where:
                log(f"no write access to {node}, is the udev rule installed?")
                reported = where
            continue
        if select.select([stop_r], [], [], KERNEL_INIT_SECONDS)[0]:
            break
        dev = usb.core.find(custom_match=lambda d: (d.bus, d.address) == where)
        if dev is None:
            continue
        try:
            if Session(dev, args.native).run(stop_r):
                break
        except (usb.core.USBError, RuntimeError, OSError) as err:
            log(f"disconnected: {err}")
    log("stopped")


if __name__ == "__main__":
    sys.exit(main())
