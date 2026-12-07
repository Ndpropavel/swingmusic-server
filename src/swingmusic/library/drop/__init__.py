"""
Dropbox: download a SoundCloud / Yandex Music link into the library.

See ``DROPBOX_SPEC.md``. Modules:

* ``dedupe``   -- normalisation and de-duplication by (artist, title)
* ``resolver`` -- turns a link into a list of tracks (Yandex API / yt-dlp)
* ``fetcher``  -- downloads one track (audio + tags + cover + lyrics)
* ``queue``    -- the job queue, progress tracking and history
"""
