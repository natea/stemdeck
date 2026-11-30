# Transcription server

<sub>[Back to the README](../README.md)</sub>

Turning a song's stems into notes is the slowest thing StemDeck does. On an Apple Silicon Mac the largest model runs on the CPU, and the six stems of one 3.5 minute rock song took 21 minutes 34 seconds. Sent to an NVIDIA machine on the same network, the same six stems took 1 minute 43 seconds.

A transcription server lets you keep StemDeck where you sit and borrow a second machine for that one job. StemDeck sends it one stem at a time and gets the notes back. The library, the player and every file stay on your own computer.

It is for a machine and a network you control: your LAN, or a tailnet. It has one access token and transcribes one stem at a time. It is not built to face the open internet.

## What is sent, and what is kept

With a server set up and switched on, transcribing a song sends the server:

- the audio of each stem you transcribe, one request per stem
- that stem's name (`bass`, `guitar`, ...)
- which kind of transcriber the stem is routed to

Nothing else about the song is sent: no title, no source link, no tags, no lyrics, no other stem. The request carries no cookie.

The server keeps nothing. Each request's audio is written to a folder of its own under `<data>/transcribe-server/`, and that folder is removed when the request ends, whether it was answered, cancelled or cut off. The notes travel back in the answer and are never written to the server's disk. It has no library and never opens one.

With no server set up, which is the default, StemDeck transcribes on your own computer and sends no audio anywhere.

## Install

The server is part of StemDeck's own code, so the second machine needs the same checkout and the same Python environment as a [build from source](build-from-source.md):

```sh
git clone https://github.com/stemdeckapp/stemdeck
cd stemdeck
uv sync
```

It needs `ffmpeg` on the `PATH`, as StemDeck does. It downloads the transcription models on first use (up to 536 MB), into the same folders StemDeck uses.

Keep the two machines on the same version. They check that they speak the same protocol before any audio is sent, and StemDeck says so if they do not.

## Start it

On the machine itself only, with no token, to try it:

```sh
.venv/bin/python -m app.transcribe_server
```

That listens on `127.0.0.1:8766`. To be reached from another machine it needs an access token, and it refuses to start on any other address without one:

```sh
export STEMDECK_TRANSCRIBE_SERVER_TOKEN=sd-choose-your-own-long-token
.venv/bin/python -m app.transcribe_server --host 100.101.102.103 --port 8766
```

Use the machine's tailnet or LAN address for `--host`. The token is 16 to 128 printable characters with no spaces. Started without one on a network address, the server prints a freshly generated token you can use.

| Option | Default | Meaning |
|---|---|---|
| `--host` | `127.0.0.1` | Address to listen on. |
| `--port` | `8766` | Port to listen on. |
| `--device` | `auto` | What to compute on: `auto`, `cuda`, `mps` or `cpu`. |
| `--no-keep-loaded` | off | Give the models' memory back after every stem. Each stem then pays for a reload. |

| Variable | Meaning |
|---|---|
| `STEMDECK_TRANSCRIBE_SERVER_TOKEN` | The access token callers must send. Required on any address other than this machine. |
| `STEMDECK_IDLE_UNLOAD_MINUTES` | Minutes without a request before the models are unloaded (default `10`, `0` for never). |
| `STEMDECK_TRANSCRIBE_<STEM>` | Which transcriber a stem goes to, as in [Configuration](configuration.md). StemDeck sends its own choice with each stem, so the client's setting wins. |
| `STEMDECK_DATA_DIR` | Where the server's working folder and the model folders live. |

The models stay loaded between stems and between songs, so only the first stem of each kind waits for a load. They are unloaded after the idle period, and at once when a caller cancels.

## Point StemDeck at it

In StemDeck, open **Settings > General** and find **Transcription server**:

1. **Address**: `http://100.101.102.103:8766` (a bare `host:port` is taken as http).
2. **Access token**: the one the server was started with.
3. Press **Test**. It shows the server's version, what it computes on and which transcribers it has, or says why it could not connect. Testing sends no audio.
4. Press **Save**. The switch turns sending off again without forgetting the address, and **Clear** forgets both.

The same two values can be given as `STEMDECK_TRANSCRIBE_REMOTE_URL` and `STEMDECK_TRANSCRIBE_REMOTE_TOKEN`; what is saved in Settings wins.

From then on the Transcribe dialog says which machine the stems will go to before you start, and each transcribed stem says whether it was transcribed on this computer or on the server.

A machine that cannot transcribe by itself (a Mac with an Intel processor) gets the Transcribe control once a server is set up. The Notation view joins it the next time StemDeck is opened.

## When the link fails

StemDeck never switches to transcribing on your own computer by itself. A run that could not happen on the server ends and says which thing went wrong:

| What StemDeck says | What happened |
|---|---|
| The transcription server could not be reached | Nothing answered at that address, or what answered is not a transcription server. |
| The transcription server refused the access token | The token is missing or wrong. |
| The transcription server is busy | It is transcribing for someone else. It does one stem at a time and does not queue. |
| StemDeck and the transcription server need to be the same version | They speak different protocol versions. No audio was sent. |
| The connection to the transcription server was lost | The link dropped during the run. Stems that had finished kept their notes. |

Where your computer can transcribe by itself, the dialog then offers **Run on this computer instead**, as a new run you start.

Cancelling in StemDeck closes the connection, and the server stops that stem at once. A server that sends nothing for `STEMDECK_TIMEOUT_TRANSCRIPTION` seconds (default 1800) is given up as stalled.

## Keeping the token and the audio private

The token and the audio cross the network as they are over plain `http://`. That is fine on a tailnet, where the link is already encrypted, and acceptable on a home network you trust. StemDeck warns in Settings when the address is plain http to a host that is not this machine, a private-range address or a `.ts.net` name.

For anything else put https in front of the server (a reverse proxy, or `tailscale serve`) and use an `https://` address. StemDeck verifies the certificate and does not follow redirects, so a mistyped address cannot bounce a stem somewhere else.

The token is never shown back in full, and is not written to StemDeck's logs or the server's.

## NVIDIA on ARM (DGX Spark)

StemDeck pins PyTorch 2.6, which does not drive the GB10 GPU in a DGX Spark. What was installed by hand there, and works (Python 3.12, `torch 2.9.1+cu130`, `torchvision 0.24.1`, `torchaudio 2.9.1`):

```sh
uv sync --python 3.12
uv pip install --no-deps torch==2.9.1+cu130 torchvision==0.24.1+cu130 \
    --index-url https://download.pytorch.org/whl/cu130
uv pip install --no-deps torchaudio==2.9.1
```

`--no-deps` replaces the three packages without re-resolving the rest. After that, start the server with `.venv/bin/python` as above, not `uv run`: `uv run` puts the environment back to what the lock file says, PyTorch 2.6 included.

`torchaudio` 2.9 cannot save audio without `torchcodec`, which has no ARM build for this PyTorch. Transcription saves no audio, so the server is not affected.

Measured there, from a StemDeck on an Apple Silicon Mac over a tailnet, on one 3.5 minute rock song with six stems stored as MP3: 1 minute 43 seconds for all six, with every model loaded during the run (loading takes one to two seconds each there). Transcribed on the Mac itself, the same six stems took 21 minutes 34 seconds.

The notes are not identical between the two machines, because they run different PyTorch versions on different hardware. Note counts per stem were within 1% of each other for five of the six stems and 4.3% apart for the sixth.

### Check free GPU memory

The largest model needs a few gigabytes while it runs, and the server holds its models until the idle period ends. If something else is using the GPU, make room first:

```sh
nvidia-smi
```

On the Spark a model server had to be stopped before transcription would fit. `--no-keep-loaded` gives the memory back after every stem if the machine is shared.

## The two routes

Both take `Authorization: Bearer <token>` when the server has a token. They are described with the rest of the [HTTP API](api.md#transcription-server).
