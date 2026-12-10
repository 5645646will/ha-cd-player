# CD Audio Player add-on

Home Assistant add-on for USB audio CD playback and FLAC ripping.

## Current status

Version 0.6.0 makes the inserted CD a source in Music Assistant:

- Detects the disc, reads its table of contents and identifies it with MusicBrainz.
- Runs a small Open Subsonic server on port 4040 (local network only) that
  presents the CD as one album, with titles, artist and cover art.
- In Music Assistant you browse to that album, pick your speakers and play.
  Tracks stream as WAV, with seeking.
- Read-ahead: as soon as a disc is inserted, the whole disc is read in one
  continuous pass into a temporary cache (`/tmp`, up to ~700 MB, wiped on disc
  change), and playback is served from it. If a track is wanted before the
  reader gets there, the reader jumps to it first.
- Disc titles and covers are saved in `/data/discs`, so a disc seen before is
  recognised instantly. The add-on page shows their size and can purge them.

- Rips the disc to FLAC, MP3, Opus or WAV under `/media`, tagged from
  MusicBrainz with the cover (see below).

## Installation

Add this repository to **Settings → Apps → App store → Repositories**:

`https://github.com/5645646will/ha-cd-player`

Then install **CD Audio Player**.

## Adding the CD to Music Assistant

1. In Music Assistant open **Settings → Providers → Add → Open Subsonic**.
2. Base URL: `http://127.0.0.1` when Music Assistant runs on the same Home
   Assistant (the LAN address of the host may not work from Music Assistant).
   Port `4040`, server path empty.
3. Username and password: fill in both, with anything (e.g. `ma` / `ma`),
   unless you set `subsonic_password` (and optionally `subsonic_username`) in
   the add-on options. Empty fields make the connection fail.
4. The CD shows up as an album. Pick it and your speakers in Music Assistant.

### Keeping Music Assistant up to date when you change discs

Music Assistant copies the album into its library during a provider sync. To
have the add-on start that sync when a disc goes in or out, create a
long-lived token in Music Assistant (**Settings → Profile**) and paste it in
the `music_assistant_token` option. Without a token, press **Mettre à jour
Music Assistant** on the add-on page, or sync the provider in Music Assistant.

## Ripping

On the add-on page, pick a format and a mode, then press **Extraire le CD**.
Files go to `<rip_folder>/<artist>/<album> (<year>)/NN - <title>.<ext>`, with
`cover.jpg` in the album folder and the cover embedded in each file.

- **Secure** (default): cdparanoia reads with full verification. Slower, but
  the right choice for an archive. Playback is unavailable during the rip.
- **Fast**: rips from the read-ahead cache (no verification), playback stays
  available.

## Options

| Option | Description |
| --- | --- |
| `subsonic_username` | Username Music Assistant must use. Empty = any. |
| `subsonic_password` | Password Music Assistant must use. Empty = no password. |
| `music_assistant_token` | Music Assistant long-lived token, used to start a sync when the disc changes. |
| `music_assistant_url` | Music Assistant address. Empty = `http://172.30.32.1:8095` (same host). |
| `read_ahead` | Read the whole disc into a temporary cache at insertion (default `true`). |
| `rip_format` | `flac`, `mp3`, `opus` or `wav` (default `flac`). |
| `rip_mode` | `secure` or `fast` (default `secure`). |
| `rip_folder` | Destination inside `/media` (default `/media/music`). |
| `rip_flac_level` | FLAC compression 0-8 (default 5). |
| `rip_mp3_quality` | `V0`, `V2`, `V4`, `320k`, `256k` or `192k` (default `V0`). |
| `rip_opus_bitrate` | Opus bitrate in kbit/s, 64-256 (default 160). |
| `paranoia` | Turn on cdparanoia verification. Safer on scratched discs, but may stutter during playback (default `false`). |

The drive reads one place at a time: starting a new stream stops the previous one.

## Planned features

1. CD detection and track table (TOC).
2. MusicBrainz metadata lookup.
3. Direct CD audio playback as a Music Assistant source (0.4.0).
4. Secure ripping to `/media/music` (0.6.0).
5. Home Assistant controls and progress sensors.
