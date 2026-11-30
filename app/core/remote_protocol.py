"""What StemDeck and a transcription server agree on before either says a word.

Shared by the server (app/transcribe_server.py) and the client
(app/pipeline/notes.py) so the two cannot disagree about the version they
speak, the header that carries it or what a token looks like. Nothing here
imports anything: the server must not pull in the library, and the settings
module must not pull in the server.
"""

from __future__ import annotations

import re

# Bumped when a client and a server on different numbers could not understand
# each other. The client checks it on /v1/health before it sends any audio.
PROTOCOL_VERSION = 1
PROTOCOL_HEADER = "X-StemDeck-Protocol"

# A token is printable ASCII with no spaces, so it travels in a header as it
# is. The minimum is what the server refuses to start below on a network
# address: short enough to type, long enough not to be guessed.
TOKEN_MIN_CHARS = 16
TOKEN_MAX_CHARS = 128
_TOKEN_RE = re.compile(rf"^[\x21-\x7e]{{{TOKEN_MIN_CHARS},{TOKEN_MAX_CHARS}}}$")

# The server's port when none is given, and the path of its two routes.
DEFAULT_PORT = 8766
HEALTH_PATH = "/v1/health"
TRANSCRIPTIONS_PATH = "/v1/transcriptions"


def token_ok(token: object) -> bool:
    """Whether ``token`` could be a server's access token at all."""
    return isinstance(token, str) and bool(_TOKEN_RE.match(token))
