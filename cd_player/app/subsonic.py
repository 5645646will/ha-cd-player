"""Minimal OpenSubsonic API that presents the inserted CD as one album.

Music Assistant's Subsonic provider talks to this. It browses artists and
albums, syncs them into its library, and calls `stream` to play a track, so
the CD is picked and sent to any speaker from Music Assistant itself.

Only the calls a music player needs are implemented. Everything else that a
client may call answers with an empty result, and unknown calls answer
"not found" and are logged so missing ones show up in the add-on log.

Ids: artist "ar-<disc>~<ed>", album "al-<disc>~<ed>", track "tr-<disc>~<ed>-<n>".
<ed> is a short hash of the titles in use. Music Assistant only rereads an
item it already has when its id changes, so choosing another edition (or
typing titles in) gives the album new ids and the next sync replaces it.
"""

import hashlib
import hmac
import json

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
        self.key = f"{self.disc_id}~{edition_tag(disc, album_meta, track_meta)}"
        self.artist_id = f"ar-{self.key}"
        self.album_id = f"al-{self.key}"

    def track_id(self, number):
        return f"tr-{self.key}-{number}"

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
            "id": self.track_id(track["number"]),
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

    # Lists used by answer(): one artist, one album for an audio CD.
    def all_artists(self):
        return [self.artist()]

    def all_albums(self):
        return [self.album()]

    def all_songs(self):
        return self.songs()

    def find_song(self, song_id):
        parsed = parse_track_id(song_id)
        if not parsed or parsed[0] != self.disc_id:
            return None
        return next((t for t in self.disc["tracks"] if t["number"] == parsed[1]), None)


def edition_tag(disc, album_meta, track_meta):
    """Short hash of the album and track titles, part of every id."""
    titles = [album_meta.get(k) for k in ("album", "artist", "date", "release_id")]
    for track in disc["tracks"]:
        meta = track_meta(track["number"]) or {}
        titles.append([meta.get("title"), meta.get("artist")])
    blob = json.dumps(titles, ensure_ascii=False).encode()
    return hashlib.sha1(blob).hexdigest()[:8]


def disc_of(item_id):
    """'al-<disc>~<ed>' -> 'al-<disc>': the id without its edition tag."""
    return (item_id or "").split("~", 1)[0]


def parse_track_id(song_id):
    """'tr-<disc>~<ed>-<n>' -> (disc, n), or None. Disc ids may contain '-'.

    The edition tag is ignored, so a track queued in Music Assistant before
    the titles changed still plays.
    """
    if not song_id or not song_id.startswith("tr-"):
        return None
    disc, _, number = song_id[3:].rpartition("-")
    disc = disc_of(disc)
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
    artists = lib.all_artists() if lib else []
    albums = lib.all_albums() if lib else []
    songs = lib.all_songs() if lib else []
    letters = {}
    for artist in artists:
        letters.setdefault((artist["name"][:1] or "#").upper(), []).append(artist)
    index = [{"name": letter, "artist": letters[letter]} for letter in sorted(letters)]
    item_id = params.get("id")
    artist = next((a for a in artists if a["id"] == item_id), None)
    album = next((a for a in albums if a["id"] == item_id), None)

    def album_songs(album_id):
        return [song for song in songs if song["albumId"] == album_id]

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
        if artist:
            return {"artist": dict(artist, album=[
                a for a in albums if a["artistId"] == item_id])}, None
        return None, (70, "Artist not found")
    if method in ("getArtistInfo", "getArtistInfo2"):
        return {"artistInfo2" if method.endswith("2") else "artistInfo": {}}, None
    if method in ("getAlbumInfo", "getAlbumInfo2"):
        return {"albumInfo": {}}, None
    if method == "getAlbum":
        if album:
            return {"album": dict(album, song=album_songs(item_id))}, None
        return None, (70, "Album not found")
    if method in ("getAlbumList", "getAlbumList2"):
        key = "albumList2" if method.endswith("2") else "albumList"
        return {key: {"album": _page(albums, params, "size", "offset", 10)}}, None
    if method == "getSong":
        song = next((s for s in songs if s["id"] == item_id), None)
        if song:
            return {"song": song}, None
        return None, (70, "Song not found")
    if method == "getMusicDirectory":
        if artist:
            return {"directory": {"id": item_id, "name": artist["name"], "child": [
                a for a in albums if a["artistId"] == item_id]}}, None
        if album:
            return {"directory": {"id": item_id, "name": album["name"],
                                  "parent": album["artistId"],
                                  "child": album_songs(item_id)}}, None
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


CONTENT_TYPES = {
    ".mp3": "audio/mpeg", ".flac": "audio/flac", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".oga": "audio/ogg", ".opus": "audio/ogg", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".wma": "audio/x-ms-wma", ".aif": "audio/aiff", ".aiff": "audio/aiff",
    ".ape": "audio/x-ape", ".wv": "audio/x-wavpack", ".dsf": "audio/x-dsf",
    ".dff": "audio/x-dff",
}


def _number(value):
    """'3/12' or '3' -> 3, else None."""
    try:
        return int(str(value).split("/", 1)[0].strip())
    except (TypeError, ValueError):
        return None


class DataLibrary:
    """Subsonic objects for a data disc of music files.

    Files are grouped into albums by their album tag (with the album artist),
    else by folder. Ids: artist "dar-<disc>-<n>", album "dal-<disc>-<n>",
    song "df-<disc>-<index in audio_files>".
    """

    def __init__(self, disc):
        self.disc_id = disc["disc_id"]
        self.disc = disc
        groups = {}
        for index, item in enumerate(disc["audio_files"]):
            tags = item.get("tags") or {}
            folder = item["path"].rsplit("/", 1)[0] if "/" in item["path"] else ""
            if tags.get("album"):
                key = ("tag", tags.get("albumartist") or "", tags["album"])
            else:
                key = ("folder", folder)
            groups.setdefault(key, []).append((index, item))
        self._artists, self._albums, self._songs = {}, [], []
        self.album_folders = {}
        for number, (key, items) in enumerate(sorted(groups.items(), key=lambda kv: (
                kv[0][-1] or "").lower())):
            album_id = f"dal-{self.disc_id}-{number}"
            tags = [i[1].get("tags") or {} for i in items]
            artist_names = {t.get("albumartist") or t.get("artist") for t in tags} - {None}
            artist_name = artist_names.pop() if len(artist_names) == 1 else (
                "Artistes divers" if artist_names else (disc.get("volume") or "CD de données"))
            artist_id = self._artist_id(artist_name)
            name = key[2] if key[0] == "tag" else (
                key[1].rsplit("/", 1)[-1] or disc.get("volume") or "CD de données")
            year = next((_number(t.get("date", "")[:4]) for t in tags if t.get("date")), None)
            songs = []
            for position, (index, item) in enumerate(items, start=1):
                tag = item.get("tags") or {}
                ext = item.get("ext") or ("." + item["path"].rsplit(".", 1)[-1].lower())
                song = {
                    "id": f"df-{self.disc_id}-{index}",
                    "parent": album_id, "albumId": album_id, "artistId": artist_id,
                    "isDir": False,
                    "title": tag.get("title") or item["path"].rsplit("/", 1)[-1].rsplit(".", 1)[0],
                    "album": name,
                    "artist": tag.get("artist") or artist_name,
                    "track": _number(tag.get("tracknumber")) or position,
                    "discNumber": _number(tag.get("discnumber")) or 1,
                    "coverArt": album_id,
                    "duration": int(round(item.get("duration") or 0)),
                    "size": item["size"],
                    "contentType": CONTENT_TYPES.get(ext, "application/octet-stream"),
                    "suffix": ext.lstrip("."),
                    "path": item["path"],
                    "isVideo": False, "type": "music", "mediaType": "song",
                }
                for field, key_ in (("bitRate", "bitrate"), ("bitDepth", "bits"),
                                    ("samplingRate", "sample_rate"),
                                    ("channelCount", "channels")):
                    if item.get(key_):
                        song[field] = item[key_]
                if year:
                    song["year"] = year
                if tag.get("genre"):
                    song["genre"] = tag["genre"]
                songs.append(song)
            songs.sort(key=lambda s: (s["discNumber"], s["track"], s["title"].lower()))
            album = {
                "id": album_id, "name": name, "title": name, "artist": artist_name,
                "artistId": artist_id, "parent": artist_id, "coverArt": album_id,
                "songCount": len(songs), "duration": sum(s["duration"] for s in songs),
                "created": "2000-01-01T00:00:00Z", "isDir": True,
            }
            if year:
                album["year"] = year
            self._albums.append(album)
            self._songs.extend(songs)
            self.album_folders[album_id] = sorted({
                i[1]["path"].rsplit("/", 1)[0] if "/" in i[1]["path"] else "" for i in items})
        for artist in self._artists.values():
            artist["albumCount"] = sum(1 for a in self._albums if a["artistId"] == artist["id"])
            artist["coverArt"] = next(a["id"] for a in self._albums
                                      if a["artistId"] == artist["id"])

    def _artist_id(self, name):
        if name not in self._artists:
            self._artists[name] = {"id": f"dar-{self.disc_id}-{len(self._artists)}",
                                   "name": name}
        return self._artists[name]["id"]

    def all_artists(self):
        return list(self._artists.values())

    def all_albums(self):
        return list(self._albums)

    def all_songs(self):
        return list(self._songs)

    def file_of(self, song_id):
        """audio_files entry for a song id of this disc, or None."""
        prefix = f"df-{self.disc_id}-"
        if not song_id or not song_id.startswith(prefix) or not song_id[len(prefix):].isdigit():
            return None
        index = int(song_id[len(prefix):])
        files = self.disc["audio_files"]
        return files[index] if index < len(files) else None

    def cover_file(self, album_id):
        """Image file in the album's folder (cover/folder/front first), or None."""
        folders = self.album_folders.get(album_id)
        if folders is None:
            return None
        images = [f for f in self.disc.get("extra_files", [])
                  if f.get("ext") in (".jpg", ".jpeg", ".png")
                  and (f["path"].rsplit("/", 1)[0] if "/" in f["path"] else "") in folders]
        if not images:
            images = [f for f in self.disc.get("extra_files", [])
                      if f.get("ext") in (".jpg", ".jpeg", ".png") and "/" not in f["path"]]

        def rank(f):
            name = f["path"].rsplit("/", 1)[-1].lower()
            return (0 if name.startswith(("cover", "folder", "front")) else 1, name)

        return min(images, key=rank) if images else None
