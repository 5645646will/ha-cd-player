# CD Audio Player add-on

Home Assistant add-on for USB audio CD playback and FLAC ripping.

## Current status

Version 0.1.0 is a first diagnostic skeleton. It is intended to validate:

- ARM64 and AMD64 container builds.
- Explicit access to the optical device at `/dev/sr0`.
- Writable access to Home Assistant's local media directory, mounted at `/media`.

It does **not** yet play audio, query MusicBrainz, rip discs, or integrate with Music Assistant.

## Installation

Add this repository to **Settings → Apps → App store → Repositories**:

`https://github.com/5645646will/ha-cd-player`

Then install **CD Audio Player**.

## First validation

Start the add-on and open its Ingress page. The diagnostic page reports whether the container can open `/dev/sr0`.

If the device is not accessible, inspect the add-on logs before changing host security settings.

## Planned features

1. CD detection and track table (TOC).
2. MusicBrainz metadata lookup.
3. Direct CD audio playback and Music Assistant source.
4. Secure FLAC ripping to `/media/music`.
5. Home Assistant controls and progress sensors.
