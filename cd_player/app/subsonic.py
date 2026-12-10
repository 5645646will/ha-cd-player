"""Minimal OpenSubsonic API that presents the inserted CD as one album.

Music Assistant's Subsonic provider talks to this. It browses artists and
albums, syncs them into its library, and calls `stream` to play a track, so
the CD is picked and sent to any speaker from Music Assistant itself.

Only the calls a music player needs are implemented. Everything else that a
client may call answers with an empty result, and unknown calls answer
"not found" and are logged so missing ones show up in the add-on log.

Ids: artist "ar-<disc>", album "al-<disc>", track "tr-<disc>-<n>".
"""

import hashlib
import hmac

API_VERSION = "1.16.1"


def envelope(payload=None, version="0"):
    body = {
        "status": "ok",
        "version": API_VERSION,
        "type": "ha-cd-player",
        "serverVersion": version,
        "openSubsonic": True,
    }
    body.update(payload or {})
    return {"subsonic-response": body}


def error(code, message, version="0"):
    body = envelope(version=version)
    body["subsonic-response"]["status"] = "failed"
    body["subsonic-response"]["error"] = {"code": code, "message": message}
    return body


def check_auth(params, username, password):
    """Validate Subsonic credentials. No password configured = open access."""
    if not password:
        return True
    if username and params.get("u") != username:
        return False
    if params.get("t") and params.get("s"):
        expected = hashlib.md5((password + params["s"]).encode("utf-8")).hexdigest()
        return hmac.compare_digest(expected, params["t"].lower())
    given = params.get("p") or ""
    if given.startswith("enc:"):
        try:
            given = bytes.fromhex(given[4:]).decode("utf-8")
        except ValueError:
            return False
    return hmac.compare_digest(given, password)


class Library:
    """Subsonic objects for one disc.

    `disc` is the cached disc dict from main (disc_id, tracks) and `meta` a
    function (number -> {title, artist, album, cover_art_url, ...}).
    """

    def __init__(self, disc, album_meta, track_meta):
        self.disc = disc
        self.disc_id = disc["disc_id"]
        self.album_meta = album_meta
        self.track_meta = track_meta
        self.artist_id = f"ar-{self.disc_id}"
        self.album_id = f"al-{self.disc_id}"

    @property
    def artist_name(self):
        return self.album_meta.get("artist") or "CD audio"

    def artist(self):
        return {
            "id": self.artist_id,
            "name": self.artist_name,
            "albumCount": 1,
            "coverArt": self.album_id,
        }

    def album(self, with_songs=False):
        tracks = self.disc["tracks"]
        album = {
            "id": self.album_id,
            "name": self.album_meta.get("album") or "CD audio",
            "artist": self.artist_name,
            "artistId": self.artist_id,
            "coverArt": self.album_id,
            "songCount": len(tracks),
            "duration": int(sum(t["duration_s"] for t in tracks)),
            "created": "2000-01-01T00:00:00Z",
            # Subsonic "Child" form, used by getMusicDirectory/getAlbumList.
            "isDir": True,
            "title": self.album_meta.get("album") or "CD audio",
            "parent": self.artist_id,
        }
        year = str(self.album_meta.get("date") or "")[:4]
        if year.isdigit():
            album["year"] = int(year)
        if self.album_meta.get("release_id"):
            album["musicBrainzId"] = self.album_meta["release_id"]
        if with_songs:
            album["song"] = self.songs()
        return album

    def song(self, track):
        meta = self.track_meta(track["number"])
        data_bytes = track["sectors"] * 2352
        return {
            "id": f"tr-{self.disc_id}-{track['number']}",
            "parent": self.album_id,
            "isDir": False,
            "title": meta.get("title") or f"Piste {track['number']}",
            "album": self.album_meta.get("album") or "CD audio",
            "artist": meta.get("artist") or self.artist_name,
            "albumId": self.album_id,
            "artistId": self.artist_id,
            "track": track["number"],
            "discNumber": 1,
            "coverArt": self.album_id,
            "duration": int(round(track["duration_s"])),
            "size": data_bytes + 44,
            "contentType": "audio/wav",
            "suffix": "wav",
            "bitRate": 1411,
            "bitDepth": 16,
            "samplingRate": 44100,
            "channelCount": 2,
            "isVideo": False,
            "type": "music",
            "mediaType": "song",
        }

    def songs(self):
        return [self.song(track) for track in self.disc["tracks"]]

    def find_song(self, song_id):
        prefix = f"tr-{self.disc_id}-"
        if not song_id or not song_id.startswith(prefix):
            return None
        number = song_id[len(prefix):]
        for track in self.disc["tracks"]:
            if str(track["number"]) == number:
                return track
        return None


def parse_track_id(song_id):
    """'tr-<disc>-<n>' -> (disc, n), or None. Disc ids may contain '-'."""
    if not song_id or not song_id.startswith("tr-"):
        return None
    disc, _, number = song_id[3:].rpartition("-")
    if not disc or not number.isdigit():
        return None
    return disc, int(number)


def _int(params, name, default):
    try:
        return int(params.get(name, default))
    except (TypeError, ValueError):
        return default


def _page(items, params, count_name, offset_name, default_count):
    offset = max(_int(params, offset_name, 0), 0)
    count = max(_int(params, count_name, default_count), 0)
    return items[offset:offset + count]


def _matches(query, *values):
    query = (query or "").strip().strip('"').lower()
    if not query or query == "*":
        return True
    return any(query in (value or "").lower() for value in values)


def answer(method, params, library):
    """Build the payload for a Subsonic method.

    Returns (payload_dict, None) on success or (None, (code, message)) when the
    call fails. `library` is None when no disc is inserted.
    """
    lib = library
    artists = [lib.artist()] if lib else []
    albums = [lib.album()] if lib else []
    songs = lib.songs() if lib else []
    index = [{"name": artists[0]["name"][:1].upper() or "#", "artist": artists}] if lib else []
    item_id = params.get("id")

    if method in ("ping", "scrobble", "star", "unstar", "setRating", "savePlayQueue"):
        return {}, None
    if method == "getLicense":
        return {"license": {"valid": True}}, None
    if method == "getOpenSubsonicExtensions":
        return {"openSubsonicExtensions": [{"name": "formPost", "versions": [1]}]}, None
    if method == "getMusicFolders":
        return {"musicFolders": {"musicFolder": [{"id": 1, "name": "CD"}]}}, None
    if method == "getArtists":
        return {"artists": {"ignoredArticles": "", "index": index}}, None
    if method == "getIndexes":
        return {"indexes": {"ignoredArticles": "", "lastModified": 0, "index": index}}, None
    if method == "getArtist":
        if lib and item_id == lib.artist_id:
            return {"artist": dict(lib.artist(), album=albums)}, None
        return None, (70, "Artist not found")
    if method in ("getArtistInfo", "getArtistInfo2"):
        return {"artistInfo2" if method.endswith("2") else "artistInfo": {}}, None
    if method in ("getAlbumInfo", "getAlbumInfo2"):
        return {"albumInfo": {}}, None
    if method == "getAlbum":
        if lib and item_id == lib.album_id:
            return {"album": lib.album(with_songs=True)}, None
        return None, (70, "Album not found")
    if method in ("getAlbumList", "getAlbumList2"):
        key = "albumList2" if method.endswith("2") else "albumList"
        return {key: {"album": _page(albums, params, "size", "offset", 10)}}, None
    if method == "getSong":
        track = lib.find_song(item_id) if lib else None
        if track:
            return {"song": lib.song(track)}, None
        return None, (70, "Song not found")
    if method == "getMusicDirectory":
        if lib and item_id == lib.artist_id:
            return {"directory": {"id": item_id, "name": lib.artist_name,
                                  "child": albums}}, None
        if lib and item_id == lib.album_id:
            return {"directory": {"id": item_id, "name": albums[0]["name"],
                                  "parent": lib.artist_id, "child": songs}}, None
        if item_id == "1":
            return {"directory": {"id": "1", "name": "CD", "child": albums}}, None
        return None, (70, "Directory not found")
    if method in ("search2", "search3"):
        query = params.get("query")
        key = "searchResult3" if method == "search3" else "searchResult2"
        found_artists = [a for a in artists if _matches(query, a["name"])]
        found_albums = [a for a in albums if _matches(query, a["name"], a["artist"])]
        found_songs = [s for s in songs if _matches(query, s["title"], s["artist"], s["album"])]
        return {key: {
            "artist": _page(found_artists, params, "artistCount", "artistOffset", 20),
            "album": _page(found_albums, params, "albumCount", "albumOffset", 20),
            "song": _page(found_songs, params, "songCount", "songOffset", 20),
        }}, None
    if method == "getRandomSongs":
        return {"randomSongs": {"song": songs[:_int(params, "size", 10)]}}, None
    if method in ("getSongsByGenre",):
        return {"songsByGenre": {}}, None
    if method in ("getSimilarSongs", "getSimilarSongs2"):
        return {"similarSongs2" if method.endswith("2") else "similarSongs": {}}, None
    if method == "getTopSongs":
        return {"topSongs": {}}, None
    if method in ("getStarred", "getStarred2"):
        return {"starred2" if method.endswith("2") else "starred": {}}, None
    if method == "getGenres":
        return {"genres": {}}, None
    if method == "getPlaylists":
        return {"playlists": {"playlist": []}}, None
    if method == "getPlaylist":
        return None, (70, "Playlist not found")
    if method == "getPodcasts":
        return {"podcasts": {"channel": []}}, None
    if method == "getNewestPodcasts":
        return {"newestPodcasts": {}}, None
    if method == "getInternetRadioStations":
        return {"internetRadioStations": {}}, None
    if method == "getLyrics":
        # Lyrics.value is required by clients (py-opensonic): empty, not absent.
        return {"lyrics": {"value": ""}}, None
    if method == "getLyricsBySongId":
        return {"lyricsList": {"structuredLyrics": []}}, None
    if method == "getPlayQueue":
        return {"playQueue": {"username": params.get("u") or "cd",
                              "changed": "2000-01-01T00:00:00Z",
                              "changedBy": "ha-cd-player"}}, None
    if method == "getBookmarks":
        return {"bookmarks": {}}, None
    if method == "getNowPlaying":
        return {"nowPlaying": {}}, None
    if method == "getScanStatus":
        return {"scanStatus": {"scanning": False, "count": len(songs)}}, None
    if method == "getUser":
        return {"user": {"username": params.get("u") or "cd", "scrobblingEnabled": False,
                         "adminRole": False, "settingsRole": False, "downloadRole": True,
                         "uploadRole": False, "playlistRole": False, "coverArtRole": False,
                         "commentRole": False, "podcastRole": False, "streamRole": True,
                         "jukeboxRole": False, "shareRole": False,
                         "videoConversionRole": False, "folder": [1]}}, None
    return None, (70, f"Method {method} not supported")
