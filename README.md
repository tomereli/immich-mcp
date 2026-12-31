# immich-mcp

An MCP server over a self-hosted [Immich](https://immich.app) library that hands a model **actual pixels** — a real MCP image content block, resized and JPEG-encoded — instead of a URL it cannot fetch.

Read-only by default. Nothing in it can erase an asset in Immich, in any mode.

```
you: "has the hoya put out new growth since June?"
     -> immich_list_albums    -> immich_list_assets(order=oldest)
     -> immich_get_image      -> the model is looking at the photograph
```

---

## Tools

| Tool | Purpose | Mode |
|---|---|---|
| `immich_list_albums` | album id, name, asset count, most recent asset + `days_ago` | read |
| `immich_list_assets` | assets in an album, `newest`/`oldest`, paginated, each with `days_ago` | read |
| `immich_get_image` | one photo as an MCP **image content block**, resized, JPEG | read |
| `immich_get_asset_metadata` | date, dimensions, size, camera, favourite, people, album membership — plus duration/fps/rotation for video | read |
| `immich_search` | the whole library by what is in the picture (CLIP), country, state, city, person or several people together, favourite, date range, album and type, combined, leaving out the albums it is told to exclude; each entry with its place | read |
| `immich_list_people` | the people named in Immich, for `immich_search`, and how many face groups have no name yet | read |
| `immich_catalog_find` | the photos and video moments to use, best first, by place, activity, kind, person, day, words or what their owner loved; with no arguments, the overview of what there is | read |
| `immich_catalog_todo` | what nobody has looked at yet in a date range or album, with one picture of up to 24 of them | read |
| `immich_contact_sheet` | up to 24 photos as one numbered image | read |
| `immich_health` | what the server runs, and who has been calling it: calls beside the usual, refused calls, addresses not seen before - see [Who has been calling](#who-has-been-calling) | read |
| `immich_whats_new` | what was uploaded to Immich since a moment (default 7 days): a summary per album (count, capture-date range, 3 sample ids), or one album's new assets paged with `album_id` (`none` for those in no album) | read |
| `immich_list_unfiled_assets` | photos in no album yet — the inbox a phone's auto-backup fills | read |
| `immich_get_video_frames` | still frames from a video at chosen timestamps, as images | read |
| `immich_get_original` | the original file of a photo or video, byte for byte, by asset id or by file name; refused with its size over `MCP_VIDEO_CLIP_MAX_MB` | read |
| `immich_get_video_transcript` | what is said in a video, one timestamped line per stretch of speech, transcribed on this machine | read |
| `immich_list_recent_videos` | the newest videos in the library, filed or not - "the one I just uploaded" | read |
| `music_search` | tracks in the Music folder by title, artist, album or path; with no query, the albums | read |
| `music_get_track` | a track as an audio file - the original byte for byte, or a window with fades, gain or loudness, tempo, or fitted to a length, as mp3 or wav | read |
| `music_analyze` | a track's shape for a model that cannot listen: loudness per second, silences, quiet points, peaks | read |
| `music_compose` | one audio file from up to 12 cuts of any tracks, joined with crossfades | read |
| `immich_upload_image` | add an image and file it under an album **by name**, created if absent | full |
| `immich_sync_google_album` | pull a **shared** Google Photos album into Immich and mirror it into an album, additively; with no url, re-sync every album synced before. Fetches only Google Photos hosts, every redirect checked | full |
| `immich_sync_status` | a long sync's job: progress, result or failure; and the remembered albums | full |
| `photos_find` | look in Google Photos, by its own search, or in the PC's iCloud Photos folder, by date: up to 40 hits with their time, whether Immich has them, and one numbered image - see [Photos that are not in Immich yet](#photos-that-are-not-in-immich-yet) | full |
| `photos_bring` | download only the chosen ones, at original quality, and upload them to Immich with their time | full |
| `immich_create_album` | create an empty album | full |
| `immich_add_to_album` | add existing assets to an album | full |
| `immich_tag_assets` | tag existing assets by tag **name**, created if absent | full |
| `immich_picker_page` | a finished HTML page of up to 60 photos where a person marks the ones they love, in Hebrew or English | full |
| `immich_catalog_pick` | mark the photos their owner chose, in the catalog: by id, or by a picker page's code and numbers | full |
| `immich_catalog_write` | record what was seen in photos and videos, in the catalog | full |
| `immich_update_album` | rename an album or change its description | full |
| `immich_remove_from_album` | take assets out of an album; they stay in the library | full |
| `immich_delete_album` | delete an album; its photographs stay in the library | full |
| `immich_upload_file` | upload photos and videos that are on this machine's disk into an Immich album **by name**, into iCloud Photos, or both: one path, several, or a folder and a glob; returns a link to each | full |
| `immich_upload_ticket` | an address, good once and for 15 minutes, to send a file to from **another** machine; then the same as `immich_upload_file` | full |
| `immich_download_ticket` | an address, good once and for 15 minutes, to download the original of a photo or video from to **another** machine, by asset id or by file name; 2 GB at most | full |
| `immich_move_file` | move or rename a media file on this machine's disk, never onto an existing one | full |
| `immich_delete_file` | delete a media file from this machine's disk, for good | full |
| `cleanup_media` | list a project's old drafts, and remove them once a person said yes to that list | full |
| `immich_trash_assets` | move photos to Immich's trash — recoverable | full |
| `immich_restore_assets` | bring them back out of the trash | full |

`MCP_MODE=read` is the default and the write tools are **not registered** — they are absent from `tools/list`, so there is nothing for a client to talk itself into.

### Nothing in `full` mode can destroy a photograph

That is a property of the code, not a promise about prompting. Immich's asset-delete API takes a `force` flag that bypasses the trash and erases immediately; **this server never sends it**, and no tool exposes an argument that could reach it. The strongest available action is a move to the trash, which Immich retains for the period configured on the server — 30 days out of the box — and `immich_restore_assets` reverses.

Deleting an album deletes the label, not the contents; Immich albums are tags rather than folders, so the assets outlive them. Emptying the trash for real is left to Immich's own interface, where a human does it deliberately.

The reasoning: an agent can be talked into things, and "clean that up" is genuinely ambiguous. Making the worst case cost a click to undo is cheaper than making the tool descriptions eloquent.

The exception is outside Immich: `immich_delete_file` deletes a media file from the disk for good, only in the folders `FILE_ROOTS` names, or in `ICLOUD_DIR` a file an upload put there. With both empty there are none.

Every entry carries `days_ago` alongside the timestamp, so a model comparing dates never has to do arithmetic it might get wrong.

---

## The one thing worth stealing from this repo

**You do not need a HEIC decoder.** Immich already built one.

Immich generates renditions of every asset at import, and the `preview` rendition is **already JPEG**, at roughly 1440 px on the long edge. Reading from that endpoint means no `libheif`, no `pillow-heif`, no native build step, and nothing to break when Immich changes how it stores originals:

```
GET /api/assets/{id}/thumbnail?size=thumbnail   -> image/webp, ~12 KB
GET /api/assets/{id}/thumbnail?size=preview     -> image/jpeg, ~1440 px long edge
GET /api/assets/{id}/original                   -> whatever the camera wrote, HEIC on iPhone
```

Measured by the self-test in this repo, one iPhone photo, default settings:

| | bytes | mimeType | header sniff | decodable by an ordinary client |
|---|---|---|---|---|
| Immich original | 2.6 MB | `image/heic` | heic | no |
| **what this server returns** | **210 KB** | `image/jpeg` | jpeg | yes |

Roughly 13× smaller and universally decodable, with no image format work done anywhere in this codebase beyond a resize.

The visible consequence is that `max_dimension` is **capped at 1440**. That is not a limitation worth removing — going above it would mean decoding HEIC to gain detail nobody needs.

One subtlety that is easy to get wrong: return the mimeType that matches the **bytes you actually send**, not the asset's original mimeType. A JPEG labelled `image/heic` fails to render and looks like a server bug.

---

## Files already on this machine

A finished video is often on the disk of the machine that runs Immich. `immich_upload_file` has the server read it from there, so a large file never passes through a model:

```
immich_upload_file(album_name="Trip", path="C:\\Users\\me\\Videos\\Trip\\Trailer.mp4")
immich_upload_file(album_name="Trip", folder="C:\\Users\\me\\Videos\\Trip", glob="*Story*.mp4")
  -> {"album_id", "album_name", "files": [{"path", "asset_id", "status": "created"|"duplicate", "link"}]}
immich_upload_file(destination="both", album_name="Trip", path="...", project="trip", kind="draft")
```

- **Where.** `FILE_ROOTS` is `HOST=/container`, with `;` between two: the folder as the host spells it, and where it is mounted in the container, read and write. A caller cannot change it. Every path is resolved first, `..` and links included, and refused outside those folders. Empty: these tools refuse everything. `ops/autodeploy.py` mounts the Videos and iCloud Photos folders of the machine it deploys on (`IMMICH_MCP_VIDEOS`, `IMMICH_MCP_ICLOUD`) and sets `FILE_ROOTS` and `ICLOUD_DIR` to match.
- **Only to read.** `READ_ROOTS`, written the same way, names a folder that files are uploaded from and nothing else: mounted read-only, refused by move and delete, and not open to outside agents' keys. `ops/read_folder.py` on the PC mounts one and takes it away; the folder is written only in the compose project there, so its name is in no repository. It may not overlap the other two.
- **What.** mp4, mov, m4v, jpg, jpeg, png and heic; nothing else is uploaded, moved or deleted, and a file cannot be moved to another ending.
- **Twice.** A file whose checksum Immich holds is not sent again: it comes back as `duplicate` with the existing id, and is put in the album. `in_trash` says that Immich has it in its trash.
- **iCloud.** `destination="icloud"` copies the file into `ICLOUD_DIR`, the folder iCloud for Windows sends to iCloud Photos (`Pictures\iCloud Photos\Photos`), written the same way as `FILE_ROOTS`. Never over another file. There is no album there, and the answer confirms the copy, not that the phone has it. `ICLOUD_DIR` may not overlap `FILE_ROOTS`.
- **The ledger.** Every upload is a row in `UPLOAD_LEDGER` (default `/models/uploads.sqlite`): destination, asset id or path, file name, project, draft or final, whose key, and when. It is also what may be taken back. In the iCloud folder, only a file an upload created, with the bytes it had, can be moved or deleted. An outside agent can trash only assets an upload created. An upload that found the file already there gives no such right.
- **From another machine.** MCP has no way for a client to send a file, so `immich_upload_ticket(filename, size, ...)` returns an address and a `curl` command, and the file goes there over HTTP. The ticket in the address is random, kept only as its hash, and works once, for that name, up to that size (2 GB at most), for 15 minutes, on the listener that gave it. The file is written to `Uploads` in the first of `FILE_ROOTS`, under a temporary name until it is whole, and then handled as `immich_upload_file` does. The addresses are `UPLOAD_URL` and `UPLOAD_PRIVATE_URL`; `ops/autodeploy.py` reads them off `tailscale serve` and `tailscale funnel`, and a listener without one gives no tickets. The caller needs network access to that address.
- **Old drafts.** `cleanup_media("trip")` lists a project's drafts that a newer upload of the same name replaced in the same place (`Trailer v46.mp4` and `Trailer v47.mp4` are one name) and those older than 14 days, and changes nothing. With `dry_run=false` and the list's `confirm` it removes exactly that list: to Immich's trash, and out of the iCloud folder. A list that has changed since is refused. A final, a favourite in Immich, and anything not in the ledger are never on it.
- **The link** starts with `IMMICH_WEB_URL`, else the external domain set in Immich, else `https://my.immich.app`, Immich's own redirect to a person's server.

---

## Photos that are not in Immich yet

A photo that is in Google Photos or iCloud is found where it is, and only the chosen ones are brought. Nothing is synced, and nothing is changed or deleted there.

```
photos_find(source="google", query="Masha", date_from="2026-12-18", date_to="2026-12-18")
  -> {"hits": [{"n", "id", "taken_at", "type", "in_immich"}], "more"} and one numbered image
photos_bring(source="google", ids=["..."], album="Film")
  -> {"items": [{"id", "status": "uploaded"|"already there"|"failed", "asset_id"}], ...}
```

- **Google Photos.** Its API cannot search a library, so the search runs in its web page: people, places, things and dates, over what is in the library. The download is the page's own.
- **iCloud.** The folder iCloud for Windows keeps, `Pictures\iCloud Photos\Photos`, by date only. Listing downloads nothing; reading a chosen file is what makes Windows fetch it. The time is the file's, and a file that is not on the PC has a picture only if Windows holds a thumbnail of it.
- **Twice.** An item is not uploaded again when Immich has an asset of its type within a second of it, or its bytes. A live photo that Google sends as a zip becomes a live photo in Immich.
- **Who.** The main port, and every caller key, `duet` included. A caller gets the two tools and nothing else of the Google session: no address, page or cookie passes through them.

### The photos door

`door/photos_door.py` does the searching and downloading. It runs on the PC, outside the container, listens on `127.0.0.1:3105`, and answers only whoever has its key. It opens Chrome only while it answers, in a window on the PC, with a profile of its own:

- Only `photos.google.com` and Google's sign-in and download hosts can be opened. Every navigation is checked, a refused one is logged, and Chrome runs with a resolver that finds no other host.
<<<<<<< HEAD
- The profile with the Google session, the key and the log are in `~/.immich-photos-door`, outside the repository. No answer has a page, an address or a cookie in it, and the log has only host names and, when a session is gone, the names of its cookies.
- Google ties a sign-in to the browser it was made in. So searches run in the same ordinary Chrome as the sign-in window, with the same switches (`same_chrome`), and not in the headless one with Playwright's own.
=======
- The profile with the Google session, the key and the log are in `~/.immich-photos-door`, outside the repository. No answer has a page, an address or a cookie in it, and the log has only host names and, before and after each search, the names of the session's cookies.
- Google ties a sign-in to the browser it was made in. So searches run in the same ordinary Chrome as the sign-in window, with the same switches (`same_chrome`), and not in the headless one with Playwright's own. What differs is `--enable-automation`: a search is driven by a program, and its Chrome says so to every site (`navigator.webdriver`). If Google turns such a browser away, that is its answer.
- Chrome's own setting "Allow Chrome sign-in" is off in both (`--allow-browser-signin=false`). With it on, Chrome asks for a token of its own for the account that signs in on a page. The token's host is not found here, and a Chrome without one signs the page's account out.
>>>>>>> claude/photos-chrome-keeps-the-sign-in

Set it up once, on the PC, in PowerShell. It needs Chrome and Python 3.12 or later:

```powershell
python door\photos_door.py install
python door\photos_door.py sign-in
python ops\autodeploy.py
```

`install` makes a Python environment and a key, and a scheduled task that starts the door at logon. `sign-in` opens an ordinary Chrome window with that profile: sign in to Google, wait for the photos to show, and close it. In that window other hosts are not found, but nothing is logged. The deploy gives the container the address and the key, also when its build is live already. Every deploy of a new build restarts the door.

**Signing in from a phone.** `python door\photos_door.py sign-in-page` has the running door show that window on a page, at the phone's size and with the phone's keyboard:

- It is at `https://<this PC on the tailnet>:8455`, by `tailscale serve` and never Funnel, and it opens only on a phone or tablet of the PC's owner. Tailscale says whose the caller is; another person, a tag or another computer gets a 403.
- It is up for 12 hours at most, and goes down when he has signed in. Chrome opens when the phone looks, and closes five minutes after nobody does, or twenty once he has begun, for the approval that Google may ask for in another app. He is signed in when the library itself stays open. Searches wait or answer "not signed in" meanwhile. A deploy restarts the door, which takes the page down.
- What is typed goes from the phone to that Chrome. It is not logged, kept or returned, and neither is a picture of the window. While the window is open, Chrome takes DevTools connections on a random port of `127.0.0.1`, so a program that already runs on the PC could look in.
- Nothing disguises the window. Google may refuse a sign-in in it, and then `status` still says "open" and the log says that Google refused.
- `python door\photos_door.py status` says how it stands, in fixed words. A window that fails says why there.

The sign-in window, here or on the PC, finds four more Google hosts than the searches do (`SIGN_IN_PARTS`): the check that the sign-in page loads, its waiting for a yes on a phone, and the pages it may end on.

When Google asks to sign in again, both tools answer "Google Photos is not signed in on the PC", `photos_find` as `{"signed_in": false, "error": ...}`. Run `sign-in` or `sign-in-page` again. Until a search has seen a sign-in, a Chrome that does not start within 20 seconds is answered the same way, because its sign-in window may be open.

The browser runs in a process of its own. One that is late is ended with its Chrome, and the answer names the step it was on: start Chrome, open the page, search, read the results or download.

`ops/verify.py` runs one known search (`IMMICH_MCP_PHOTOS_QUERY`, "December 2025") and is red when no hit with a time comes back, so a change of Google's page shows. A deploy leaves that check out. `install` also registers a task that asks it every night (`ops/nightly_photos.py`, 03:30, or when the PC next wakes). When it is red, one issue is opened in this repository, or the open one gets a comment. The text is the check's sentence, with no hit, id or result. A door that is not signed in is not red: it has one issue of its own, commented on every night it lasts, closed by the first green search and opened again if it comes back.

---

## The catalog: look once, find for free

`immich_search` ranks the whole library against a phrase and rejects nothing: ask it for tasty food in an album of 18 and all 18 come back, at a couple of hundred tokens each, with no word on which shot is the good one or where in a clip the moment is. So a model ends up looking at everything again for every question.

The catalog keeps what a model saw the first time: place, spot, activity, kinds, people, one sentence, a quality from 1 to 5, the best of each run of near-identical shots, and in a video the seconds worth cutting.

```
fill:  immich_catalog_todo(taken_after=...)   -> 24 new items and one contact sheet
       immich_get_video_frames                -> for the videos among them
       immich_catalog_write(entries=[...])    -> again, until left is 0
use:   immich_catalog_find()                  -> the places, activities and kinds there are
       immich_catalog_find(place="...", kinds=["glacier"], min_quality=4, type="video")
```

**Choosing is his.** `immich_picker_page` returns one HTML file with the pictures inside it: tap a photo to see it large, tap the heart on the ones you love, and send or copy back one line such as `I love, on page kxmw: 3, 7`. `immich_catalog_pick(page="kxmw", numbers=[3, 7])` keeps it, and those come first in every later find. The page loads nothing from this server, so it can be shown anywhere an agent can show a file.

It is one SQLite file, `CATALOG_DB` (default `/models/catalog.sqlite`, on the same volume as the transcription model). **Nothing in it is written to Immich**: tags and descriptions there go into a sidecar beside the original, which a read-only external library cannot take.

An item is known by its asset id and by its file name with its capture second or its size. That second key is what survives moving an upload to an external library, where the same file gets a new asset id and a checksum of its *path*: a row whose asset is gone finds the mounted copy by itself, and a file listed twice is asked about once.

---

## Seeing into a video

`immich_get_video_frames` decodes stills out of a clip at moments you choose. Not playback — the events worth seeing in a short video are usually seconds apart, so a handful of frames carries nearly all of it at a fraction of the cost.

```
immich_get_asset_metadata(asset_id)          -> duration 21.6s, 24 fps, rotation -90
immich_get_video_frames(asset_id, count=8)   -> an overview
immich_get_video_frames(asset_id, timestamps=[9.5, 10, 10.5, 11])   -> narrow in
immich_get_video_frames(asset_id, count=20, start_seconds=120, end_seconds=150)
                                             -> sample one window of a long clip densely
```

That second step is the point, and it only works if the timestamps are honest.

**Seek accuracy is the whole feature.** A fast seek snaps to the nearest keyframe, which on phone video can be seconds away — so a frame labelled `t=8.0` that actually shows `t=5.2` is worse than no frame, because you will reason about timing from the label. This uses `-accurate_seek` with `-copyts` and reports the **decoded** PTS rather than the requested value; where they differ by more than 0.2 s the text block says so explicitly. Measured against a 4K iPhone clip: requested 9.5/10.0/10.5/11.0, delivered 9.50/10.00/10.50/11.00.

**Frames come from the original, not a transcode**, because a re-encode smears exactly the fine texture that tends to be the reason for looking. ffmpeg range-seeks over HTTP rather than downloading — four frames out of a 99 MB 4K clip takes under three seconds.

**Rotation is applied.** Phone video stores a rotation flag rather than rotated pixels; the returned dimensions are the proof (a 3840×2160 clip flagged −90 comes back portrait). Note `-autorotate` is a *boolean* flag — passing `-autorotate 1` makes ffmpeg read the `1` as an output filename and fail.

**The budget is pixels, not frames.** How many frames is right depends on the clip and the question, so the caller chooses. What is actually scarce is total area — 32 frames at 256 px cost a third of 4 frames at 1440 px — so the limit is a pixel budget (24 MP by default, `MCP_VIDEO_FRAME_BUDGET_MP`), and the 64-frame ceiling exists only to stop a runaway request.

Exceeding the budget returns arithmetic rather than a refusal:

> *64 frames at 1920px is about 132.7 megapixels (~177k vision tokens), over the 24 MP budget for one call. Either 11 frames at 1920px, or all 64 at max_dimension=816. Cost scales with area, so halving the dimension buys four times the frames.*

That lets a caller trade resolution against frame count deliberately instead of guessing at an arbitrary cap. Scanning a long clip for when something appears wants many small frames; reading fine texture wants few large ones. `start_seconds`/`end_seconds` bound `count` to a window, so a 3-minute video can be sampled densely across the ten seconds that matter.

Passing an image asset returns a message pointing at `immich_get_image` rather than a decode error.

**A clip as a file: `immich_get_video_clip`.** Frames are for looking; this is for editing. It cuts `start_seconds`-`end_seconds` (the whole video when both are omitted) to an H.264 + AAC mp4 with `+faststart`, the phone's rotation applied to the pixels, and returns it as an MCP embedded resource (`video/mp4`) - a client saves it to disk and hands it to ffmpeg; nothing is a link, because a cloud session cannot reach this machine. `max_height` is the short edge (1080 = 1080p, whichever way the video stands). The file is capped at `MCP_VIDEO_CLIP_MAX_MB` (20; the base64 answer is about a third larger); over it, the refusal says the size and a height to try, worked out from the clip's real short edge (#3).

Requires `ffmpeg` in the image — the Dockerfile installs it. Immich reports only a duration for videos and leaves `exifInfo` empty, so fps, rotation and audio come from `ffprobe`.

---

## Hearing a video

`immich_get_video_transcript` turns a clip's speech into timestamped lines, so a conversation reads what was said and then asks `immich_get_video_frames` for the moments the words point to:

```
immich_list_recent_videos()                         -> the video just uploaded
immich_get_video_transcript(asset_id)               -> "[1:42–1:47] here you can see the leak"
immich_get_video_frames(asset_id, timestamps=[102, 103, 104])
```

It runs on this machine with faster-whisper and ivrit.ai's Hebrew Whisper (large-v3 turbo, CTranslate2), which handles English too: nothing leaves the house and nothing is billed. The model, about 1.6 GB, is downloaded once into `TRANSCRIBE_CACHE_DIR` (a volume, so a rebuild keeps it), and loaded in a child process for each transcript (`server/whisper_worker.py`) that exits when the job ends, so all of its memory goes back to the operating system and the server holds no model between calls; loading it costs a few seconds per call. `TRANSCRIBE_DEVICE=cuda` uses a graphics card given to the container and falls back to the processor if it cannot be had. One call covers at most 20 minutes of audio (`MAX_TRANSCRIBE_SECONDS`); a longer video is read in windows. The model uses `TRANSCRIBE_THREADS` cores (4), never all of them. One transcript runs at a time: a call that arrives while another runs is told to try again, not queued. A call answers within `TRANSCRIBE_BUDGET_SECONDS` (200, under the client's 230 s timeout): when the window takes longer it returns the lines done so far and the `start_seconds` to go on from. A cancelled call, or one that reaches its budget, kills the child process where it stands. A whole result is kept in memory, so a second question about the same clip is free.

## The soundtrack

The music for a trailer comes through the same server, from a folder of audio files mounted read-only at `MUSIC_DIR` (`/music` by default) - not from Immich.

```
music_search("")                                    -> the albums
music_search("hedwig")                              -> tracks, each with a track_id
music_get_track(track_id)                           -> the original file, byte for byte
music_get_track(track_id, start_seconds=30, end_seconds=60, fade_in_seconds=1, fade_out_seconds=2)
music_analyze(track_id)                             -> loudness per second, silences, quiet points, peaks
music_get_track(track_id, start_seconds=12, fit_seconds=30, normalize_lufs=-14)
music_get_track(track_id, start_seconds=0, end_seconds=20, tempo=1.25, gain_db=-3)
music_compose([{track_id, start_seconds, end_seconds, gain_db?}, ...], crossfade_seconds=2)
```

A model cannot listen, so `music_analyze` describes the track instead: its integrated loudness and true peak, the short-term loudness of every second, the silences (below -40 dB for half a second or more), up to 12 quiet points - dips of the loudness curve at least 5 s apart, where a cut can start or end - and up to 8 peaks, the loudest moments. `fit_seconds` returns exactly that many seconds; the music fades out from the quiet point nearest the end, if one lies in the second half of the cut, or else over the last three seconds, and silence fills whatever the track does not. `tempo` (0.5 to 2.0) keeps the pitch. `gain_db` (-20 to +10) and `normalize_lufs` (-40 to -5, two-pass `loudnorm`) are one or the other. `music_compose` joins 1 to 12 cuts, from any tracks, with crossfades, a fade in and out over the whole, and an optional loudness target; its text says where each cut begins in the result. A value out of range is refused, naming the parameter.

Tags (title, artist, album, track, year) are read by `ffprobe`; a file without them is named from `artist/album/NN - title.mp3`. A `track_id` is a hash of the file's path under the root, stable across calls; a path is never accepted in its place, and a file whose real path - every link followed - leaves the root is neither listed nor served. A cut is mp3 at the source's bitrate (at most 320k) or `format="wav"`, made in a temporary directory: nothing writes under the root. The answer is capped at `MCP_VIDEO_CLIP_MAX_MB`, like a video clip; a whole track over it is refused with its size and a window that should fit.

## Install

Clone next to the `docker-compose.yml` that already runs Immich:

```bash
git clone https://github.com/tomereli/immich-mcp.git
```

Add the two secrets to Immich's existing `.env` (see [.env.example](.env.example)):

```
IMMICH_API_KEY=<Immich: avatar -> Account Settings -> API Keys>
MCP_BEARER_TOKEN=<anything long and random>
```

Append the services in [docker-compose.example.yml](docker-compose.example.yml) to that compose file's `services:` block, then:

```bash
docker compose up -d --build
```

```bash
curl http://localhost:3000/healthz
```

`{"ok":true,...}` means it is up. `/healthz` is deliberately the **only** open route, and only on the main port. `/upload/<ticket>` takes a `PUT` or `POST` with a valid ticket and nothing else, and `/download/<ticket>` a `GET`.

To run it somewhere other than Immich's own compose project, drop `depends_on` and point `IMMICH_URL` at a reachable address.

---

## Exposing it

The intended client is a hosted assistant, which only connects to remote URL-based MCP servers — so the endpoint has to be reachable from the internet. A [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) does that without opening a port:

```bash
tailscale funnel --bg --set-path=/immichmcp 3000
```

The server mounts its endpoint at `/mcp`, so with the path above the public URL is `https://<your-machine>.<tailnet>.ts.net/immichmcp/mcp`.

Register that as a custom connector with the header:

```
Authorization: Bearer <MCP_BEARER_TOKEN>
```

**If the connector UI will not let you set a header**, there is a fallback. Set `MCP_ALLOW_QUERY_TOKEN=1` and the server also accepts `?token=<MCP_BEARER_TOKEN>` on the URL. It is **off by default and should stay off if the header works** — tokens in query strings end up in proxy and server logs in a way headers do not. Use it only if the alternative is not shipping.

### A key per caller

Another agent gets a key of its own, on a second listener that is not the public one:

```
MCP_CALLER_TOKENS=agent=<long random token>,other=<another one>
MCP_PRIVATE_PORT=3001
```

- A caller token works on `MCP_PRIVATE_PORT` only, as `Authorization: Bearer <token>`, never in the URL. The main port answers it 401, and the private port answers `MCP_BEARER_TOKEN` 401.
- Removing one entry and recreating the container revokes that caller and no other.
- `agent=sha256:<64 hex digits>` holds the SHA-256 of a token instead of the token. The caller makes a long random token, keeps it, and sends only the hash, so the token never travels. The hash itself opens nothing.
- With `MCP_CALLER_TOKENS` empty there is no second listener. A malformed entry, a repeated name or token, a missing `MCP_PRIVATE_PORT`, or one equal to `PORT` stops the server at start; the message never quotes a token.

Whatever `MCP_MODE` says, a caller is offered every read tool plus `immich_create_album`, `immich_add_to_album`, `immich_tag_assets`, `immich_picker_page`, `immich_catalog_pick`, `immich_upload_file`, `immich_upload_ticket`, `immich_download_ticket`, `immich_move_file`, `immich_delete_file`, `immich_trash_assets`, `cleanup_media`, `photos_find` and `photos_bring`, and nothing else. An image comes back at most 1600 px on the long edge and a video clip at most 720p; `immich_get_original` and `immich_download_ticket` are the ways to the full file.

**Getting a file out.** `immich_get_original` puts the file inside the MCP answer, so it is capped at `MCP_VIDEO_CLIP_MAX_MB` and costs the model's context what it weighs. `immich_download_ticket` answers with an address and a command instead, and the file goes over HTTP:

```
immich_download_ticket(asset_id="...")      or filename="IMG_1234.MOV"
  -> {"download_url", "expires_at", "filename", "size", "type", "command"}
curl -sS --fail -o "IMG_1234.MOV" "<download_url>"
```

The original is streamed from Immich byte for byte, up to 2 GB. The ticket works once, for 15 minutes, on the listener that gave it; used, expired and invented ones all get the same 404. The whole file is sent whatever `Range` asks for, so a download that breaks needs a new ticket. The ledger keeps the ticket's hash, the asset id, the caller and the times, in `downloads`. The address is `UPLOAD_URL` or `UPLOAD_PRIVATE_URL` with `/download` for `/upload`, so it needs no route of its own, and a listener without one gives no tickets.

Publish the private port on loopback or a private network, not through the Funnel.

`ops/caller_key.py` does this on the machine that runs the server, for a container `docker compose` started: `status`, `add NAME --sha256 HEX` and `revoke NAME`. It edits the one line in the running project's `.env`, publishes the private listener on `127.0.0.1:3103`, recreates the container, runs `ops/verify.py`, and puts everything back if any of that fails. `ops/publish.json` is the `tailscale serve` line for that port: the tailnet only.

`immich_tag_assets` needs an Immich API key with the `tag.create`, `tag.asset` and `asset.update` permissions. Tagging writes no file here, but Immich itself does: it records an asset's tags in an `.xmp` sidecar next to the original.

### Claude Duet's connector

claude.ai's connector form takes a URL and no header, so `duet` has a key of its own, `MCP_DUET_TOKEN` in the project's `.env`, that works on the public main listener as `?token=`. It does not need `MCP_ALLOW_QUERY_TOKEN`, which is about the main key. A call with it gets exactly a caller's tools and size caps, and its upload and download tickets use `UPLOAD_URL`. The private listener answers it 401. Removing the line and recreating the container revokes it. On the PC:

```powershell
python ops\caller_key.py duet-file $HOME\duet-connector.txt
python ops\autodeploy.py
```

The first command makes the key if there is none and writes the connector's URL to that new file, printing neither. Add it in claude.ai as a custom connector, then delete the file.

### Who has been calling

Every request to `/mcp`, on either listener and refused ones too, is one line in `ACCESS_DIR` (default `/models/access`, one file a day, 30 days): the time, the JSON-RPC method and the tool's name, the HTTP status, the address it came from, the user agent, and the **name** of the key that opened the door. Never the arguments, the answer, or a token, the ones that were tried included.

`immich_health` sums it up under `access`: calls in the last day and hour beside the usual, refused calls with why and from where, and callers from an address that has not been seen before. The first week is for learning the usual addresses. A caller with a key of its own is not offered this tool.

The address is the one Tailscale puts in `X-Forwarded-For`, and it is believed only from the machine the container runs on; behind another proxy every call reads as that proxy's. `ACCESS_KNOWN=name=cidr,name=cidr` names networks of your own. Tickets for `/upload` and `/download` are in the ledger, not here.

### Why the token matters more than it looks

The Immich API key stays on the host and is never sent to a client. The bearer token is the only thing standing between the open internet and your library, because a tunnel URL is guessable in principle. That is also why capability lives on **this** server rather than in the API key: `MCP_MODE` governs what the exposed endpoint can do, independently of what the key could do.

---

## Self-test

`selftest/` is a container that runs once per `docker compose up`, picks a real HEIC asset out of your library, calls the image tool, and writes `selftest-out/report.json` plus the image it got back. Point an agent at the report and it can confirm the thing works without you pasting any terminal output.

It judges the returned bytes rather than the server's claims — sniffing the file header and reading the dimensions straight out of the JPEG SOF marker:

```json
"verdict": {
  "check1_image_block": true,
  "check2_resized": true,
  "check3_not_heic": true,
  "bytes": 215201, "kb": 210, "mime": "image/jpeg",
  "actual_format": "jpeg", "header_matches_mimetype": true,
  "dimensions": { "width": 768, "height": 1024 }
}
```

It also recognises the tool names used by other Immich MCP servers, so you can point `MCP_URL` at one and compare like for like.

The upload path is **skipped unless you set `PROBE_UPLOAD=1`**, because testing it means writing a 1×1 JPEG into a real library.

---

## Things that cost me time

### `GET /api/albums/{id}` returns no assets in Immich v3

In Immich v3.1.0 that endpoint gives you album metadata and no assets array at all. The way to list an album's contents is search:

```
POST /api/search/metadata  {"albumIds": ["<id>"], "size": 1000}
```

and read `assets.items`. Sort by `fileCreatedAt` yourself — the returned order is not chronological.

### FastMCP's DNS-rebinding protection rejects every legitimate caller here

It refuses any `Host` header not on an allowlist, which breaks all three real callers: another container reaching the service by its compose name, a tunnel presenting the public `.ts.net` name, and a local probe using `localhost`. It is disabled deliberately (`TransportSecuritySettings(enable_dns_rebinding_protection=False)`). Nothing is lost, because the bearer token is what actually gates access — and unlike a `Host` header, an attacker cannot set it.

### The `mcp` SDK version is pinned on purpose

`FastMCP` moved out of `mcp.server.fastmcp` in a later SDK release, so an unpinned `>=1.9.0` happily resolves to a version where the import in this file does not exist. `mcp==1.27.0` is verified working.

### Videos need an explicit refusal

`immich_get_image` cannot render a `.MOV`, and most albums have one. Rather than fail obscurely it names the file and points at `immich_list_assets` to find a still in the same album — a model reading that recovers on its own.

### Name the machine in the "unreachable" message

A self-hosted library goes down because the machine under it is off. Set `IMMICH_HOST_HINT` and every failure message tells its reader which box to go and switch on, instead of surfacing a connection error nobody can act on.

---

## Verified against

Immich **v3.1.0**, `mcp` **1.27.0**, Python 3.12, Docker Desktop on Windows 11. The measurements above come from the self-test in this repo run against a live library, not from documentation.

## Related

[barryw/ImmichMCP](https://github.com/barryw/ImmichMCP) — a much larger C#/.NET Immich MCP server, ~49 tools. Worth a look if you want broad API coverage rather than a small read-only surface; at time of writing its image tools return originals and it documents no endpoint authentication of its own.

Not affiliated with or endorsed by the Immich project.

## License

MIT — see [LICENSE](LICENSE).
