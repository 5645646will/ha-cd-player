# CD Audio Player add-on

Home Assistant add-on for USB audio CD playback and FLAC ripping.

## Current status

Version 0.12.2 makes the inserted CD a source in Music Assistant:

- Detects the disc, reads its table of contents and identifies it with MusicBrainz.
- Runs a small Open Subsonic server on port 4040 (local network only) that
  presents the CD as one album, with titles, artist and cover art.
- In Music Assistant you browse to that album, pick your speakers and play.
  Tracks stream as WAV, with seeking.
- Read-ahead, set on the page (or in Home Assistant): **Piste en cours et
  suivante** (default: the track being played and the next one are read into
  a temporary cache in `/tmp`), **Tout le disque** (the whole disc in one pass
  from insertion, up to ~700 MB, wiped on disc change) or **Désactivée**
  (playback reads the CD directly).
- Playback goes on during a secure rip: what the rip reads also fills the
  cache, and the tracks being listened to are ripped first.
- Shows the audio format of the inserted disc: PCM 16 bits / 44.1 kHz /
  1411 kbit/s for an audio CD (with pre-emphasis and CD-Text flags).
- Tracks and files on the page are clickable: they play on the remote's
  player. Playback settings and the remote stay visible without a disc.
- **Remote**: the page has play/pause, previous, next, stop, power and volume
  for a Music Assistant player, shows what it is playing, and can start the
  disc on it (needs `music_assistant_token`).
- **Data discs** (CD or DVD of MP3, FLAC, WAV, Ogg, AAC… files): the page
  lists the files with codec, sample rate, bit depth and bitrate, grouped
  by folder (one collapsible block per album on a compilation). "Extraire"
  then copies the files as they are, without re-encoding (turning MP3s into
  FLAC would only take more space). In Music Assistant the files show up as
  albums (grouped by their album tags, else by folder, with a cover.jpg /
  folder.jpg found next to them) and are streamed as they are. Every name
  tree on the disc (Rock Ridge, Joliet, UDF, ISO 9660) is listed and the one
  showing the most audio files wins; on a multisession disc the last session
  is read. If no audio file is found, the log lists the first files seen.
- When a disc goes in, the page and Home Assistant show "Lecture du disque…"
  at once, without the previous disc's cover, while the new disc is read.
- **Insérer** button: closes the tray (drives with a motorised tray only).
- Disc titles and covers are saved in `/data/discs`, so a disc seen before is
  recognised instantly. The add-on page shows their size and can purge them.

- Rips the disc to FLAC, MP3, Opus or WAV under `/media`, tagged from
  MusicBrainz with the cover (see below).
- Finds the right disc of a double album or box set (by disc ID), and lets you
  pick another MusicBrainz edition on the page. The choice is remembered.
- Unknown disc: the titles stored on the disc (CD-Text) are used when there
  are any, and the page has a form to type or correct the titles.
- **Éjecter** button on the page (refused while a rip is running).
- Automatic playback when a disc goes in (see below).

## Home Assistant entities

With the **Mosquitto broker** add-on installed (and the MQTT integration set
up, which Home Assistant offers on its own once Mosquitto runs), the add-on
creates a **Lecteur CD** device through MQTT discovery. Nothing to configure:
the broker is found through the Supervisor. Turn it off with `ha_entities: false`.

| Entity | What it does |
| --- | --- |
| Disque (sensor) | Aucun disque, Prêt, Lecture, Extraction, Non reconnu. Attributes: artist, album, year, label, track titles, duration… |
| Artiste, Album, Pistes (sensors) | The disc in the drive. |
| Pochette (image) | The album cover. |
| Disque présent, Lecture en cours (binary sensors) | For automations. |
| Extraction (sensor, %) and État de l'extraction | Rip progress and message. |
| Lecture anticipée (sensor, %) | Read-ahead progress (diagnostic). |
| Insérer, Éjecter, Extraire le CD, Annuler l'extraction, Mettre à jour Music Assistant (buttons) | Same as on the page. |
| Lecture automatique, Lecture auto seulement si allumé (switches), Lecteur par défaut (select) | Automatic playback settings, shared with the page. |
| Format d'extraction, Mode de lecture anticipée (selects), Extraction sécurisée (switch) | Used by the Extraire button, and preselected on the page. |

"Lecture en cours" is on while Music Assistant is reading a track from the add-on.

## Automatic playback

On the add-on page, under **Lecture automatique**, tick *Lancer la lecture à
l'insertion* and pick the default player (the list comes from Music
Assistant, so the `music_assistant_token` option is needed). With *Seulement
si le lecteur est déjà allumé*, nothing starts when that player is off or
unreachable; the CD just stays available in Music Assistant. Players that
have no power control count as on. No automatic playback during a rip.
These settings are kept in `/data/settings.json`.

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

The same sync runs when you pick another edition or type titles in. Music
Assistant does not reread an album it already has, so the album and track ids
carry a short tag of the titles in use (`al-<disc>~<tag>`): new titles give a
new album in Music Assistant, and the old one is removed by the sync.

## Ripping

On the add-on page, pick a format and a mode, then press **Extraire le CD**.
Files go to `<rip_folder>/<artist>/<album> (<year>)/NN - <title>.<ext>` (with a
`CD <n>` sub-folder for a disc of a set), with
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
| `read_ahead` | Starting value of the read-ahead setting: `true` = played track and the next one, `false` = off. Then change it on the page (default `true`). |
| `rip_format` | `flac`, `mp3`, `opus` or `wav` (default `flac`). |
| `rip_mode` | `secure` or `fast` (default `secure`). |
| `rip_folder` | Destination inside `/media` (default `/media/music`). |
| `rip_flac_level` | FLAC compression 0-8 (default 5). |
| `rip_mp3_quality` | `V0`, `V2`, `V4`, `320k`, `256k` or `192k` (default `V0`). |
| `rip_opus_bitrate` | Opus bitrate in kbit/s, 64-256 (default 160). |
| `ha_entities` | Create the Home Assistant device over MQTT (default `true`, needs the Mosquitto broker add-on). |
| `paranoia` | Turn on cdparanoia verification. Safer on scratched discs, but may stutter during playback (default `false`). |

The drive reads one place at a time: starting a new stream stops the previous one.

## Planned features

1. CD detection and track table (TOC).
2. MusicBrainz metadata lookup.
3. Direct CD audio playback as a Music Assistant source (0.4.0).
4. Secure ripping to `/media/music` (0.6.0).
5. Edition choice, CD-Text and typed-in titles, eject, automatic playback, new page (0.7.0).
6. Home Assistant entities through MQTT: sensors, eject and rip buttons, settings (0.8.0).
