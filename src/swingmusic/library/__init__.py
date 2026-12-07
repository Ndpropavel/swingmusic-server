"""
Library services: scanning, cover art, lyrics and the dropbox download queue.

Everything here is written so it can be imported outside of a running server
(tests build their own config dir + music dir) and so the music directory may
be mounted read-only: nothing in this package writes next to the audio files
unless the user explicitly asks for it (dropbox download target).
"""
