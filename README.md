# SpinCoaterAutomationMidas

Driving **Midas SPIN-1200D** spin coaters from one PC over Ethernet.
Each coater's front-panel keypad talks to its mainboard over a
four-wire RS-232 link. A WIZ752SR serial-to-Ethernet board cuts into
that link, and the PC sits in the middle: it passes the frames through
so the keypad keeps working, and it can run a step itself, from a web
page that controls every coater on the network.

## Quickstart

What you need for each coater: a **WIZ752SR-125** board (two RS-232
channels), two DB9 screw-terminal adapters on the cut JP4 wires (see
[Wiring](#wiring)), and a LAN cable to the same network as the PC.

**1. Wire the board.** Channel 0 goes to the DB9 on the mainboard side,
channel 1 to the DB9 on the keypad side.

| WIZ752SR | TCP port | DB9 | Faces |
|---|---|---|---|
| Channel #0 (RS-232C-1) | 5000 | mainboard | mainboard |
| Channel #1 (RS-232C-2) | 5001 | keypad | keypad |

**2. Set up the board** with the WIZnet S2E Configuration Tool
([utils/wizconfig_s2e_tool_1.6.3_signed.exe](utils/wizconfig_s2e_tool_1.6.3_signed.exe),
Windows): Device Search, pick the board, change these, Apply Settings.
Close the tool's Terminal afterwards: a channel takes one client at a
time.

| Setting | Value | Why |
|---|---|---|
| Network | **Static**, one address per coater (e.g. 192.168.1.111, .112) | `coaters.toml` names each coater by address; DHCP can hand out a new one after a reboot |
| Operation mode (both channels) | TCP server | the PC connects to the board |
| Local port | 5000 (channel 0), 5001 (channel 1) | the ports the software expects |
| Baud rate (both channels) | **19200**, 8 data bits, parity NONE, 1 stop bit | the JP4 link's own speed; the factory 115200 garbles every frame |
| Flow control | NONE | JP4 has no handshake lines |
| Inactivity timer | 0 | otherwise the board drops an idle connection |
| TCP keep-alive | Enable (default) | lets the board notice a lost PC |

**3. Install** (Python 3.12 or newer):

```sh
git clone https://github.com/coport-uni/SpinCoaterAutomationMidas.git
cd SpinCoaterAutomationMidas
python -m venv .venv
.venv/Scripts/activate        # Windows; on Linux: . .venv/bin/activate
pip install -e ".[test]"
python -m pytest              # needs no hardware
```

**4. List your coaters** in [coaters.toml](coaters.toml), one
`[[coater]]` table each:

```toml
[[coater]]
id = "coater1"            # used in URLs
name = "Coater 1"         # shown on the page
host = "192.168.1.111"    # the WIZ752SR's address
```

**5. Check each board.** `identify` only listens. The keypad channel
must show `keypad`; the mainboard channel stays `silent` until frames
are forwarded to it, because the mainboard only answers the keypad.
`garbled` means bytes arrive but no frame: the baud rate is wrong.

```console
$ python -m spincoater_midas.bridge --host 192.168.1.111 identify
silent      socket://192.168.1.111:5000
keypad      socket://192.168.1.111:5001
```

**6. Start the server** and open `http://127.0.0.1:8080/`:

```sh
python -m spincoater_midas.server --config coaters.toml --log-dir logs
```

Pick a coater with the tabs at the top. Put a substrate on its chuck,
switch VACUUM on (on the page or the machine), set the speed, ACL and
step time, and press START/STOP. STOP ALL stops every coater.

> **Keep the server running while anyone uses the machines.** The
> keypad no longer reaches the mainboard by itself: with no server,
> the front panel is dead. If the server stops, each mainboard stops its
> spindle on its own and keeps the vacuum on.

<p align="center">
  <a href="docs/media/videos/20261207_1335_two_coaters_ethernet.mp4">
    <img src="docs/media/videos/20261207_1335_two_coaters_ethernet.gif" width="480"
         alt="Two spin coaters driven from one laptop web page: vacuum switched on for each from its tab, both started, both chucks spinning at 2100 rpm, both runs completed">
  </a>
  <br>
  <sub>One web page, two coaters over Ethernet (2026-12-07): VACUUM on
  for each coater from its tab, START on both, both chucks at 2100 rpm
  (ACL 5 s, 10 s), both runs completed at peaks of 2101 and 2100 rpm
  (3x speed, captions burned in). Click for the full 68 s video.</sub>
</p>

<p align="center">
  <img src="docs/media/images/setup_two_coaters_ethernet.jpg" width="720"
       alt="Two SPIN-1200D coaters side by side, each with an orange printed case on its right side holding a WIZ752SR board and two DB9 joints, LAN cables running to the network, and a laptop showing the web page with Coater 1 and Coater 2 tabs">
  <br>
  <sub>The bench: two coaters, each with a WIZ752SR in a printed case on
  its right side, and the laptop running the server.</sub>
</p>

<p align="center">
  <img src="docs/front_panel_buttons.jpg" width="720"
       alt="SPIN-1200D front panel with the keypad board removed and lying beside it">
</p>

The rest of this README is written for someone who has never used this
coater. It walks through the machine, what was measured, and how the
pieces fit together. Every number comes from a recording on the bench;
the raw evidence is linked in each section.

## Contents

1. [Quickstart](#quickstart)
2. [Software](#software)
3. [Status](#status)
4. [The machine in one picture](#the-machine-in-one-picture)
5. [Using the coater by hand](#using-the-coater-by-hand)
6. [Inside the keypad](#inside-the-keypad)
7. [The JP4 link](#the-jp4-link)
8. [What happens during a run](#what-happens-during-a-run)
9. [Bench setup](#bench-setup)
10. [Web control](#web-control)
11. [Example session](#example-session)
12. [Safety rules](#safety-rules)
13. [Open questions](#open-questions)
14. [Glossary](#glossary)
15. [Where to find things](#where-to-find-things)
16. [Vendor material](#vendor-material)

## Software

```
spincoater_midas/jp4_protocol.py   frame parser and builder (both directions)
spincoater_midas/bridge.py         PC in the middle: identify, listen, forward, run one step
spincoater_midas/profile.py        speed ramp for one step, as the keypad makes it
spincoater_midas/server.py         web page + REST API, one bridge per coater
spincoater_midas/web/index.html    the page: a copy of the machine's front panel, one tab per coater
coaters.toml                       the coaters the server drives
tests/                             pytest suite; fixtures are recorded frames
claude_test/wiz752sr/              WIZ752SR tool, loopback test, run check, bench sessions
claude_test/readme_figures/        script that draws the figures in this README
docs/                              protocol notes, measurements, photos, media
```

How the pieces connect:

```mermaid
flowchart LR
    PC["PC<br/>server: one bridge per coater<br/>page at 127.0.0.1:8080"] --- NET["LAN switch / router<br/>192.168.1.x"]
    NET --- W1["WIZ752SR, coater 1<br/>TCP 5000 + 5001"]
    NET --- W2["WIZ752SR, coater 2<br/>TCP 5000 + 5001"]
    W1 -- "ch #1: keypad side" --- K1["Keypad 1"]
    W1 -- "ch #0: mainboard side" --- M1["Mainboard 1"]
    W2 -- "ch #1: keypad side" --- K2["Keypad 2"]
    W2 -- "ch #0: mainboard side" --- M2["Mainboard 2"]

    classDef pc fill:#eef4fc,stroke:#2a78d6,color:#11161d
    classDef wiz fill:#fbeee9,stroke:#c8643c,color:#11161d
    classDef coater fill:#e7efe9,stroke:#2f7d55,color:#11161d
    class PC,NET pc
    class W1,W2 wiz
    class K1,M1,K2,M2 coater
```

Each coater keeps its own JP4 link: the keypad's frames go up channel
#1 to the PC, and the PC sends them (or its own) down channel #0 to the
mainboard. Adding a coater means adding a board and a `[[coater]]`
table.

Each JP4 line is opened as a pyserial URL, `socket://HOST:PORT`, so the
bridge reads and writes the WIZ752SR channels as if they were serial
ports. A line that drops (board power cycled, LAN cable pulled) counts
as a silent side: a run stops, and the line is reopened every second
until the board answers again. A line that stays silent for 5 s is
reopened too, in case the board dropped the connection without the PC
noticing.

Decode frames in Python:

```python
from spincoater_midas import jp4_protocol as jp4

jp4.parse_keypad_frame("C2102D40300073")
# KeypadCommand(speed_rpm=1234, vacuum=True, run=True, ...)

jp4.parse_mainboard_frame("38200D40000065")
# MainboardStatus(vacuum_reading=643, speed_rpm=1232, tail='0000')

jp4.build_keypad_frame(jp4.KeypadCommand(speed_rpm=1234, vacuum=True, run=True))
# b'\x02C2102D40300073\x03'
```

A frame from the keypad also parses as a mainboard frame (both are
twelve hex-looking characters), so always parse by the line it came
from.

### The bridge from the terminal

The bridge works on one coater at a time. Stop the server first: each
WIZ752SR channel accepts one client.

```sh
B="python -m spincoater_midas.bridge --host 192.168.1.111"
$B identify                                  # which channel hears what
$B --log listen.csv listen --seconds 30      # writes nothing
$B --log forward.csv forward --seconds 600   # panel works as before
$B --log run.csv run --rpm 1234 --accel 5 --hold 5 --yes   # operator present
```

`--host` stands for `--keypad-port socket://HOST:5001
--mainboard-port socket://HOST:5000`; give those two instead for other
ports.

`run` keeps forwarding until the vacuum is on (switched at the
keypad), the spindle is still and the vacuum reading is at least 400
(a substrate is held), counts down 3 s, then drives the step. It stops
the spindle (speed 0, run off, vacuum kept on) when the step ends or as
soon as:

- a key changes the keypad frame (START/STOP and VACUUM do),
- the keypad or the mainboard sends nothing for 0.5 s, which includes a
  dropped network connection,
- the vacuum reading falls below `--min-vacuum` (default 400),
- the operator presses Ctrl+C.

`--start-vacuum` sets the reading needed to start, if it should be
higher than the stop limit. After a run, the bridge holds the spindle
at 0 rpm until the keypad is idle, so a keypad recipe started during
the run does not take over.

Mainboard frames keep reaching the keypad during a run, but the keypad
does not know the PC is running, so its LCD stays on STANDBY with
`Act 0rpm`; only the vacuum value follows. Watch the speed on the PC.

### Bench results over Ethernet

2026-12-07, two coaters, logs in
[claude_test/wiz752sr/sessions/](claude_test/wiz752sr/sessions/). The
boards were still on DHCP that day and answered at .115 (coater 1) and
.114 (coater 2).

| Test | Coater 1 | Coater 2 |
|---|---|---|
| `identify` | keypad on 5001, mainboard 5000 silent | same |
| `listen` 10 s, `forward` 30 s | 218 keypad / 217 mainboard frames, 0 bad | 207 / 207, 0 bad |
| One server per coater (`--coater-host`, ports 8001 and 8002) | both links up | both links up |
| Second client on a board in use | refused, reported as busy | |
| Web run, 1234 rpm, ACL 5 s, 5 s, one server per coater | completed; Act 185, 420, 720, 953, 1192 during ACL, then 1220-1237 rpm; vacuum 640-642 | completed; Act 1231-1232 rpm in the hold; vacuum 624-655 |
| Both coaters started together from one server (`--config`) | completed, peak 1234 rpm | completed, peak 1233 rpm |

The countdown on coater 2 was cancelled once with "spindle is still
turning": the mainboard reported 1-8 rpm while the substrate was being
placed by hand. Nothing was sent to the motor; the next try ran.

Forwarding runs at about 7 frames a second each way, against 14 with
the PC on a local serial port: each leg through the WIZ752SR takes
60-75 ms, of which the network is about 5 ms and the 16 bytes on the
wire 8 ms. That is well inside the 0.5 s silence limit, and the
keypad's own ramp is timed by its clock, so recipes still run to time.
During a PC run the PC sends a frame every 52 ms whatever the reply
time.

## Status

```mermaid
flowchart LR
    S1["<b>1 · Explore</b><br/>chips, JP4 pinout, voltages<br/><i>done</i>"]
    S2["<b>2 · Listen</b><br/>decode both directions<br/><i>done</i>"]
    S3["<b>3 · Parser</b><br/>Python module + tests<br/><i>done</i>"]
    S4["<b>4 · PC in the middle</b><br/>forward + override<br/><i>done, bench-verified</i>"]
    S5["<b>5 · PC control</b><br/>web page + REST API, one step<br/><i>done, bench-verified</i>"]
    S6["<b>6 · Ethernet</b><br/>WIZ752SR, several coaters, one server<br/><i>done, bench-verified</i>"]
    S7["<b>7 · Recipes</b><br/>multi-step recipes from the PC<br/><i>not started</i>"]
    S1 --> S2 --> S3 --> S4 --> S5 --> S6 --> S7

    classDef done fill:#d8eedd,stroke:#2f7d55,color:#11161d
    classDef todo fill:#eceff3,stroke:#9aa3b0,color:#11161d
    class S1,S2,S3,S4,S5,S6 done
    class S7 todo
```

One PC runs two coaters over Ethernet: from the terminal
(`bridge run`, one coater) or from one web page (`server`, every coater
in `coaters.toml`). Every run in this README was made on the bench with
the operator present.

## The machine in one picture

The coater is two boards joined by one four-wire cable (header **JP4**
on the keypad board). The keypad board is not a dumb button matrix: it
has its own microcontroller, draws the LCD, stores recipes and
generates the speed ramp. The mainboard drives the motor and the
vacuum, and reports what it measures.

```mermaid
flowchart LR
    subgraph KP["Keypad board MS-SN-KB12D"]
        direction TB
        B["10 buttons"] --> MCU["ATmega128A"]
        MCU --> LCD["20x4 LCD"]
        MCU <--> EE["24LC256 EEPROM<br/>(recipes, probably)"]
        MCU <--> TX["SP3232 RS-232<br/>transceiver"]
    end
    subgraph MB["Mainboard"]
        direction TB
        M["motor"]
        V["vacuum valve<br/>and gauge"]
    end
    TX -- "Blue: commands<br/>19200 bps" --> MB
    MB -- "White: measurements<br/>19200 bps" --> TX
    MB -- "Red +5 V, Black GND" --> KP

    classDef board fill:#eef4fc,stroke:#2a78d6,color:#11161d
    class KP,MB board
```

## Using the coater by hand

The front panel has ten buttons:

| Group | Buttons |
|---|---|
| Right block | START/STOP, EDIT, VACUUM, ENTER, RCP SEL (skip), PAUSE (digit sel) |
| Arrows | Left, Up, Down, Right |

The LCD has four lines. This is the idle screen:

```
STANDBY Stp01/05 V A     machine state · step 1 of 5 · V = vacuum on · recipe A
Set 015.0    2100rpm     step time in seconds · set speed
Act   0.0       0rpm     time counter · actual speed
ACL00.0sec  Vac -000     acceleration (ramp) time · vacuum reading
```

States seen so far: `STANDBY`, `EDIT`, `RUN`, `END`.

A run as performed on the bench:

1. Put the substrate on the chuck.
2. Press **VACUUM**. The `V` appears and `Vac` climbs (about -642 with
   a wafer, about -163 with an empty chuck).
3. Press **START**. The LCD shows `RUN`; `ACL` counts down while the
   speed ramps, then `Act` counts the step time down.
4. The LCD shows `END` when the last step is done.
5. Press **VACUUM** again to release the substrate.

> **Every step in the recipe runs.** The first test run used a recipe
> with five steps (`Stp01/05`) and all five ran. Check the step count
> on the top line before pressing START. A step with `Set 0000rpm` did
> **not** stop the chuck: it kept spinning at the previous speed.

Editing values, deleting steps and the RCP SEL key are described in
[docs/front_panel_operation.md](docs/front_panel_operation.md). Some of
it comes from fragments of the manual and is marked as such.

<p align="center">
  <img src="docs/media/videos/20261117_0858_setpoint_edits_timelapse.gif" width="480"
       alt="Time-lapse of the keypad LCD while the speed, time and ACL values are edited one by one">
  <br/><sub>Editing set speed, time and ACL (12x time-lapse).</sub>
</p>

## Inside the keypad

<table>
  <tr>
    <td width="50%"><img src="docs/KakaoTalk_20261117_162441136.jpg" alt="Keypad board: ATmega128A microcontroller in the centre"></td>
    <td width="50%"><img src="docs/KakaoTalk_20261117_162441136_04.jpg" alt="Keypad board edge with the 6-pin JP3 and the 4-pin JP4 headers"></td>
  </tr>
  <tr>
    <td>ATmega128A, the keypad's own microcontroller.</td>
    <td>JP3 (6-pin, purpose unknown) and JP4 (the 4-wire link).</td>
  </tr>
</table>

| Part | Chip | Role |
|---|---|---|
| Microcontroller | Atmel ATmega128A-AU | Runs the keypad firmware |
| RS-232 transceiver | Sipex SP3232EEA | Turns the MCU's logic levels into RS-232 on JP4 |
| EEPROM | Microchip 24LC256 (32 KB) | Probably recipe storage (not verified) |
| D1, D2 | SMAJ30CA | TVS diodes protecting the link |
| U4 | empty 20-pin footprint | Unknown option |

More photos are in [docs/](docs/).

## The JP4 link

### Wires

Measured with a multimeter, machine on, cable connected
([details](docs/jp4_voltage_measurement.md)):

| Wire | Voltage vs. Black | Role |
|---|---|---|
| Red | +5.0 V | Power for the keypad |
| Black | 0 V | Ground |
| Blue | about -4.4 V at rest | Keypad → mainboard data (traced to SP3232 pin 14, T1OUT) |
| White | about -4.3 V at rest | Mainboard → keypad data |

A resting RS-232 line sits at a negative voltage, which is how the link
was recognised as RS-232. Both data lines run at **19200 bps** and each
side sends a frame about **19 times a second**, all the time.

### Frames

Both directions use the same envelope: `STX`, a body of ASCII
characters, a two-character checksum, `ETX`. The checksum is the sum
of the body bytes modulo 256, in hex. Numbers inside the body are hex
written **lowest digit first**, so they read right to left.

![Anatomy of a keypad frame and a mainboard frame](docs/diagrams/frame_anatomy.png)

| Direction | Field | Meaning |
|---|---|---|
| Keypad → mainboard | `C` | Command letter, always `C` |
| | digits 1-3 | Always `210`; meaning unknown |
| | digits 4-7 | Commanded speed in rpm |
| | digit 8 | Flags: `2` = vacuum on, `1` = run; `3` = both |
| | digits 9-11 | Always `000` so far |
| Mainboard → keypad | chars 1-4 | Vacuum reading (the LCD shows it negated) |
| | chars 5-8 | Measured speed in rpm |
| | chars 9-12 | Always `0000` so far |

The full write-up with the evidence for each field is
[docs/jp4_protocol.md](docs/jp4_protocol.md).

### Things that surprised us

- **Editing is invisible on the link.** While EDIT mode is open, the
  keypad stops sending entirely. Edited values never appear in STANDBY
  frames either; the keypad keeps them to itself until a run.
- **The `2100` red herring.** The idle frame `C21000000000` looked like
  it carried the 2100 rpm setpoint. It does not: `210` is a constant,
  and the speed field is zero until START.
- **The LCD's `Act rpm` can be wrong.** During steps with
  `Set 0000rpm` the LCD showed `Act 0246rpm` while the mainboard
  reported about 1232 rpm, and the chuck was visibly still spinning.

## What happens during a run

![Commanded and measured speed during a 1234 rpm step, and the vacuum reading after VACUUM is pressed](docs/diagrams/run_profile.png)

**Top:** speed during a one-step recipe (1234 rpm, ACL 5.0 s, step
5.0 s). The two curves come from two separate runs with the same
recipe step, lined up at START, because the PC could listen to only
one wire at a time.

- The **keypad builds the ramp itself.** It raises the commanded speed
  by 24-25 rpm about every 100 ms and reaches 1234 rpm after 4.9 s.
- The mainboard's measured speed follows the command closely and holds
  1230-1234 rpm.
- **Step time starts after the ramp.** START to stop took 9.9 s:
  5 s of ACL plus 5 s of step time.
- At the end the command drops straight to 0 and the run flag clears.

**Bottom:** the vacuum reading after VACUUM is pressed. With a wafer it
settles at about 643 within 1.5 s; with an empty chuck it only reaches
about 163. Both match what the LCD showed.

<table>
  <tr>
    <td><img src="docs/media/images/run_lcd_sequence_5steps.jpg" alt="LCD during the first run: STANDBY, RUN step 1, RUN steps 2 to 5, END"></td>
  </tr>
  <tr>
    <td>LCD through the first run, which ran all five steps of recipe A.</td>
  </tr>
</table>

## Bench setup

| Item | Used as |
|---|---|
| WIZnet WIZ752SR-125, one per coater | Two RS-232 channels on the network (TCP server, ports 5000 and 5001) |
| LAN switch or router | Joins the boards and the PC on one subnet |
| DB9 screw-terminal adapters, two per coater | Join the WIZ752SR channels to the cut JP4 wires; they plug straight into the board |
| WIZ752SR case and DB9 dual bracket (3D-printed), one set per coater | Hold the board and the two DB9 joints on the right side of the machine |

<p align="center">
  <img src="docs/media/images/wiz752sr_on_coater.jpg" width="640"
       alt="Right side of a coater: the WIZ752SR board in an orange printed case, with the two DB9 adapters labelled mainboard and keypad plugged into it, JP4 wires coming from the side vents, and power and LAN cables at the bottom">
  <br>
  <sub>One coater's link: the JP4 wires leave the side vents into the
  two DB9 adapters (labelled 메인보드, mainboard, and 키패드, keypad), which plug
  into the WIZ752SR below; power and LAN enter at the bottom.</sub>
</p>

### Wiring

The Blue and White data wires of JP4 are cut, and each cut end goes to
one DB9 joint. Red (+5 V) and Black (ground) stay connected straight
through, and ground also goes to pin 5 of both joints. Only pins 2, 3
and 5 are used; the WIZ752SR's channels are wired like a PC serial port
(pin 2 receives, pin 3 sends).

![Wiring: the keypad's Blue wire goes to channel #1 pin 2 and its White wire comes from channel #1 pin 3; the mainboard's Blue wire comes from channel #0 pin 3 and its White wire goes to channel #0 pin 2; Red and Black run straight through, Black also to pin 5 of both channels; the board's LAN port goes to the PC](docs/diagrams/wiring_wiz752sr.png)

| JP4 wire | Keypad side of the cut | Mainboard side of the cut |
|---|---|---|
| Blue (keypad → mainboard) | to channel #1 pin 2 | from channel #0 pin 3 |
| White (mainboard → keypad) | from channel #1 pin 3 | to channel #0 pin 2 |
| Red, Black | straight through; Black also to pin 5 of both channels | |

So channel #1 (port 5001) hears the keypad and talks to it, and channel
#0 (port 5000) talks to the mainboard and hears it. The PC forwards
between the two, so the panel keeps working; to take over, it sends its
own frames to the mainboard instead.

The board's loopback test
([claude_test/wiz752sr/wiz752sr_crosswire_test.py](claude_test/wiz752sr/wiz752sr_crosswire_test.py))
checks both channels before the board goes on a machine: wire channel
#0 to channel #1 (pin 2 to pin 3 both ways, pin 5 to pin 5) and send
data from one TCP port to the other.

### Printed parts

Both parts were designed by the user (Autodesk CAD) and printed in
orange; they mount on the right side of the case, beside the front
panel.

**WIZ752SR case.** A tray for the board: four standoffs for its
mounting holes and two pockets side by side.

![Three views of WIZ752SR_125_case_v1: a shallow tray with four round standoffs in the larger bay and two pockets beside it](docs/media/images/wiz752sr_case_views.png)

| Item | Value |
|---|---|
| CAD file | [hardware/WIZ752SR_125_case_v1.step](hardware/WIZ752SR_125_case_v1.step) (STEP AP214, Autodesk export, mm, 2026-11-30) |
| Overall size | 119.6 x 91.6 x 21.0 mm |
| Standoffs | four, 7.0 mm across with a 2.5 mm hole |
| Volume | 55.3 cm^3 of material |

**DB9 dual bracket.** Keeps both DB9 joints tidy and upright. The JP4
wires come out of the side vents into the top of the holder.

<p align="center">
  <img src="docs/media/images/db9_brackets_on_machine.jpg" width="400"
       alt="Orange printed brackets holding the DB9 joints on the right side of the coater, wires entering from the side vents">
</p>

![Three views of DB9_dual_bracket_v1: an open box with two pockets, each with a U-shaped slot in the floor](docs/media/images/db9_bracket_views.png)

| Item | Value |
|---|---|
| CAD file | [hardware/DB9_dual_bracket_v1.step](hardware/DB9_dual_bracket_v1.step) (STEP AP214, Autodesk export, mm) |
| Overall size | 78.2 x 27.4 x 54.5 mm |
| Pockets | two, side by side, open at the top and back |
| Cable slots | one U-shaped notch per pocket floor, open to the back, 14.6 mm wide |
| Volume | 30.9 cm^3 of material |

Sizes, hole diameters and volumes were read from the STEP files with
OpenCascade
([claude_test/cad/step_info.py](claude_test/cad/step_info.py)); the
views are rendered from the same files
([claude_test/cad/render_stl_views.py](claude_test/cad/render_stl_views.py)).

## Web control

`spincoater_midas.server` runs one bridge per coater, each in its own
background thread, and serves one page for all of them. While nobody
starts a run each bridge only forwards, so every keypad works as usual.
A coater that cannot be reached at start does not stop the others: its
link lights stay red and the server keeps trying.

```sh
python -m spincoater_midas.server --config coaters.toml --log-dir logs
```

Open `http://127.0.0.1:8080/` in a browser on the same PC; the
automatic API page is at `/docs`. The server listens on this PC only;
`--host 0.0.0.0` would open it to the network, which has not been
tested. (Port 8000 was taken by Windows on the bench PC, so the default
is 8080; change it with `--port`.) `--log-dir` writes one CSV per coater
with every frame and event, line by line. For a single coater without a
config file, `--coater-host 192.168.1.111` works too.

![The web page with two coater tabs, Coater 2 selected, both links up](docs/media/images/web_gui_two_coaters.png)

The tabs at the top show each coater's address, state and measured
speed; a red line means a lost link or a run under way. The panel below
is the selected coater, and each coater keeps its own web recipe.
`?coater=coater2` in the URL opens a coater directly.

| Page key | What it does |
|---|---|
| STOP ALL | Cancels every countdown and stops every run |
| START/STOP | Start the web recipe on this coater (3 s countdown); during a countdown or run, stop |
| EDIT, Left/Right, PAUSE (digit sel), Up/Down, ENTER | Edit speed, step time and ACL on the LCD, as on the machine |
| VACUUM | Switches the vacuum on or off, like the machine's VACUUM key (not during a countdown or run) |
| RCP SEL | Only shows a note: the page has one recipe, `W` |

Below the panel, **Set** is the speed being commanded (by the PC
during a web run, by the keypad otherwise), **Act** is the speed the
mainboard measures, and **Vac** is the vacuum reading.

| Endpoint | Body | Result |
|---|---|---|
| `GET /api/coaters` | | Every coater: id, name, address and its status |
| `GET /api/coaters/{id}/status` | | State, Set/Act rpm, vacuum, keypad flags, link health, last result |
| `POST /api/coaters/{id}/run` | `{"rpm": 1234, "accel": 5, "hold": 5}` | 202 and the status; 409 with the reason if busy, not ready or above the limit; 422 if a value is out of range |
| `POST /api/coaters/{id}/vacuum` | `{"on": true}` | Switches the vacuum; 409 during a countdown or run |
| `POST /api/coaters/{id}/stop` | | Cancels the countdown or stops the run |
| `POST /api/stop` | | Stops every coater |

An unknown id gives 404.

The speed limit is 3000 rpm by default, set by the user; change it in
`coaters.toml` (`max_rpm`, for all coaters under `[limits]` or for one
coater in its table) or with `--max-rpm`. ACL may be up to 99.9 s and
the step time up to 999.9 s, the longest the keypad's LCD can show. The
gates of `bridge run` apply (vacuum on, vacuum reading at least
`min_vacuum`, spindle still), and a key on the machine, a lost link or a
vacuum drop stops a run.

**One vacuum state, two VACUUM keys.** The PC holds each coater's
vacuum state and puts it into every frame it forwards to the
mainboard. It starts from the keypad's state; the page's VACUUM key
sets it, and each press of the machine's VACUUM key toggles it. The
vacuum is never switched off while the spindle turns. The keypad's LCD
follows a change from the page too: its `V` mark and `Vac` value are
drawn from the vacuum reading the mainboard reports (`V` shows above
300), not from the keypad's own key.

## Example session

From a configured board to a PC-driven run on two coaters. The outputs
were copied from the bench PC (Windows 11, 2026-12-07), where the
boards answered at .115 and .114; trimmed lines are marked `...`.

### Start order

```mermaid
flowchart TD
    A["Power on the coaters and the WIZ752SR boards<br/>19200 8N1, TCP server, fixed address"] --> B["bridge --host ... identify<br/>keypad on 5001 for every board"]
    B --> C{"How do you want<br/>to run it?"}
    C -->|browser, every coater| E["server --config coaters.toml<br/>keypads work, page at 127.0.0.1:8080"]
    C -->|terminal, one coater| D["bridge --host ... forward<br/>keypad works"]
    E --> F["Substrate on the chuck, lid closed<br/>VACUUM on (keypad or page)"]
    D --> F
    F --> G["START/STOP on the page<br/>or bridge run ... --yes"]
    G --> H["Ctrl+C when done<br/>the keypads are dead until<br/>the server or a bridge runs again"]
```

1. **Boards first.** `identify` can only tell the channels apart while
   the keypad is powered and sending.
2. **One program per board.** A channel takes one client, so a second
   program is refused ("refused the connection"). Run the server for
   everyday use; it covers every coater.
3. **VACUUM on**, with a substrate on the chuck, then start the run.
4. **Ctrl+C to stop the program.** Each mainboard then stops its
   spindle by itself and keeps the vacuum on; start the server again to
   use the keypads.

**1. Check the boards.**

```console
$ python -m spincoater_midas.bridge --host 192.168.1.115 identify
silent      socket://192.168.1.115:5000
keypad      socket://192.168.1.115:5001
$ python -m spincoater_midas.bridge --host 192.168.1.114 identify
silent      socket://192.168.1.114:5000
keypad      socket://192.168.1.114:5001
```

Before the baud rate was changed from the factory 115200, the keypad
channel received only `0x00` and `0xE0` bytes; `identify` now calls
that `garbled`.

**2. Listen, then forward, on one coater.** With nothing forwarding,
the keypad gets no answer and repeats its frame every 2.1 s. Forwarding
brings the mainboard in.

```console
$ python -m spincoater_midas.bridge --host 192.168.1.115 --log listen.csv listen --seconds 10
bad frames: 0; last mainboard status: None
$ python -m spincoater_midas.bridge --host 192.168.1.115 --log forward.csv forward --seconds 30
bad frames: 0; last mainboard status: MainboardStatus(vacuum_reading=0, speed_rpm=0, tail='0000')
```

**3. Start the server for both coaters.**

```console
$ python -m spincoater_midas.server --config coaters.toml --log-dir logs
coater1: Coater 1, keypad socket://192.168.1.115:5001, mainboard socket://192.168.1.115:5000
coater2: Coater 2, keypad socket://192.168.1.114:5001, mainboard socket://192.168.1.114:5000
INFO:     Started server process [50796]
INFO:     Waiting for application startup.
INFO:     Application startup complete.
INFO:     Uvicorn running on http://127.0.0.1:8080 (Press CTRL+C to quit)
```

**4. Run a step on each coater.** The page does this with VACUUM and
START/STOP. The bench used
[claude_test/wiz752sr/run_check.py](claude_test/wiz752sr/run_check.py),
which calls the same API, records the status every 0.2 s and prints a
summary; one copy per coater ran at the same time:

```console
$ python claude_test/wiz752sr/run_check.py --server http://127.0.0.1:8080 \
      --coater coater1 --rpm 1234 --accel 5 --hold 5 --vacuum-off-after --out coater1_polls.csv
before: links {'keypad': True, 'mainboard': True}, vacuum_on False, reading 0, act 0
vacuum on -> HTTP 200
vacuum reading 524; ready_problem ''
run {'rpm': 1234, 'accel': 5.0, 'hold': 5.0} -> HTTP 202
vacuum off -> HTTP 200
result: {'completed': True, 'reason': 'step completed', 'peak_measured_rpm': 1234}
running 49 polls, 10.1 s
act peak 1234 rpm
...
vacuum during run: min 642, max 646
bad frames 0; log coater1_polls.csv
```

What coater 1 reported, about once a second (from `coater1_polls.csv`;
time from the run request):

| t (s) | State | Set (rpm) | Act (rpm) | Vac |
|---|---|---|---|---|
| 0.0 | countdown | 0 | 0 | 524 |
| 1.1 | countdown | 0 | 0 | 642 |
| 4.1 | running | 271 | 193 | 646 |
| 6.0 | running | 740 | 675 | 646 |
| 8.0 | running | 1234 | 1187 | 646 |
| 9.1 | running | 1234 | 1232 | 646 |
| 11.0 | running | 1234 | 1231 | 642 |
| 13.1 | running | 0 | 1232 | 642 |

The vacuum reading rises from 524 to 646 during the countdown as the
substrate seats; the speed follows the 5 s ramp and holds 1231-1233
rpm; at 13.1 s the command drops to 0 and the spindle stops within
about 0.7 s.

**5. One client per board.** While the server runs, a second program is
turned away:

```console
$ python -m spincoater_midas.bridge --host 192.168.1.115 listen --seconds 1
error: socket://192.168.1.115:5001 refused the connection; is the bridge, the server or the WIZnet tool's Terminal already connected?
```

## Safety rules

- **Never connect an RS-232 line to a 3.3 V or 5 V microcontroller
  pin.** The data lines swing to about ±5 V.
- **The operator starts every run, and stays at the machine.** With
  the keypad, that is START. With `bridge run`, it is the operator
  turning VACUUM on: the PC starts 3 s after the vacuum holds a
  substrate. With the server, it is START/STOP on the page.
- **The vacuum is never released while the spindle turns,** whichever
  VACUUM key is pressed.
- **Check the recipe's step count before START.** All steps run.
- **Lid closed, e-stop within reach** for every run.
- **The PC sits between the STOP key and the motor.** If the server
  hangs, the keypad's STOP no longer reaches the mainboard. When frames
  stop, the mainboard stops the spindle by itself and keeps the vacuum
  on (bench, 2026-11-17); the e-stop must still cut the motor without
  help from the link.
- **The panel is dead whenever the server is not running.** Leave the
  server running whenever an operator should use a keypad.
- **A lost network link stops a run** after 0.5 s of silence, the same
  as a pulled cable. Pulling the LAN cable during a run has not yet been
  tried on the machine.
- **START and STOP are one key.** Pressing it during a PC run starts the
  keypad's own recipe. The bridge stops the PC run and then holds the
  spindle at 0 rpm until the keypad's recipe ends; it never hands the
  spindle to a recipe it did not see start.
- **Give each board a fixed address.** `coaters.toml` names coaters by
  address; if DHCP hands a board a new one, the page loses that coater
  (and could reach a different one if addresses swap).

## Open questions

- How long does the mainboard wait before it stops the spindle when
  frames stop? It does stop by itself and keeps the vacuum (bench,
  2026-11-17), but it sends nothing meanwhile, so the delay is not
  measured.
- Can the WIZ752SR's 60-75 ms per leg be shortened, for example by
  setting its packing character to ETX (`03`)?
- Meaning of the keypad's constant `210` and of the always-zero fields.
- Why the LCD showed `Act 0246rpm` while the speed was about 1232 rpm.
- White to SP3232 pin 13 was not traced by continuity (it was inferred
  as the only remaining data wire).
- Line parity: 8N1 is assumed; 7-bit ASCII cannot rule out 8E1/8O1.
- Is there a lid interlock, and does it appear on the link?

## Glossary

| Term | Meaning |
|---|---|
| Spin coater | Spins a substrate fast so a liquid on it spreads into a thin film |
| Chuck | The disc the substrate sits on; holds it by vacuum |
| ACL | Acceleration time: how long the ramp to the set speed takes |
| Step / recipe | A recipe is a list of steps (speed, time, ACL); seller spec sheets list 20 recipes and 50 steps |
| RS-232 | A serial standard that uses about ±5-15 V; "idle" is negative |
| WIZ752SR | WIZnet board with two RS-232 channels, each reachable as a TCP port |
| TCP server mode | The board waits for the PC to connect to its port; one client per channel |
| STX / ETX | Start-of-text (0x02) and end-of-text (0x03) bytes framing each message |
| Checksum | Two hex characters that let the receiver detect a corrupted frame |

## Where to find things

| Document | Contents |
|---|---|
| [coaters.toml](coaters.toml) | The coaters the server drives |
| [docs/jp4_protocol.md](docs/jp4_protocol.md) | Protocol notes and evidence, field by field |
| [docs/jp4_voltage_measurement.md](docs/jp4_voltage_measurement.md) | Multimeter readings on JP4 |
| [docs/front_panel_operation.md](docs/front_panel_operation.md) | Panel keys, editing, deleting steps |
| [docs/media/index.md](docs/media/index.md) | Every recorded video and still, with times |
| [hardware/](hardware/) | CAD for printed parts (DB9 dual bracket) |
| [utils/](utils/) | Vendor Windows programs: WIZnet S2E Configuration Tool (sets up the WIZ752SR boards) |
| [claude_test/wiz752sr/](claude_test/wiz752sr/) | Loopback test, run check, Ethernet bench sessions |
| [claude_test/README.md](claude_test/README.md) | Index of test tools and sessions |
| [ToDo.md](ToDo.md) | Task history |

Related project: the similar approach on a Laurell spin coater,
[SpinCoaterAutomationLaurell](https://github.com/coport-uni/SpinCoaterAutomationLaurell).

## Vendor material

The program in `utils/` belongs to its maker, WIZnet
(<https://www.wiznet.io>). Check their site for newer versions.
