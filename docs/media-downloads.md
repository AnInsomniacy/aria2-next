# Media downloads

Aria2 Next downloads HLS and MPEG-DASH presentations and records live streams.
GPAC owns manifest parsing, representation selection, segment addressing, and
playlist updates. libcurl owns HTTP(S), TLS, cookies, proxies, and transfers.
FFmpeg's libraries demux and remux the downloaded media without transcoding.
There are no child download tools, player, Python runtime, or .NET runtime in
the engine. Webpage extraction and browser resource discovery are not provided.

The engine owns output naming. Send a page title as `filename-hint` with
`filename-hint-source=title`; dots in the title are preserved and the selected
container extension is appended. A filename hint or explicit `out` uses the
selected container extension. Hints are already decoded text; neither the desktop
nor extension should guess the final path or decode the name again.

## CLI

```sh
aria2-next 'https://example.org/video/index.m3u8'
aria2-next --media=dash --media-format=mkv 'https://example.org/manifest'
aria2-next --media-record-time=3600 'https://example.org/live/index.m3u8'
```

| Option | Default | Meaning |
| --- | --- | --- |
| `media` | `auto` | `auto`, `file`, `hls`, `dash`, or `collection`. Auto recognizes manifest URL suffixes and HTTP content types; explicit HLS/DASH also supports extensionless endpoints. File saves the resource unchanged. |
| `media-format` | `mp4` | Output container: `mp4`, `mkv`, or compatible subtitle-only `vtt`. |
| `media-video` | `best` | Highest bandwidth video source, `none`, or an opaque track ID. |
| `media-audio` | `best` | Audio source: `best`, `none`, a language, or an opaque track ID. |
| `media-subtitles` | `none` | Subtitle source: `none`, `best`, a language, or an opaque track ID. |
| `media-pause-after-probe` | `false` | Publish the available representations and pause before fetching payload segments. |
| `media-request-contexts` | Empty | JSON array of HTTP request contexts, each containing a source `url` and `headers` name/value pairs. |
| `media-record-time` | `0` | Live media duration limit in seconds; zero records until stopped or the source ends. Stops at a complete segment boundary. |

Only representations supported by the native client can be selected. Multiplexed
HLS sources can contain both video and audio; at least one audio/video/subtitle source
is required, and a multiplexed source cannot be combined with another rendition; packet filtering applies the
requested output track types. Download quality is fixed, not dynamically reduced
to follow network speed. DRM and unsupported encryption modes fail explicitly.
Standard HLS AES-128 uses OpenSSL's native cipher implementation. MP4 cannot
represent every subtitle/codec combination; use MKV when required. The engine
does not silently transcode or discard selected unsupported streams.

Initial track selection applies before fetching initialization or media packets.
HLS rendition languages remain distinct even when they share a group ID. AES-128
initialization follows the key active at `EXT-X-MAP`, independently of later media
keys. VOD keys are reused within the task; live keys are refreshed.
Packed AAC uses the transport timestamp parsed by FFmpeg from ID3 metadata.
Complete HLS fragments retain their final samples; rounded playlist durations
do not truncate audio. Discontinuity boundaries still delimit adjacent epochs.

DASH supports indexed MP4 and complete WebM representations. Declared MP4 index
ranges are fetched together and parsed by GPAC. Period boundaries limit retained
packets, including fragments that extend past the advertised presentation.

Track types use GPAC's codec registry rather than relying on a container MIME
type. Explicit track or language requests fail when unavailable. DASH
presentation offsets, HLS subtitle timestamp maps, initialization changes,
and discontinuity boundaries are preserved during remuxing. A period that only
changes its parameter sets, such as an inserted segment encoded separately,
continues the track: H.264 and HEVC carried in Annex B (MPEG-TS) may change
parameter sets and resolution, and audio may change its configuration while
keeping its codec, sample rate and channel count. Codec or track layout changes
that cannot be combined without transcoding fail explicitly, with error code 1
and `media.errorCode` `unsupported_source`.
WebVTT text segments and ISO WebVTT (`wvtt`) tracks can be retained in Matroska.
GPAC parses boxed cues, including simultaneous cues and their identifiers and
settings; FFmpeg preserves their sample timing. Unsupported subtitle inputs fail
explicitly instead of disappearing from the output.

A source `checksum` is not applied to remuxed output. Media tasks reject that
combination; use `media=file` to save and verify the original resource instead.
Native demuxer diagnostics are routed through the engine's debug logger, while
terminal failures remain visible at error level.

Existing HTTP options configure authentication, request headers, timeouts,
proxying, certificate validation, and per-task rate limits. Browser-supplied
request contexts retain their exact origin boundary, including scheme and port.
Each redirect, child playlist, segment and key request selects its own context.
libcurl resolves redirect destinations and supplies native HTTP, TLS and cookie
behavior. Custom headers never inherit another origin's context. Existing `header`
and HTTP user/password options apply only to the source origin for media requests.
Remote manifests cannot request arbitrary local files or executable protocols.

`media-request-contexts` accepts at most eight distinct origins, 32 headers and
16 KiB of header names/values per origin. Transport and conditional headers are
rejected. Use explicit `media=hls|dash` for an extensionless authenticated source:
scoped media headers apply after the task enters the native media path.

```json
[{"url":"https://media.example/master.m3u8","headers":[{"name":"referer","value":"https://example.com/watch"}]}]
```

Inspection reads manifests and required indexes; it does not start payload
recording. Each inspection metadata response is limited to 16 MiB.
Browser credentials are sensitive task options. The native session retains them
for restart, so protect the session file. Do not copy them into application history.

## RPC

Use `aria2.addUri` and the normal task control methods. A media presentation
keeps one GID throughout discovery, selection, download/recording, and remuxing.
Segments are not exposed as separate tasks.
`changeUri` does not replace a media presentation; submit a new task for a new
source URI.

`tellStatus`, `tellActive`, `tellWaiting`, and stopped task results expose a
`media` object. Example during a finite download:

```json
{
  "status": "active",
  "totalLength": "0",
  "completedLength": "0",
  "media": {
    "state": "downloading",
    "protocol": "hls",
    "live": "false",
    "duration": "60000",
    "completedDuration": "20000",
    "downloadedLength": "4194304",
    "progress": "0.333333",
    "lengthKnown": "false",
    "error": "",
    "errorCode": "",
    "tracks": []
  }
}
```

Durations use milliseconds and integer counters use decimal strings. Media
progress is based on completed media duration. Output byte lengths remain
unknown until remuxing finishes: source segment bytes are not the same quantity
as the final container size. `media.downloadedLength` reports retained media
payload, independently of the standard network speed. Live tasks do not report
a fabricated total duration percentage. Frontends must use the media fields,
not interpret unknown output size as zero download progress.

HLS live progress measures the common audio/video recording window using native
media timestamps. Independently refreshed playlists may start at different
positions; their sequence numbers cannot synchronize different tracks. MP4 edit
lists retain decoder preroll outside the visible recording. Matroska starts at
the next usable video keyframe and trims preceding audio, so its recording
boundary can differ by a keyframe interval.
DASH live clocks are normalized to a zero-based output timeline.

Media phases are `waiting`, `probing`, `awaiting-selection`, `downloading`,
`recording`, `finalizing`, `paused`, `complete`, `error`, and `removed`. Standard
RPC status retains the ordinary task lifecycle. Only successful muxing and
publishing the output file produce a completed task.

Track IDs derive from native representation identity and media attributes, not
manifest positions. Reordering does not select a different rendition. A missing
or ambiguous identity fails explicitly. Treat IDs as opaque and do not parse them.
Track `frameRate` uses a decimal string; zero means unknown.

`getVersion.mediaFeatures` advertises `request-contexts`, `stable-track-ids` and
`structured-errors`. `media.errorCode` is empty outside failures; failures identify
`unsupported_source`, `authentication_required`, `protected_media`,
`unsupported_selection` or `probe_failed` independently of diagnostic text.

To choose tracks, add with `media-pause-after-probe=true`, inspect `media.tracks`,
then use `changeOption` to set the selection and `media-pause-after-probe=false`
before `unpause`. Task options affecting selection or output change while paused.

`aria2.finishMedia(gid)` ends an active, paused or failed live recording and
finalizes its completed media. A failed recording is requeued and publishes its
retained segments without contacting the source. Pause retains the task; remove
cancels it and discards its recovery state. Finishing and deleting are separate
operations.

A live source that stops updating its playlist without an end marker, or sends no
new segment for 5 minutes, ends the recording with what it captured, as ffmpeg and
streamlink do. A recording that captured nothing fails instead.

`aria2.retryMedia(gid[, options])` requeues a failed media task with the same GID and
retained native recovery data. It does not delete the stopped result until queue
insertion succeeds. Invalid or non-media results are rejected without mutation.
Optional changes use the native paused-task option validator.
Use this method instead of removing the result and submitting a new GID:
`removeDownloadResult` intentionally discards media recovery data.

## Recovery and storage

State is created on demand under `state-dir/media/state.db`. Task-owned cache
files live under `state-dir/media/tasks/<gid>`. SQLite stores stable representation
identities, manifest identity, and committed segment positions. Completed network resources
are content-addressed and verified before reuse. Mutable live manifests and
resources are refreshed rather than permanently served from the resume cache.

Paused tasks restore their saved media progress without network activity.
Resume reopens the native client and reuses verified completed resources. Remuxing
is rebuilt from committed fragments; an old MP4 is never blindly appended to.
Changed presentation/selection identity invalidates incompatible checkpoints.
Live recovery starts within the available server window and checks segment
continuity against committed positions before accepting new content.
HLS checkpoint identity uses the manifest's media sequence, independent of
segment filenames. Resume seeks directly to that sequence instead of downloading
the preceding server window. DASH UTC synchronization uses the clock response's
receive time. Cancellation and terminal playlist refresh errors return
control to the engine without an unbounded native retry loop.
Live recording cannot recover media that has already left the server's window;
gaps and a source disappearing without a proper end signal are reported as errors.

DASH checkpoints use presentation time rather than a rolling playlist index.
Resume restores the MPD Period and each selected track's committed position.
Following Period starts close the preceding Period, and empty future timelines
wait for publication. Completed fragment durations come from their actual native
timeline entries, including updates after an initially empty Period. The native
client's bounded live availability policy handles a
briefly missing segment; exhausted delivery fails instead of skipping content.
Playlist waits honor native timing and wake on pause, removal or finish.

Remuxing writes directly to a staging file on the destination filesystem.
Files are synchronized before their publication record is committed. Recovery
verifies the staged or already-published file before completing an interrupted
publication. Selection and output format cannot change while publication is
pending. Completion/removal clears task-owned recovery data; cleanup failure
does not invalidate a successfully published file. Existing output uses the native auto-file-renaming policy; the resolved name
is retained for recovery. Overwriting requires explicit permission.

Media state schema 4 stores stable DASH presentation positions and HLS media clocks. It
discards incompatible earlier checkpoints and task caches. Existing downloaded
output is kept.
Windows media files use native extended paths without changing system-wide
long-path settings. No adjacent `.aria2` control files are created.

## Validation

Run `tools/transfer_validation/run media` independently. The module uses local
Caddy and FFmpeg-generated fixtures and checks decoded media, track selection,
byte ranges, encryption, different presentation offsets, initialization changes,
subtitle timestamps, multi-period content, recording, and paused restart.
FFmpeg/ffprobe and OpenSSL executables are developer-only fixture/oracle dependencies.
No public streaming service is used by the local module or CTest. Run the separate
public suite with `python3 tools/transfer_validation/media/public.py`; see the
[public E2E plan](media-e2e.md) for sources and acceptance criteria.

## Captured inputs

The `captured-inputs` capability adds `media-input`, a bounded JSON object with
`manifests`, `tracks` and `keys`. Inline manifests retain their original URLs;
subsequent live refreshes use HTTP. Track inputs have stable IDs, declared content
types, ordered HTTP URLs and optional millisecond start offsets. `media=collection`
inspects this composition without fetching payload, then downloads and remuxes its
tracks through the existing native transport. Ordered URLs represent compatible
fragments of one byte stream, not arbitrary complete files for concatenation.

Keys and IVs are 16-byte hexadecimal values. A key URL restricts a candidate to that
manifest key; an empty URL supplies a fallback. OpenSSL performs AES-128-CBC and
FFmpeg verifies candidate outputs. No decryption algorithm is implemented in the
browser or desktop. DRM and unsupported sample-encryption schemes remain explicit
errors. Keep input plans and scoped credentials out of application history.

`media-start-time` and `media-end-time` select finite HLS/DASH boundaries in seconds;
zero means the source boundary. Native GPAC seeking and segment completion determine
the actual range. Collections and live sources reject these options. This is lossless
segment selection, not frame-accurate editing or transcoding.

The media build enables FLV, AVI, ASF, MPEG-PS, MPEG video and subtitle demuxers plus
the WebVTT muxer for compatible browser inputs. Browser MediaRecorder codec support
and output-container compatibility still determine which captures can be remuxed.
