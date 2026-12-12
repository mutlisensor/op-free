# Firmware mods: coming soon

Changes to the OP-Z's own OS for features that new engines can't reach. This folder is the plan, and where
proposals and design notes live. **One mod has run on a device so far**: the button-debounce record, on the
author's own OP-Z and on a unit with worn switches ([design note](#design-note-button-debouncing)). It showed that the
bootloader accepts a changed OS when its CRC file matches ([Q-48](../research/OPEN_QUESTIONS.md)).

## How it will work: bring your own firmware

OP-FREE will never host firmware, modified firmware, or keys. Instead:

1. You download teenage engineering's official update file yourself ([get your own copy](../guides/extract-your-firmware.md)).
2. On the website you pick the mods you want and choose your file. It is read **in your browser**, never uploaded.
3. The builder checks that your file is exactly the version the mods were made for, applies each mod's small patch
   records, and gives you the modified update file to install in update mode.
4. To go back, you install the official file again.

The patch format and the rules for proposals: [propose a firmware mod](../guides/propose-a-firmware-mod.md). Patch
records go in `patches/` here. `tools/opz_fwpatch.py` checks them and applies them, offline, to an `os.ldr` you
read off your own OP-Z.

## Before anything ships

Recovery comes first. No mod is published until the project has proven, on a spare unit, that reinstalling the
official firmware brings back a unit after a deliberately bad image. Each mod then needs its own hardware check and
a written revert path.

Done so far [proven, 2026-12]: going back from a working patched OS (the debounce record) to the official 1.2.45 by
installing the official update through the drive in update mode. Still to do: the same after a deliberately bad
image ([recovery runbook](../research/crash-recovery.md#a-firmware-mod-back-to-the-official-os)).

## Planned mods

All research first; each will get a question in [OPEN_QUESTIONS.md](../research/OPEN_QUESTIONS.md) and a design note
here.

| Mod | What it would do | Status |
|---|---|---|
| **64-step sequencer** | Four pages of 16 steps per pattern | research |
| **Button debouncing** | Stop keys that double-trigger on some units | **proven on hardware**: [`patches/debounce-fix.json`](patches/debounce-fix.json), all hold-off times × 1.4; fewer double hits on a unit with bad switches, no regression and no missed fast taps ([design note](#design-note-button-debouncing)) |
| **Bluetooth audio** | Find out what the radio and the firmware can do | research |
| **New arpeggiator and *player* note styles** | More note styles for the step components | research |
| **Module updates** | Line module and DMX output improvements | research |
| **More CPU for instruments** | Raise the per-block overload line so instruments get more cycles | patch drafted offline; waits for recovery and a hardware measurement ([CPU headroom](../research/cpu-headroom.md)) |

Ideas welcome: open a *Firmware mod proposal* issue.

## Design note: button debouncing

Record: [`patches/debounce-fix.json`](patches/debounce-fix.json) (proven). Firmware studied: **1.2.45** (`opz.ldr`)
and the keyboard firmware **1.2.26** shipped with it (`SnakeKeyboardModule_DVT2`). Addresses are device addresses in
those files.

### What the OS does today

The keys are scanned by the keyboard microcontroller (a PSoC), not by the Blackfin. The Blackfin only tells it how
long a key's release is held off:

- `0x8010d5c8` runs on every sequencer tick (about every 20 ms [inferred: its timers step by 20]). It picks a
  hold-off time from the **active track**, the track whose sound you are playing (the sequencer's field `+0x30`;
  MIDI CC 102 on channel index 0 sets it, `0x8010fd48` → `0x80109800`) [code].
- `0x80131700` sends that time to the PSoC as message `0x14`, payload `01 <ms>`, **only when it differs from the
  last value sent** [code]. In practice it goes out when you change track, or when the condition below flips.
- The time, in milliseconds [code]:

  | Active track | Hold-off |
  |---|---|
  | kick, snare, perc, sample | 35 ms |
  | bass, lead, chord | 50 ms if the track's **release** in the current pattern is above 30, else 35 ms |
  | arpeggio | 30 ms |
  | FX1, FX2, tape, master, perform, module, lights, motion | 30 ms |

  Release is byte 5 of the track's sound block in the current pattern (pattern offset 21,056 + 18 × track,
  [patterns.md](../research/patterns.md)); it runs 0–255, so 30 is about 15 on the MIDI scale (CC 8). The current
  pattern is the sequencer's field `+0x44` [code].

### What the keyboard does with it

In the keyboard firmware [code, DVT2 build]:

- Message `0x14` is handled at `0x55b4` (dispatch table `0x1aae4`, entry `0x14`). It stores the second payload byte
  as is in one byte, `0x200000cd` (30 until the OS sends a value). **There is no range check or clamp**: any value
  0–255 is used as given.
- The key interrupt (`0x11348`) reports a **press at once**. A **release** is not reported straight away: the key's
  timer (one byte per key at `0x20000b08`) is loaded with the hold-off time, and only when it has counted down to
  zero is the release sent. A bounce in that time restarts the timer; a new press cancels it, so the key simply
  stays down. The countdown runs once per millisecond (`0x7c74`) [code; ms confirmed from the keyboard code].
- So a switch that chatters when it opens can no longer give a second press, as long as the chatter fits inside the
  hold-off. The cost: each release reaches the OS that much later, and two presses of the same key need a gap at
  least that long to count as two.

The EVT4 build of the keyboard firmware in the same update was not read.

### What the mod changes

Each of the four times is made 40 % longer, the threshold of 30 stays: **35 → 49 ms, 30 → 42 ms, 50 → 70 ms**. Four
places in `0x8010d5c8`, 14 bytes in one data block; no code moves and no branch or call changes [code]:

| Device address | Was | Becomes |
|---|---|---|
| `0x8010d608` | 35 (drums, sample; bass/lead/chord at low release) | 49 |
| `0x8010d614` | 30 (FX1 to motion) | 42 |
| `0x8010dcde` | 50 (bass/lead/chord at high release) | 70 |
| `0x8010dcf6` | 30 (arpeggio) | 42 |

49 and 42 fit the short immediate load the OS already uses (it holds −64…63), so those are one-byte changes. 70 does
not, so at `0x8010dcde` four short instructions are rewritten in the same 8 bytes: the threshold goes into a scratch
register (R2 instead of R1) and 70 is loaded with the 4-byte form. The low-release value 49 is still in R1 from
`0x8010d608` at that point, and the unchanged conditional move that follows picks between the two. Each edit's
`evidence` in the record gives the details [code]. All new values are well inside the keyboard's one-byte range.

### Hardware checks

1. **Boots and runs** [proven, 2026-12]: the patched `os.ldr` and its `os.crc32`, written with
   `tools/opz_os_write.py` in update mode, boot and run with no functional regression on the author's OP-Z. Way back:
   reinstall the official 1.2.45 in update mode ([recovery](../research/crash-recovery.md)). Installing through the
   official update-file route (the OP-Z's drive) has not been tried.
2. **The keys behave better** [proven, 2026-12]: a user with bad switches reports significantly fewer double
   triggers.
3. **No lost presses** [proven, 2026-12]: rapid taps and inputs register every hit with the patched firmware.
4. **The keyboard takes the new values** [code]: no clamp, see above.
5. **The way back works** [proven, 2026-12]: after the patched firmware, the official 1.2.45 update installed
   through the drive in update mode brought back the stock OS.

### Risks and revert

- A wrong encoding would show at once, as a crash or freeze after boot, because the routine runs on every tick.
  Check 1 rules that out on 1.2.45.
- Releases (note-offs) reach the OS 12–20 ms later than before, and a key repeated faster than its hold-off is
  merged into one press. Check 3 found no missed taps.
- Revert: reinstall teenage engineering's official firmware in update mode, through the drive (check 5).
