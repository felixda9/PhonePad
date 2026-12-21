<h1 align="center">PhonePad</h1>

<p align="center">Your phone as a trackpad and keyboard for your Windows PC.</p>

<p align="center">
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?style=flat-square" alt="Windows 10 | 11">
  <img src="https://img.shields.io/badge/Python-3.8%2B-3776AB?style=flat-square" alt="Python 3.8+">
  <img src="https://img.shields.io/badge/dependencies-none-30d158?style=flat-square" alt="No dependencies">
  <img src="https://img.shields.io/badge/license-MIT-lightgrey?style=flat-square" alt="MIT license">
</p>

<p align="center"><img src="assets/screens.png" alt="PhonePad on an iPhone" width="100%"></p>

## Features

- Trackpad with Windows gestures: scroll, pinch, switch desktops and apps
- iPhone-style keyboard with keys you can hold, so games work
- Typing box: see what you type, tap to move the cursor
- Live view of the laptop screen (optional)
- Wi-Fi or [Tailscale](https://tailscale.com)
- One Python file, nothing to install

## Quick start

1. Install [Python](https://www.python.org/downloads/) 3.8 or newer.
2. Run `Start PhonePad.bat`.
3. Scan the QR code with your phone.

Add the page to your Home Screen to open it like an app.

## Gestures

| Gesture | Action |
| --- | --- |
| 1 finger | Move the pointer |
| Tap | Click |
| Tap, then touch and slide | Drag |
| 2-finger tap | Right-click |
| 2 fingers | Scroll |
| Pinch | Zoom |
| 3-finger tap | Middle-click |
| 3 fingers ← → | Switch desktop |
| 3 fingers ↑ ↓ | Task View, show desktop |
| 4 fingers ← → | Switch apps |

Hold ⌨ to switch between the PhonePad and iPhone keyboards.

## Tailscale

With Tailscale on both devices, scan the Tailscale QR code to use PhonePad from anywhere. `Start PhonePad (Tailscale only).bat` hides it from the local network.

## Notes

- Only a phone with the key from the QR code can connect. Delete `phonepad.json` to make a new one.
- If Windows asks about the firewall, allow it.
- To control admin windows, run PhonePad as administrator.

## License

[MIT](LICENSE)
