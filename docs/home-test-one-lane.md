# One lane on a table: the home test

This is the checklist for running one lane on a table at home, with real
devices: the computer, one camera, the relay box with a push button and
lights, and the intercom with a desk phone. The push button stands in for
a car arriving on the loop. The lights stand in for the barrier opening.

You do the hands-on part. Any line that starts with `sudo` is yours to type.
Nothing here needs the internet once the software is on the computer.

**Tested is not the same as working on the hardware.** The two drivers this
test uses (the relay box and the camera) pass their tests against stand-ins
that answer the way Axis documents. No real unit has run this code yet.
This test is the first time one does, so write down what you see at each
step.

## What you need

| Item | Its job on the table |
|---|---|
| Lenovo ThinkCentre M90q, Linux (Ubuntu 24.04 LTS) | the garage computer: runs the lane |
| A network switch with PoE | powers the camera and the relay box, and joins everything up |
| Axis M2036-LE camera | takes the pictures when a car arrives |
| Axis A9210-class network I/O relay box | reads the push button, and switches the lights |
| A push button that closes when pressed | the car arriving on the loop |
| A 12 V or 24 V lamp, with its own power adapter | the barrier opening |
| A second push button, and a key switch with two separate contacts (both optional) | the barrier's own loop, and the switch that hands the gate back to the current system |
| Grandstream GDS3710 intercom, Yealink SIP-T31P desk phone | the driver asking for help, and the person who answers |
| Stripe UX700 card reader | **not part of this test** |

## How many wires a real lane needs

The A9210 has **seven inputs and one relay** you can use. A full lane needs
seven inputs: two arming loops, two confirmation loops after the barrier,
the optional loop before the arming loops, the barrier's own loop, and the
key switch. It also needs one relay for "open". So one A9210 is **exactly
enough, with nothing spare**. A lane that needs more adds an Axis expansion
module on the same box (A9910: 8 more I/O and 4 relays). On the table you use
one input, or three with the optional parts.

## 1. Wiring

1. Plug the camera and the relay box into the PoE switch. Plug the computer into the same switch.
2. **Push button** to **input 1** of the relay box. One wire goes to the input, one to the box's 0 V (ground) pin, as the box's installation guide shows for a switch input.
3. **Lights** through the relay's **COM** and **NO** (normally open) contacts, with the lamp's own power adapter in the same loop. The relay only closes the circuit; the adapter powers the lamp. Check the lamp's voltage and current are inside the relay rating printed in the guide.
4. Optional: the **second button** to **input 2** (the barrier's own loop).
5. Optional: the **key switch**. One contact goes to **input 3**, so the lane can read which way it is turned. The other contact goes in series in the lights' wire, so "current system" cuts our lights off.

**What you must see:** nothing yet. The lights are off.

## 2. Set up the relay box (in its own web page)

1. Give it a fixed address on your network and write it down.
2. Make a user just for the lane, with a long password. Write both into the credentials file (section 4) and nowhere else. The Axis document lists the lowest role ("Viewer") for reading and switching. If the box refuses the pulse in step 7, raise that user one role, then restart the lane (step 6): a refused pulse keeps `vend_relay_fault` active, and every open refused, until the lane starts again.
3. Set its sign-in method to **Digest** (Axis calls this the HTTP authentication policy). The lane refuses to send this password any other way, because it opens a barrier. If the box offers anonymous viewing, turn it off, so nobody can read or switch it without signing in.
4. Input 1: set its normal state so that **pressing the button reads "active"**. For a button that closes when pressed, the normal state is "open circuit". Do the same for inputs 2 and 3 if you wired them.
5. The relay: set its normal (idle) state to **open circuit**, so it closes the lights' circuit only while it pulses. Set to closed circuit, a pulse works the other way round: on a real barrier, that holds it open.
6. On the box's I/O page, find **the relay's port number** and write it down. This is `relay_port` below. Nobody knows it yet: it is the first thing this test finds out.

**What you must see:** on the box's own I/O page, port 1 shows active while you hold the button, and inactive when you let go.

## 3. Set up the camera (in its own web page)

1. Give it a fixed address and write it down.
2. Make a user just for the lane. The lowest role is enough to take a picture. Digest sign-in is preferred; Basic also works for a camera.

**What you must see:** the camera's own page shows a live picture.

## 4. The two password files (on the computer)

Each file holds one line, `user:password`, and only you can read it. The lane
refuses to start if anyone else can read one, and it never prints what is
inside.

```bash
mkdir -p ~/bench && chmod 700 ~/bench
nano ~/bench/gate-box.auth
```

Type the box's `user:password` on one line, with no space before or after it (the lane reads the line exactly as typed), save, and close. Then:

```bash
nano ~/bench/camera-1.auth
```

Same, with the camera's `user:password`. Then lock both:

```bash
chmod 600 ~/bench/gate-box.auth ~/bench/camera-1.auth
```

**What you must see:** `ls -l ~/bench` shows `-rw-------` on both files.

## 5. The lane's settings file

Make `~/bench/lane.toml` with exactly this, and change the three lines marked
CHANGE. No password goes in this file: the lane refuses an address with a
password in it.

```toml
[lane]
id        = "bench-1"
site_id   = "home"
direction = "entry"

[camera]
id               = "cam-1"
rtsp_url         = ""
frames_per_read  = 3
snapshot_url     = "http://192.168.1.22/axis-cgi/jpg/image.cgi"  # CHANGE: the camera's address
credentials_file = "/home/YOU/bench/camera-1.auth"              # CHANGE: your home folder

[gate]
# Half a second: long enough to see the lights. A real barrier uses its
# maker's figure for its open input.
vend_pulse_ms = 500

[gate_box]
kind             = "axis_vapix"
url              = "http://192.168.1.21"           # CHANGE: the relay box's address
credentials_file = "/home/YOU/bench/gate-box.auth" # CHANGE: your home folder
relay_port       = 9                               # CHANGE: the relay's number from step 2.6

[gate_box.inputs]
arming_a = 1   # the push button: a car on the arming loop

[loops]
# The table: one "arming loop" (the button), no loops after the barrier, no
# loop before the arming loop.
arming_loops                = 1
arming_spacing_m            = 0.0
closing_loops               = 0
closing_spacing_m           = 0.0
confirmation_window_seconds = 10.0
deactivate_loops            = 0
deactivate_spacing_m        = 0.0
longest_vehicle_tail_m      = 0.0
```

With the **optional parts** wired, add these lines under `[gate_box.inputs]`:
`barrier_closing_loop = 2` and `key_switch = 3`. Then change `closing_loops`
to `1` under `[loops]`. That makes the second button the barrier's own loop:
a press after the lights flash confirms the car went through.

## 6. Start the lane

```bash
lane-controller serve --config ~/bench/lane.toml
```

**What you must see:** the start lines say, among others:

```
  camera     REAL HTTP snapshot, 1 camera(s): cam-1 (password from its file, ...)
  loops      REAL gate box http://192.168.1.21, inputs arming_a 1: answering
  barrier    REAL relay on gate box port 9: one 500 ms pulse per open, never a hold, ...
  platform   NONE (standalone: nothing is reported, nothing is refreshed)
```

If the lane stops with a message instead, or `loops` says NOT ANSWERING, see
"If something is wrong" below.

Keep this window open. In a second window, this line shows what the lane has
recorded so far:

```bash
curl -s 'http://127.0.0.1:8090/v1/lane/events?since=0'
```

And this one shows its health:

```bash
curl -s http://127.0.0.1:8090/v1/lane/health
```

## 7. The steps

| Step | What you do | What you must see |
|---|---|---|
| A car arrives | Press the button once | Events: `armed`, then `frames_captured` with count 3 from `cam-1`, then `decision`. **The lights stay off.** With no platform the lane has no list of allowed plates, so it sends every car to a person. That is right. |
| One car is one arrival | Hold the button down for ten seconds, then let go | One `armed` for the whole hold, not one per second |
| The camera fails | Unplug the camera's cable, then press the button | The lane carries on. `frames_captured` has count 0; the first window says CAMERA FEED LOST; health shows `camera_feed_lost` as `active`. Plug it back in and press again: count 3, the window says "answering again", and health goes back to `unknown`. (Never `ok`: nothing here measures that a camera is fine.) |
| The relay box fails | Unplug the relay box's cable | Within a second or two the window says GATE BOX NOT ANSWERING, and health shows `vend_relay_fault` as `active`. Pressing the button now does **nothing**: an input the lane cannot read counts as clear, so nothing arms and nothing opens. Plug it back in: the window says "answering again". |
| The lights: a person opens | Hold the button down, and have the person who answers the intercom open for the car | The lights flash **once**, for half a second, and go **off**. Events show `vended`. Asking again for the same car does not flash again. |
| The barrier's own loop (optional) | After a flash, press the second button within ten seconds | Events confirm the entry. With no press in ten seconds, the entry is held as not confirmed. |
| The key switch (optional) | Turn the key both ways | The window says "key switch -- the current system runs this gate", then "Open Parking runs this gate". With the key on "current system", a person's open leaves the lights off because the key's wire cuts them. The lane itself still pulses: standing aside on "current system" is not built in this version. |
| Stop and start | Ctrl-C in the first window, then start it again | The same start lines; the box answers again |

**If the lights ever stay on**, stop the lane at once (Ctrl-C), unplug the
lights, and say so. That is a hold, and this lane must never hold the relay.


## If something is wrong

| The lane says | What it means | What to do |
|---|---|---|
| "challenged 'Basic' and this driver answers Digest only" | The relay box is set to Basic sign-in | Set it to Digest (step 2.3) |
| "asks for a Digest type this driver cannot answer (SHA-256)" | The box asks for a newer Digest type, and the Python running the lane speaks only the standard MD5 one | If the box's page lets you choose, pick MD5 (step 2.3). If not, note it and say so |
| "answered HTTP 401 to the credential: it does not accept it" | The user or password in `gate-box.auth` is not the box's | Fix the file; check the user exists on the box |
| "VEND RELAY FAULT -- the gate box refused the pulse: ... HTTP 403" (or 401) | The box lets that user read but not switch the relay | Raise that user one role (step 2.2), then restart the lane (step 6) |
| "the gate box refused the pulse (it said: \"Error: ...\")" | The box refused the action, most often because `relay_port` is not the relay's number; the lights did not flash | Check `relay_port` against the box's I/O page (step 2.6), then restart the lane (step 6) |
| "answered a body where Axis documents an empty one for a pulse" | The box answered the pulse with words where it should answer nothing; the lights may or may not have flashed | Write down what it said (the line shows it), then restart the lane (step 6) |
| "did not confirm the pulse ... The barrier MAY HAVE OPENED" | The box answered the pulse too late, cut off, or with a server error (HTTP 500 or another 5xx) | Look at the lights, write down what you saw, then restart the lane (step 6) |
| "is readable by more than its owner" | A password file is open to others | `chmod 600` that file |
| "has a user or password in the address" | An address in `lane.toml` has a password in it | Take it out; it belongs in the password file |
| "does not declare relay_port", "declares ... and [loops] ...", "is on port N, which is already ..." | The `[gate_box]` lines do not match the wiring or the `[loops]` lines | Fix those lines; every port is the number on the box's own I/O page |
| `loops ... NOT ANSWERING (network)` | The box cannot be reached | Check the address and the cable; open the box's page from this computer |
| `loops ... NOT ANSWERING (timeout)` | The box answers too slowly | Note it and say so: the wait is a setting |
| "does not answer several ports in one read; reading port by port" | Fine, only slower | Note it and say so |
| `camera ... http_401` in CAMERA FEED LOST | The camera refused its user or password | Fix `camera-1.auth` |
| `camera ... not_a_picture` | The camera answered something that is not a JPEG | Check the camera's address ends in `/axis-cgi/jpg/image.cgi` |

## What to write down

* The relay's port number on the A9210.
* Whether the window ever said "reading port by port".
* Whether any read or pulse timed out.
* Any message not in the table above, word for word.

## What this test does not show

* **A plate opening the gate by itself.** That needs the plate reader (Vehicle
  ID) running on this computer, and the lane connected to a platform that has
  a rule for your test plate. Which platform the table lane talks to is not
  decided here.
* **A real barrier, real loops and detectors.** The lights and the buttons
  stand in. A real barrier's pulse length comes from its maker.
* **The card reader**, which is its own job.
