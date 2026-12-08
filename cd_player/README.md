# CD Audio Player add-on

Home Assistant add-on for USB audio CD playback and FLAC ripping.

## Current status

Version 0.4.0 makes the inserted CD a source in Music Assistant:

- Detects the disc, reads its table of contents and identifies it with MusicBrainz.
- Runs a small Open Subsonic server on port 4040 (local network only) that
  presents the CD as one album, with titles, artist and cover art.
- In Music Assistant you browse to that album, pick your speakers and play.
  Tracks stream as WAV straight from the drive, with seeking.

Ripping to FLAC is not implemented yet.

## Installation

Add this repository to **Settings → Apps → App store → Repositories**:

`https://github.com/5645646will/ha-cd-player`

Then install **CD Audio Player**.

## Adding the CD to Music Assistant

1. In Music Assistant open **Settings → Providers → Add → Open Subsonic**.
2. Base URL: `http://<Home Assistant IP>`, port `4040`, server path empty.
3. Username and password: anything, unless you set `subsonic_password`
   (and optionally `subsonic_username`) in the add-on options.
4. The CD shows up as an album when you browse the provider. Music Assistant
   adds it to its library at the next sync; start a sync by hand after
   changing discs to see it there right away.

## Options

| Option | Description |
| --- | --- |
| `subsonic_username` | Username Music Assistant must use. Empty = any. |
| `subsonic_password` | Password Music Assistant must use. Empty = no password. |
| `paranoia` | Turn on cdparanoia verification. Safer on scratched discs, but may stutter during playback (default `false`). |

The drive reads one place at a time: starting a new stream stops the previous one.

## Planned features

1. CD detection and track table (TOC).
2. MusicBrainz metadata lookup.
3. Direct CD audio playback as a Music Assistant source (0.4.0).
4. Secure FLAC ripping to `/media/music`.
5. Home Assistant controls and progress sensors.
