-- SPDX-License-Identifier: GPL-3.0-or-later
-- greybeard-ale: the Yaesu SCU-17's USB audio CODEC is never a PipeWire device, for any session.
--
-- The CODEC (USB 08bb:29b3, ALSA card CODEC, /dev/snd/by-id/usb-Burr-Brown_from_TI_USB_Audio_CODEC-00)
-- carries the FT-897D's DATA jack: what plays into it goes to the transmitter's audio input. It
-- belongs to gale-rx (capture) and gale-key (play, only when keyed), through the group scu17-audio
-- (tools/udev/71-greybeard-scu17-audio.rules), and to no desktop or kiosk session. Alex's ruling,
-- 2026-11-26: the default audio route to it was a design flaw.
--
-- 1. The CODEC's ALSA device is disabled: no PipeWire node, so no session can make it a sink or a
--    source, default or chosen. Matched both by its device name and by its USB ids.
-- 2. The internal card (HDA Intel PCH) is preferred, so it is every session's default sink.
--
-- WirePlumber 0.4 (Gangleri: 0.4.17) reads it from /etc/wireplumber/main.lua.d/ (every user) and
-- from ~/.config/wireplumber/main.lua.d/ (one user). scripts/install_rx_root_gangleri.sh installs
-- it in both places for the kiosk user, and system-wide. It takes effect when WirePlumber starts.

table.insert(alsa_monitor.rules, {
  matches = {
    { { "device.name", "equals", "alsa_card.usb-Burr-Brown_from_TI_USB_Audio_CODEC-00" } },
    { { "device.vendor.id", "equals", "0x08bb" }, { "device.product.id", "equals", "0x29b3" } },
  },
  apply_properties = { ["device.disabled"] = true },
})

table.insert(alsa_monitor.rules, {
  matches = {
    { { "node.name", "matches", "alsa_output.pci-0000_00_1f.3.*" } },
  },
  apply_properties = { ["priority.session"] = 2000, ["priority.driver"] = 2000 },
})
