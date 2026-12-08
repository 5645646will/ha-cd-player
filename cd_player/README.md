# CD Audio Player add-on

Home Assistant add-on for USB audio CD playback and FLAC ripping.

## Current status

Version 0.4.0 plays the inserted CD through Music Assistant:

- Detects the disc, reads its table of contents and identifies it with MusicBrainz.
- Streams each track as WAV over HTTP on port 8098 (local network only), with
  title, artist and album tags, exact duration and seeking.
- Sends the whole disc, or the disc from a chosen track, to a Music Assistant
  player from the add-on page, or automatically when a disc is inserted.

Ripping to FLAC is not implemented yet.

## Installation

Add this repository to **Settings → Apps → App store → Repositories**:

`https://github.com/5645646will/ha-cd-player`

Then install **CD Audio Player**.

## Configuration

| Option | Description |
| --- | --- |
| `music_assistant_player` | Music Assistant `media_player` entity that plays the CD, e.g. `media_player.living_room`. |
| `auto_play` | Start playback when a new disc is inserted (default `false`). |
| `stream_base_url` | Leave empty to use `http://<Home Assistant IP>:8098`. Set it if Music Assistant runs on another host or you changed the published port. |
| `paranoia` | Turn on cdparanoia verification. Safer on scratched discs, but may stutter during playback (default `false`). |

## Playing a CD

Open the add-on page from the sidebar. When a disc is inserted the track list
appears; press **Lire le CD dans Music Assistant** for the whole disc, or ▶ on
a track to start from it.

From an automation or script, call Music Assistant with the stream URLs:

```yaml
action: music_assistant.play_media
target:
  entity_id: media_player.living_room
data:
  media_type: track
  enqueue: replace
  media_id:
    - http://192.168.1.10:8098/cd/track/1.wav
    - http://192.168.1.10:8098/cd/track/2.wav
```

Stream endpoints (port 8098, reachable from private networks only):

- `/cd/track/<n>.wav`: track *n* of the inserted disc.
- `/cd/playlist.m3u`: the whole disc as an M3U playlist.
- `/cd/disc.json`: tracks, durations, titles and URLs.

The drive reads one place at a time: starting a new stream stops the previous one.

## Planned features

1. CD detection and track table (TOC).
2. MusicBrainz metadata lookup.
3. Direct CD audio playback and Music Assistant source (0.4.0).
4. Secure FLAC ripping to `/media/music`.
5. Home Assistant controls and progress sensors.
