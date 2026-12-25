# 8BitDo Ultimate 3 for Xbox on Linux: L4, R4, PL and PR

Makes the four extra buttons of the **8BitDo Ultimate 3 Controller for Xbox**
usable as separate buttons in Steam Input, AntiMicroX and other SDL programs,
over the 2.4 GHz dongle. It is a small userspace service, no kernel module needed.

This is an independent hobby project, not affiliated with 8BitDo, Microsoft or
Valve. It comes without support.

## The problem

On the dongle the controller is an Xbox One (GIP) controller, `2dc8:2073`, handled
by the kernel driver `xpad`. Pressing L4, R4, PL or PR does send a USB packet, but
its 32 payload bytes are all zero, so no driver can tell which button it was.

## How it works

After a "report enable" message, and as long as a heartbeat follows every 400 ms,
the controller additionally sends its physical key state. Both messages are
transient; nothing is stored on the controller.

`u3_paddles.py` takes the controller over from `xpad`, keeps these reports enabled
and passes everything on as a virtual gamepad. When it stops, `xpad` gets the
controller back.

| Controller | Kernel | SDL | Steam (Elite layout) |
|---|---|---|---|
| L4 | `BTN_GRIPL` | paddle2 | upper left paddle |
| R4 | `BTN_GRIPR` | paddle1 | upper right paddle |
| PL | `BTN_GRIPL2` | paddle4 | lower left paddle |
| PR | `BTN_GRIPR2` | paddle3 | lower right paddle |
| Share | `KEY_RECORD` | misc1 | Share |

**The virtual gamepad identifies itself as an Xbox Elite Series 2** (`045e:0b00`).
SDL and Steam know that model to have four paddles; with the 8BitDo IDs, the SDL
version I tested picks a fixed mapping without paddles. Games therefore see an
Elite controller. `--native` keeps the 8BitDo IDs.

### Battery level

The service writes the battery level to `$XDG_RUNTIME_DIR/8bitdo-u3-battery.json`, for
example for a tray icon or a status bar:

```json
{"level": 2, "type": 2}
```

`level` goes from 0 (low) to 3 (full); the controller reports nothing finer and does
not say whether it is charging. `type` 0 means no battery information. After
connecting, it can take about 20 seconds until the file appears. It is removed when
the controller disconnects.

## Status

Tested with one controller: firmware 1.14, 2.4 GHz dongle, CachyOS (Arch), kernels 7.3.9
and 7.4.0.

| | |
|---|---|
| L4, R4, PL, PR in Steam (in a game) and AntiMicroX | works |
| Sticks, triggers, D-pad, other buttons | passed on |
| Share, rumble (strong and weak motor) | works (tested on the virtual gamepad, not in Steam) |
| Battery level | works, levels 3 and 2 seen so far |
| Switching off and on, suspend, reboot | works, the service reconnects by itself |
| USB cable | same USB ID as the dongle, not yet tested with this service |
| USB ID `2dc8:2072` | accepted because it was seen on Windows, not tested |
| Bluetooth, Ultimate 3-mode, Ultimate 3E, Ultimate 2 | not supported |

Known limits:

- No gyro. According to [rhtenhove's research](https://github.com/rhtenhove/8bitdo-ultimate3-gip)
  the dongle does not deliver gyro data.
- The same project found that the controller reports raw stick positions while the
  key reports are enabled, so deadzones from the 8BitDo profile do not apply. Set
  them in Steam or in the game.

## Installation

Needed: Python 3, `python-evdev` and `pyusb`. On Arch:

```sh
sudo pacman -S --needed python-evdev python-pyusb
```

On other distributions, check that your `python-evdev` already knows the paddle
buttons. This must print a number:

```sh
python3 -c "from evdev import ecodes; print(ecodes.BTN_GRIPL)"
```

Then, in the folder of this repository:

```sh
sudo install -Dm644 71-8bitdo-u3.rules /etc/udev/rules.d/71-8bitdo-u3.rules
sudo udevadm control --reload
sudo udevadm trigger --action=change --subsystem-match=usb --attr-match=idVendor=2dc8
sudo udevadm trigger --action=change --name-match=uinput
install -Dm755 u3_paddles.py ~/.local/bin/8bitdo-u3
install -Dm644 8bitdo-u3.service ~/.config/systemd/user/8bitdo-u3.service
systemctl --user daemon-reload
systemctl --user enable --now 8bitdo-u3
```

The udev rules give the logged-in user access to the controller's USB device and to
`/dev/uinput`.

Check it with `systemctl --user status 8bitdo-u3`; the log is in
`journalctl --user -u 8bitdo-u3`. A connected controller shows up as
`connected: 2dc8:2073 firmware 0114 -> /dev/input/event…`.

### Update

Repeat the two `install` commands for `u3_paddles.py` and `8bitdo-u3.service`, then:

```sh
systemctl --user daemon-reload
systemctl --user restart 8bitdo-u3
```

### Uninstall

```sh
systemctl --user disable --now 8bitdo-u3
rm ~/.local/bin/8bitdo-u3 ~/.config/systemd/user/8bitdo-u3.service
sudo rm /etc/udev/rules.d/71-8bitdo-u3.rules
```

## Protocol

64 byte packets, the rest is zero. `SEQ` counts from 1 to 255.

| Purpose | Packet |
|---|---|
| Report enable | `13 00 SEQ 3c 04 07 00 01 00` |
| Heartbeat, every 400 ms | `13 00 SEQ 3c 04 55 00 00 00` |
| Key state from the controller | `12 00 SEQ 3c 04 00 03 00 …` |

The key state is a little-endian 32 bit value at payload byte 16 (packet byte 20):

| Button | Bit | |
|---|---|---|
| L4 | `0x00200000` | |
| R4 | `0x40000000` | |
| PL | `0x02000000` | |
| PR | `0x04000000` | |
| Star | `0x00010000` | from rhtenhove, not used here |
| Square | `0x08000000` | from rhtenhove, not used here |
| Share | `0x20000000` | from rhtenhove, not used here |

The battery level is in the status message `0x03`, in the first payload byte: bits 0
and 1 are the level, bits 2 and 3 the battery type.

The Ultimate 3E uses the enable parameter `0110` (`13 00 SEQ 3c 04 07 00 10 01`).
With it, the Ultimate 3 sent no key state; it needs `0001`. The normal input
reports (message `0x20`) continue alongside.

## Credits

- [man33li/8bitdo-3E-customuGui](https://github.com/man33li/8bitdo-3E-customuGui):
  the protocol analysis of the Ultimate 3E that this is based on.
- [rhtenhove/8bitdo-ultimate3-gip](https://github.com/rhtenhove/8bitdo-ultimate3-gip):
  independent research on the same controller, for Windows.
- The Linux `xpad` driver, as reference for the standard input, Share and rumble messages.

## License

[MIT](LICENSE)
