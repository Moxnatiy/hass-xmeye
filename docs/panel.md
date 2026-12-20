# The panel

The panel is a full-page view registered in the sidebar, in the spirit of the
Energy dashboard. It is a plain web component loaded as an ES module: no
external dependencies and no build step. The source lives in
[`custom_components/xmeye/panel/`](../custom_components/xmeye/panel).

It can be turned off in the integration options.

## The bar at the top

The bar every system screen has: Home Assistant's own menu button, then the
recorder's model as the title. The button is Home Assistant's element rather
than a lookalike, so it decides for itself when to appear — on a phone, in a
narrow window, or when the sidebar is set to hide — and opens the sidebar the
way every other panel's does. Before it, a phone had no way back to the sidebar
at all: Home Assistant hides it there and expects the panel to offer the button.

Everything else about the recorder sits behind an "i" beside the title, in one
card: the address and firmware, then its figures as tiles — channels online and
recording, total bitrate, disk use with a meter, the archive's first and last
day, uptime and the recorder's clock. They took a row of their own above the
tabs and pushed the wall down on every visit; the panel is opened to look at the
cameras. The card shows on hover and on focus, since a phone has no hover and a
tap focuses the button, and its figures stay current while it is open. On a
narrow screen it spans the bar, so the firmware string wraps instead of losing
its end, the part that differs between builds.

The sections are icons in the same bar, with the open one spelled out in a pill;
every icon carries its name as a tooltip and for screen readers. On a phone they
get a row of their own under the title. At the right end of the bar is what is
worth seeing at a glance: a blinking REC with the number of channels recording,
and a warning when the recorder reports no disk. A full disk is not flagged — a
recorder that overwrites its oldest footage sits at 100% for good.

## Tabs

**Overview** — the video wall.

**Channels** — every channel in a table: state, resolution, bitrate, whether it
is recording and whether it sees motion. The live pictures are on the wall.

**Archive** — a day timeline with recordings coloured by event, and the archive
player.

**Settings** — the recorder's own settings, laid out the way VMS lays out a
recorder's: sections down the side (System, Detection, Channels, Storage,
Network), each a short list of pages, each page one configuration section of the
recorder with its fields in cards of labelled rows — switches, numbers with
their units, lists in the recorder's own words. On a narrow screen the sections
become a list at the top. The pages are declared as data (`SETTINGS_TREE`), so
adding one is a schema change rather than new markup, and each field states its
type so the value written back keeps the shape the firmware expects. A field can
depend on a switch on the same page and is greyed out while it is off.

An edited row is marked down its edge until it is saved, the bar at the foot of
the page counts the pending changes and stays in view, and leaving a page or a
camera with unsaved edits asks first. After a save every edit is compared with
what the recorder read back; one it did not keep is marked on its row rather
than quietly snapping back. A value the recorder takes for after a restart — it
answers 150, 602 or 603, and a change of menu language always answers 603 — is
reported as saved and pending, since until the restart it reads back the old
value.

**The record schedule** (Recording → Schedule) is the `Record` section: per
camera, the record mode, pre-record (0–30 s), file length (1–120 min), and a
week of seven days, Sunday first, of six periods each, every period a string
such as `1 08:30:00-17:00:00` beside a mask of what to record — 1 continuously,
2 on motion, 4 on an alarm input; the vendor's app writes 7 for "always" and 6
for "on alarm". The panel shows the week as a grid of half-hour slots and paints
it with the kind picked: continuous, motion, alarm input, motion or alarm, or
nothing. A stroke fills every slot between the cells the pointer passed, since
a quick drag delivers only a few. When a stroke ends, the painted days turn back
into periods; a day needing more than six is marked and Save waits. A day not
painted is written back exactly as it was read, so one set to the minute in the
recorder's own menu is not rounded to half hours by being looked at. The grid
arithmetic lives in `schedule.js`, a module of its own, so the tests run it.

The detectors (motion, covered camera, video loss) have a week of their own,
`EventHandler.TimeSection`: the same seven days of six periods, without masks —
a period is on or off — painted with the same grid. Their unused periods are
spelt `0 00:00:00-24:00:00` where the record schedule writes
`0 00:00:00-00:00:00`, and a rebuilt day keeps its section's own spelling.

**IP cameras** (Channels → IP cameras) is `NetWork.RemoteDeviceV3`: one entry
per channel, its camera in `Decoder[0]` — address, port, protocol (`ONVIF`,
`TCP` for Xiongmai's own NETIP, `RTSP`), user and password, the stream to
record (`MAIN` or `2END`), the device type. The list shows every channel with
the state from `NetWork.ChnStatus`; empty channels fold into one line with an
"Add a camera" button. Only the open channel's entry is written, as
`NetWork.RemoteDeviceV3.[N]`, never the other thirty-one. A camera is added
with the shape the recorder writes for one it found itself, and removed by
writing the shape of an empty channel — `Decoder: null`,
`SingleConnId: 0x00000000`. An address that does not look like one is refused
before it is sent. The state is read again a few seconds after a save, when
the recorder has had time to reach the camera.

The network section also edits the mail server (`NetWork.NetEmail`, whose port
the firmware keeps twice — both are written), FTP, UPnP and the RTSP server.
Storage opens on **Disks**, and System on **About the recorder**: read-only
pages built from what the poll already holds, the latter with a restart that
sends the same command as the reboot button entity. A mail test and an FTP
test exist in the SDK (`OPMailTest`, `OPFTPTest`) but are not offered until
their request format is confirmed on a recorder with mail set up; factory reset
and disk formatting are left out on purpose.

Passwords never reach the panel: sections are masked on the way out (`***`),
and a password field shows empty — "unchanged". Since the panel sends a
section back whole, the integration replaces every mask with what the recorder
holds before writing (`masking.py`); a typed password goes through. Before this
existed, saving the time-server page wrote `***` as the NTP server's password.

Every page with a camera selector can copy the open camera's settings to
others: ticked cameras receive every value of the page as the open camera has
it — not only the edits — on Save, and the rest of the array is sent back as it
was.

The NTP time zone is an index into the vendor's own list, which runs GMT+00:00
to GMT+13:00 and then GMT−01:00 to GMT−12:00; that order was read off VMS, which
hands the stored number straight to its list's `setCurrentIndex`. A section is sent whole because the firmware replaces what
it is given and defaults anything left out, and what the recorder stored is read
back afterwards — it clamps values it dislikes without saying so.

Field keys are paths, so a flag one level down — `EventHandler.BeepEnable`,
`Server.Port` — is edited like any other, and the merge copies its way down
rather than mutating what was read.

Sections that hold one entry per channel — motion, blind and video-loss
detection, the channel overlays, PTZ — get a channel selector. The form edits
one element while the save still sends the whole array back, with only the
selected channel changed, because the firmware replaces a section whole.
Switching channel clears pending edits: carrying them over would write one
camera's values onto another. Verified on the device that a per-channel write
leaves the other channels, the detection zone and the schedule untouched.

A path step may be an array index (`RelativePos.0` is an overlay's x), so the
copy-on-write keeps an array an array — spreading one into an object turns
`[570, 7552]` into `{"0": 570, "1": 7552}`, which the firmware drops.

The network group carries a warning: changing a port drops the current
connection, and the integration then needs the new port. `HostIP`, `GateWay`
and `Submask` are deliberately absent — they are little-endian hex, and a wrong
value takes the recorder off the network with no way back through this panel.

**Configuration** — the recorder's whole configuration tree, read section by
section. This stays as the raw browser: it reaches every section the firmware
has, which is right for digging and wrong for changing a setting on purpose.

**Log** — the recorder's own system log.

## The video wall

Layouts follow what a recorder itself offers: 1, 2×2, 6 and 8 with a hero tile,
3×3 and 4×4. When there are more channels than tiles, the wall paginates.

Beside the wall is a channel picker, one compact row per channel. The marker on
the left carries two facts at once: filled means the channel is on the wall,
green means the recorder sees it — a click toggles it. Next to it is a grip for
dragging the row to a new position, and at the end a dropdown for that camera's
stream. The layout, the order, the selection and the per-channel stream are
stored per config entry in `localStorage` and survive a reload. Channels the
recorder gains later join the end of the list.

The **CH** button, first in the wall's toolbar, puts the list away and gives the
wall its width. It is a class on the container rather than a redraw, for the
same reason fullscreen hides the list by CSS: the cameras play straight through
it. The choice is remembered. It sits apart from the layout buttons because it
changes what is beside the wall, not the wall — and it must not wear their class
either, since every `.layout` is bound to a handler that reads `data-layout` and
this button has none.

Only the grip starts a drag, since the row also holds a select and a row that is
draggable everywhere makes that awkward to use. Reordering by drag needs a
mouse: HTML5 drag and drop does not fire on touch.

Each tile is live video through WebCodecs, on the sub stream by default:
several 4K tiles at once overload both the browser and the recorder, which has
about ten connections to give in total. Changing one camera's stream restarts
that tile alone rather than the whole wall.

The whole wall travels on one WebSocket, whatever it holds. A browser allows six
connections per host on HTTP/1.1 — the number is a constant in Chromium's socket
pool — and the rest of Home Assistant needs some of those, so a wall of sixteen
cameras opened separately leaves most of them queued forever, retrying and never
starting. Sockets are counted against a limit of 255 instead, and one carries
every tile: the channel is named in each record, and the players decode exactly
as before.

A socket can be written to from both ends, which is why it is a socket. Changing
which channels the wall carries is a message on the connection it is about,
where a streamed response needed a second request to say the same thing — a
browser cannot write into a request whose response it is still reading. Message
boundaries are preserved too, so each record arrives whole and nothing is
reassembled.

Each channel names its own stream in that message, so a tile switched to the
main stream travels with the rest rather than costing a connection of its own,
and switching it back is the same message again. The server drops that one
channel's task and dials it on the other stream; the other tiles never notice.

A browser cannot put an authorization header on a WebSocket, so the address
carries the permission instead: Home Assistant signs the path against the
caller's own refresh token, and it expires in minutes. The channel list is not
part of the address — signing covers the query too, and the socket can simply be
told what to carry once it is open.

The single-camera view uses the same socket carrying one channel. Nothing about
one stream needs a second kind of transport, and one fewer of them is one fewer
to keep working.

The trade is a shared pipe: if the browser falls behind, every tile slows
together rather than one at a time. For a wall that is the better failure.

Editing the wall does not disturb the cameras on it. Switching a channel off,
dragging a tile, turning the page or changing the layout used to stop every
player and dial the recorder again — as did every routine redraw, so a wall of
sixteen reconnected because a sensor reading changed. Now the cells are rebuilt
as markup and the canvases of the channels that stay are moved into them: a
canvas keeps its contents and its drawing context across a move, so its player
never learns anything happened. Only the difference is started or stopped, and
that difference is a message on the socket rather than a reconnection — the
server adds or drops that one camera and keeps feeding the rest.

A decoder that fails no longer blanks the tile. Writing a canvas dimension
clears it even when the value is unchanged, so every restart used to wipe a
picture that was perfectly good — most visibly in Safari, whose hardware HEVC
decoder accepts a keyframe, draws it, and then dies on the very next delta frame.
The canvas is now only resized when the size actually changes, so the last frame
stays up while the next configuration is found. The configuration that failed
within a second is also remembered, and tried last on the following load rather
than costing the same seconds again; a configuration that later runs for a
quarter of a minute is forgiven.

The ⛶ button gives the wall the whole screen with nothing else on it. What goes
fullscreen is the element already on the page, not a copy drawn somewhere else,
so the canvases never move and every camera plays straight through the switch and
back; the channel picker is hidden by CSS rather than removed, for the same
reason. The grid keeps its aspect ratio and is centred — stretching 4:3 cameras
onto a 16:9 screen is worse than a black margin. Esc returns.

The panel speaks English, Ukrainian, Spanish, French and German, following
whatever language Home Assistant is set to — a change there reaches the panel on
its next redraw. The English text is the key, so the code reads as what it will
show and a missing translation falls back to something correct rather than to an
identifier; tests check both directions, that every dictionary key still exists
in the source and that every string the panel can show has a translation in
every language.

What the machine writes is never translated: the diagnostics log, the developer
report and the shared log file are English wherever they are read, because they
are read by whoever is fixing the thing. The exception proves the rule — the
tile watcher quotes the caption verbatim, since that line records what the
viewer saw.

Corners and gaps are deliberately absent so the wall reads as one canvas.

A wall is meant to be left open, so a tile that stops is brought back rather
than left frozen: five attempts with a growing delay, and the error stays on
screen only once they are spent. Access tokens are refreshed before every
stream request — Home Assistant's expires after about half an hour, and a wall
left open overnight answers 401 the moment it reconnects with the old one.

### Pan, tilt and zoom

Every tile with a live camera offers a PTZ switch in its bottom right corner,
shown while the pointer is on the tile. A tile switched on shows a pad while the
pointer is on it: eight directions, zoom in and out, and a bookmark in the
middle that opens eight presets — a number goes there, and **Save** followed by
a number keeps the current view under it. The recorder cannot tell which of its
cameras turn, so the choice is the viewer's; it is kept per recorder and
survives a reload. On a touch screen the switch stays visible and a tile
switched on keeps its pad.

A movement runs while its key is held, and a click is a short step: the camera
starts about 0.3 s after the command, so a click whose stop followed its start
by a few dozen milliseconds used to move nothing. The stop now waits until the
movement has had 400 ms.

Whoever starts a movement owes the stop, and a browser cannot be trusted with
it alone — a tab closed mid-press would leave the camera turning into its end
stop. So the panel repeats the move every half second while the key is held,
and the integration stops the camera itself when the repeats stop for a second
and a half. The commands use a connection of their own, so a stop never waits
behind the poll.

### Sound

A speaker above the PTZ switch hears that tile; one tile at a time, so two
cameras never talk over each other. The single-camera view has the same button
beside the stream choice.

The tile stays on the stream it is on. An earlier version moved a heard tile to
main, on the belief that recorders send sound with main only; that was the
simulator's main stream failing to start its tone, and recorders send the sound
with every stream — a user's sixteen-channel recorder on every sub stream, the
dev recorder too once the simulator was fixed. Moving only reloaded the tile.
Switching sound on and off, the audio context's state and the blocks played all
go to the client log. A camera that sends nothing turns its button amber and
says so, once enough of the stream has gone by for the absence to mean
something.

A volume control stands upright above the speaker while the tile is heard and
the pointer is on the speaker or the slider; it goes when the pointer does. In
the single-camera view it drops below the sound button, the header having
nothing above it. On a touch screen a tap on the speaker brings it up until a
tap elsewhere. It runs from silent at the bottom through the camera as it is,
in the middle, to 30 dB of boost at the top — a cheap microphone indoors peaks
around -48 dBFS, inaudible as it is. Linear below the middle and even in
decibels above it. The position is kept per channel and shared by the tile and
the single view. After the gain a soft limiter passes every sample under 0.7
unchanged and bends the rest towards full scale, so a boosted shout does not
crack; the browser's own compressor was tried and added make-up gain of its
own, lifting quiet sound and still letting a boosted beep through at 1.4.

The sound is G.711, which browsers do not decode, so the panel does: two
tables from the formulas in ITU-T G.711, then Web Audio, each block scheduled
straight after the one before with 0.3 s held in hand for the network's
unevenness. A queue that runs more than 1.2 s ahead — a tab in the background
gets its blocks in bursts — is dropped and restarted rather than leaving the
sound behind the picture for good. Every channel's sound travels on the socket
whether heard or not: eight kilobytes a second, and a press of the button has
it at once.

## Playback methods

Switchable inside the viewer, with a technical line under the picture.

| Method | Latency | Notes |
|---|---|---|
| Native (WebCodecs) | about a second | Frames leave the recorder and go straight into the browser's hardware decoder — no segmentation, no MP4 repackaging. No seeking and no bitrate adaptation. |
| HLS | about 15 s | The stock `ha-camera-stream`. Home Assistant needs around thirteen seconds to bring a stream up from this recorder, so the panel waits up to thirty-five before calling it a failure. |
| Snapshots | — | The fallback. Never smooth, but always available. |

The stream (main or sub) switches on the fly in every mode. That is why each
channel has **two camera entities**, one per stream; the one matching the
options stays primary and keeps its entity id.

### How the native player survives

The codec string is read from the SPS **inside the stream** rather than guessed
from the resolution. Some browsers accept any plausible string; Safari checks
the claimed profile and level against the real ones and refuses when they
disagree.

If a decoder configuration fails, the player walks a short list of candidates:
the parsed codec string against the guessed one, `hev1` against `hvc1`, and
hardware against software. The search is deliberately short — each failed
attempt costs a second or two of flicker — and a configuration must survive
fifteen seconds to count as usable, because a decoder that dies every second
still emits frames.

Frames are fed a few at a time rather than in the bursts the recorder sends: a
group of pictures handed over whole is tens of megabytes at once. At most one
decoded frame is held at a time and drawing happens once per screen refresh,
because `drawImage` from a `VideoFrame` does not release its buffer
immediately — at 4K that is twelve megabytes per frame.

When the decoder cannot be brought up at all, the player falls back to the
smaller stream and then to snapshots rather than showing a black screen.

## The archive player

Click the timeline to play from that moment. The cursor follows the frame
currently on screen. There is pause, speeds from ×1 to ×8, and a jump to the
event before or after.

The requested moment is reached exactly. A recording is played by name, and the
recorder plays a named file from its own start — so a click at 14:30 inside a
recording that began at 14:22 used to play from 14:22, and recordings here run
to thirty-eight minutes. Skipping to the moment by reading and discarding costs
a minute of 4K video for eight minutes of archive, so it is not done: the claim
carries the moment as its `StartTime`, and the firmware honours it to the
second. The same moment is passed for every recording of the run and ignored
outside each one's own bounds, so only the file holding it acts on it.

### Jumping by event

Stepping ten seconds was arbitrary — ten seconds of an empty yard is the same
empty yard. The buttons land on where something changed instead: motion
starting, and the recorder falling back to its schedule when it stops. Every
recording start is not that; continuous recording splits into its own files, and
hopping between those is stepping by an arbitrary amount again, only less
predictably. On the tested day that is 554 transitions against 664 recordings.

### Seeking does not reload the picture

Seeking inside a player that is already up keeps its canvas, and a canvas keeps
its picture: where you were stays on screen until the first frame of where you
are going arrives. Rendering the tab again would put an empty canvas in its
place, which read as the page reloading — a black gap, and everything below it
jumping as the element was replaced. It matters more than it sounds: finding the
recordings for a busy day takes the recorder several seconds, and that wait is
now spent looking at the last frame rather than at nothing.

The cost is that a failed stream no longer announces itself by going black, so
playback failures are now shown under the picture. They were being stored and
read by nothing at all.

### The bar zooms

A day across a bar is about a minute per pixel, and recordings here are often
twenty seconds long: at that scale the recording you want is thinner than the
pointer, and clicking it is guesswork. So the bar zooms — the wheel about the
pointer, keeping the moment under it in place, down to a minute across the
width. Dragging moves the view, and a press is told from a drag by whether the
pointer travelled: a bar that pans on every press cannot be clicked, and one
that cannot be panned is useless once it is zoomed past a screenful.

On a touch screen a second finger turns the gesture into a pinch, zooming about
the midpoint between the two by however much their spread changes — the same
zoom the wheel drives. When one finger lifts, the other carries on panning from
where it is now rather than from where it first went down, so nothing jumps.
And that leftover finger never counts as a tap: lifting it would otherwise start
playback at the end of every pinch. Contributed by @lucasmesty.

The ruler follows, choosing the largest step that still leaves about a dozen
marks — six hours down to one second — so the labels stay equally dense however
far in the view is. The right-hand edge of a whole-day view is named 24:00
rather than 00:00, which would read as the day starting over.

The bar is redrawn rather than transformed. A CSS scale would stretch the cursor
and the hairline of a short recording along with everything else, would leave
the ruler to be recomputed anyway, and would keep seven hundred elements in the
document when forty are on screen. Only what falls inside the window is built,
so zooming in makes the redraw cheaper rather than dearer — and it is the bar
that is redrawn, not the page, because rebuilding the tab would replace the
canvas the player is drawing into and restart playback on every wheel notch.

While playing, the window follows the cursor: at any zoom past the whole day
playback would otherwise run off the right-hand edge within seconds.

The controls are drawn marks in the same 16 px box as the wall's layout icons.
They were typed characters — ▶ ⏸ ⏪ ⏩ ✕ — and a typed character is sized by
whichever font answers for it, so five buttons in a row came out five heights.
The speeds are one joined control rather than four separate buttons, and the day
picker is one frame holding the date between a previous and a next day.

### Time, which the recorder mostly does not send

The recorder stamps keyframes only, and only to the second. Twenty-four frames
in every twenty-five arrive with no time at all, and giving those the
recording's start time — the obvious fallback — describes a timeline that runs
backwards on every frame. A player pacing itself by that lets a whole group of
pictures fall due at once and then nothing until the next keyframe: data keeps
arriving and the picture moves once a second, which is what it did.

So the timeline is built rather than read. It advances one frame period per
frame, at the frame rate the recorder measures per keyframe, and follows a
keyframe only when its stamp is later than the clock — truncation can only make
a stamp early, so an early one is the rounding and a late one means the clock
has fallen behind. Across three consecutive recordings that gives 171.3 s of
timeline for 171 s of recording with no step backwards anywhere, and crossing
into the next recording is just another keyframe the clock follows.

### Speed

One mechanism at every rate: the whole stream, paced by the player's own clock.
The recorder hands an archive over at about seven times real time — 192 s of
recording in 27.7 s, measured on the device — and that bandwidth, not any device
command, is what the speeds are built on. Nothing is re-requested when the speed
changes, so the picture does not blink.

Which frames survive is decided by measurement rather than by rate. While the
player keeps up it shows every frame; once it falls more than 300 ms behind its
own clock it steps to the next group of pictures, because a delta frame cannot
be dropped on its own without breaking the decoder's chain. That tunes itself to
the stream and the machine, where a fixed threshold cannot: a 4K main stream at
×4 is eighty frames a second to decode, a 720p sub stream at ×8 a quarter of
that. Measured on channel 0's 4K H.265: ×1, ×2 and ×4 reached exactly, every
frame decoded, and ×8 reached by stepping groups.

The speed actually reached is shown next to the one asked for, because the link
decides it in the end.

The recorder's own fast-scan is deliberately not used. `OPPlayBack Value=2` does
thin the stream, but only in `ByTime` mode — and playback has to go by name,
since `ByTime` ignores the channel. Played by name it is indistinguishable from
`Value=0`, so the panel spent every speed above ×4 telling the browser a full
stream was already thinned, which switched off the thinning that would have
worked. See [the protocol notes](protocol.md).

### Downloading a recording

Every row of the list under the bar has a download button. The recording comes
as an MP4 named for the camera and the hours — `Front gate 2026-12-20
10.00-10.15.mp4` — rather than the recorder's `10.00.00-10.15.00[M][@1a3][0].h264`,
which names neither the camera nor anything a player recognises.

The server repackages the recorder's bare H.264 or H.265 into fragmented MP4 as
it arrives, copying frames without decoding them, and sends each one on at once:
nothing is kept on the server, the browser's own download bar shows progress,
and cancelling the download stops the recorder. A fragmented file is what makes
that possible, because an ordinary MP4 writes its index last and goes back to
the start to point at it. H.265 is tagged `hvc1`, which Apple's players need.

Two things the recorder does had to be undone on the way. It leaves NAL units
with nothing in them between real ones; a bare stream shrugs those off, but MP4
stores each unit behind its length, and one of length zero made every decoder
drop the rest of the group of pictures. And its clock ticks only on keyframes,
in whole seconds, so frame times are rebuilt the same way the player does it.

The recorder reads a file out at roughly seven times real time, so an hour of
4K takes about eight minutes. Packaging uses PyAV, which ships with Home
Assistant; without it the download is the bare stream, named `.h264` or `.h265`.

## OSD and diagnostics

The line under the picture shows the codec, resolution, frames per second,
bitrate in Mbit/s at a fixed width, dropped frames and latency. Fixed width
matters: without it the text twitches every second as a number gains a digit.

The diagnostics log lives on the panel rather than on the player, so it
survives a stream or player switch — the switch itself is usually the
interesting part. It records decoder configuration attempts, failures with the
context of the last frame submitted, queue overflows and restarts, and can be
copied as text for a bug report. Two experiment modes narrow a failure down by
halving the search space rather than guessing: `keyOnly` feeds the decoder
keyframes only, and `noPaint` decodes without drawing.

## Endpoints the panel uses

| Endpoint | Purpose |
|---|---|
| `xmeye/devices`, `xmeye/detail`, … (WebSocket) | Recorder state, channels, recordings, configuration, log |
| `xmeye/ptz` (WebSocket) | Move, stop, and go to or save a preset; repeated while a key is held |
| `xmeye/download_url` (WebSocket) | A signed address, good for two minutes, for one recording |
| `/api/xmeye/download/<entry>/<channel>?name=…&start=…&end=…` | That recording as an MP4 download |
| `/api/xmeye/native/<entry>/<channel>?stream=…` | The native frame stream: a JSON header, then `flags, length, timestamp, payload` per frame |
| `/api/camera_proxy/…` | Snapshots and HLS, through Home Assistant's own camera plumbing |

The panel never receives the recorder password: video reaches it through the
camera proxy and the native endpoint, both authenticated by Home Assistant.
