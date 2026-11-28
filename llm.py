"""Shared code for uktr, eli12, fixtext, aikey and dictate: config, the LLM server, clipboard, popups.

Config: ~/.config/local-llm-hotkeys/config (KEY=value lines, # comments), overridden by
environment variables that start with HOTKEYS_, AIKEY_, UKTR_, ELI12_, FIX_ or DICTATE_.
Names from before 0.4 still work: ~/.config/uktr/config, UKTR_URL, ASK_MODEL ... (see RENAMED).
"""
import atexit
import contextlib
import html
import http.client
import json
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
CONFIG = os.path.join(_CONFIG_HOME, "local-llm-hotkeys", "config")
# Before 0.4; install.sh moves it. 0.3 did not look at XDG_CONFIG_HOME, so this one does not either.
OLD_CONFIG = os.path.expanduser("~/.config/uktr/config")
PREFIXES = ("HOTKEYS_", "AIKEY_", "UKTR_", "ELI12_", "FIX_", "DICTATE_", "ASK_")
# Renamed in 0.4; the old names still work. Settings for every tool got the project's prefix,
# the ask command became aikey. Settings of one tool (UKTR_MODEL, ELI12_LANG ...) kept theirs.
RENAMED = {"UKTR_URL": "HOTKEYS_URL", "UKTR_LANGUAGE": "HOTKEYS_LANGUAGE",
           "UKTR_ASR_URL": "HOTKEYS_ASR_URL", "UKTR_ASR_MODEL": "HOTKEYS_ASR_MODEL",
           "ASK_MODEL": "AIKEY_MODEL", "ASK_MODELS": "AIKEY_MODELS",
           "ASK_HISTORY": "AIKEY_HISTORY", "ASK_SCREEN_PROMPT": "AIKEY_SCREEN_PROMPT"}


def new_names(settings):
    """The settings with every old name also under its new name, unless the new name is set
    in the same place (the file, or the environment)."""
    out = dict(settings)
    for old, new in RENAMED.items():
        if old in out and new not in out:
            out[new] = out[old]
    return out


def read_config(path=None, environ=None):
    """The config file (the old one when there is no new one yet), with the environment on top."""
    if path is None:
        path = OLD_CONFIG if os.path.exists(OLD_CONFIG) and not os.path.exists(CONFIG) else CONFIG
    found = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                key, sep, val = line.strip().partition("=")
                if sep and key and not key.startswith("#"):
                    found[key.strip()] = val.split(" #")[0].strip()  # "KEY=val   # comment"
    except FileNotFoundError:
        pass
    environ = os.environ if environ is None else environ
    conf = new_names(found)
    conf.update(new_names({k: v for k, v in environ.items() if k.startswith(PREFIXES)}))
    return conf


conf = read_config()
URL = conf.get("HOTKEYS_URL", "http://localhost:52625/v1").rstrip("/")  # FastFlowLM on the NPU


LANGUAGES = {"en": "English", "nl": "Dutch", "de": "German", "fr": "French", "es": "Spanish",
             "it": "Italian", "pt": "Portuguese", "pl": "Polish", "uk": "Ukrainian", "ru": "Russian",
             "sv": "Swedish", "da": "Danish", "nb": "Norwegian", "fi": "Finnish", "cs": "Czech",
             "tr": "Turkish", "el": "Greek", "ja": "Japanese", "zh": "Chinese", "ko": "Korean"}


def parse_language(value):
    """'nl', 'nl_NL.UTF-8' or 'Dutch' -> ('nl', 'Dutch'). An unknown name is kept as it is."""
    value = value.strip()
    code = value.split(".")[0].split("_")[0].split("-")[0].lower()
    if code in LANGUAGES:
        return code, LANGUAGES[code]
    for c, name in LANGUAGES.items():
        if name.lower() == value.lower():
            return c, name
    return value.lower().replace(" ", "-"), value


def language(environ=None):
    """Your language: HOTKEYS_LANGUAGE, else the language of the desktop (LANGUAGE, LC_ALL,
    LC_MESSAGES, LANG, in that order). Translations and explanations are written in it."""
    if conf.get("HOTKEYS_LANGUAGE"):
        return parse_language(conf["HOTKEYS_LANGUAGE"])
    environ = os.environ if environ is None else environ
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        value = environ.get(var, "").split(":")[0]
        if value and value not in ("C", "POSIX") and not value.startswith("C."):
            return parse_language(value)
    return "en", "English"


class Error(Exception):
    """A problem to show to the user as it is, without a traceback."""


# C0 and C1 control characters except tab and newline, and the Unicode characters that change
# the direction or the visibility of text (bidi overrides, zero-width characters).
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


def plain(text):
    """Text without control characters; newlines and tabs stay. What a model or Whisper writes
    can come from a document or a web page of someone else. Escape sequences in it make a
    terminal act (set the title, write the clipboard, hide a link), an escape or a carriage
    return in text that is pasted into a terminal can run a command, and a bidi override
    shows text in another order than it is."""
    return CONTROL.sub("", text)


# --- the LLM server (OpenAI-compatible) ---

def refused(url):
    """What to say when the server at url takes a connection and closes it without an answer."""
    return (f"the model server ({url}) closed the connection without an answer. FastFlowLM (up to at "
            "least 1.0.11) does that to every request after 10 answers were stopped while it wrote "
            "them (https://github.com/ROCm/FastFlowLM/issues/680). Restart it: "
            "systemctl --user restart flm")


def _open(req, timeout):
    """urlopen, with refused() for a server that hangs up instead of answering."""
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as e:
        if isinstance(e.reason, (BrokenPipeError, ConnectionResetError)):
            raise Error(refused(req.full_url)) from None
        raise
    except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected):
        raise Error(refused(req.full_url)) from None


def _request(body, timeout):
    req = urllib.request.Request(URL + "/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    return _open(req, timeout)


def _body(messages, model, temperature, stream):
    # Thinking off: these are quick tools, and a thinking model takes many times longer.
    return {"model": model, "temperature": temperature, "stream": stream,
            "chat_template_kwargs": {"enable_thinking": False}, "messages": messages}


def chat(messages, model, temperature=0.2, timeout=600):
    """The whole reply to a list of chat messages."""
    with _request(_body(messages, model, temperature, False), timeout) as r:
        data = json.load(r)
    try:
        return plain(data["choices"][0]["message"]["content"]).strip()
    except (KeyError, IndexError, TypeError):
        raise Error(f"unexpected answer from the server: {str(data)[:200]}") from None


def complete(system, text, model, temperature=0.2):
    """The reply to one text with a system prompt."""
    return chat([{"role": "system", "content": system}, {"role": "user", "content": text}],
                model, temperature)


def load(model, timeout=600):
    """Make the server load a model, with a request for one token. FastFlowLM keeps one chat
    model in memory, so loading a small one frees the memory of a big one."""
    body = _body([{"role": "user", "content": "hi"}], model, 0, False)
    body["max_tokens"] = 1
    with _request(body, timeout) as r:
        r.read()


DRAIN_AT_EXIT = 30  # seconds a program waits at exit for stopped answers to end (see _Stream)
_END = object()
_streams = set()  # streams whose reader still runs


class _Stream:
    """One streaming request, read by a thread of its own; the lines go through a queue.

    Why a thread: the reader must be able to stop at once (Stop, Esc, Ctrl+C), also before the
    first word, while the connection must not be cut. FastFlowLM (up to at least 1.0.11) never
    frees a connection whose client leaves while it writes: after 10 stopped answers it refuses
    every request until it restarts (https://github.com/ROCm/FastFlowLM/issues/680). So leave()
    only closes our sending side and wakes the reader of the queue; the server sees that we are
    gone, cancels the answer and writes its end, and this thread reads that end before it closes
    the connection. That can take as long as a model load. A Ctrl+C reaches only the main thread,
    never this one, so it cannot break off a read halfway."""

    def __init__(self, url, body, timeout):
        self.url, self.lines, self.stop, self.sock = url, queue.Queue(), threading.Event(), None
        self.thread = threading.Thread(target=self.read, args=(body, timeout), daemon=True)
        _streams.add(self)
        self.thread.start()

    def read(self, body, timeout):
        url = urllib.parse.urlsplit(self.url)
        kind = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        conn = kind(url.hostname, url.port, timeout=timeout)
        try:
            conn.connect()
            self.sock = conn.sock
            if self.stop.is_set():
                return  # nothing was sent: the server just sees a connection close
            try:
                conn.request("POST", url.path, json.dumps(body).encode(),
                             {"Content-Type": "application/json"})
                r = conn.getresponse()
            except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected):
                if not self.stop.is_set():
                    self.lines.put(Error(refused(self.url)))
                return
            if r.status != 200:
                self.lines.put(Error(f"server error {r.status}: {r.read().decode('utf-8', 'replace')[:300]}"))
                return
            for line in r:  # after leave(), this reads on to the end, so the server can finish
                if not self.stop.is_set():
                    self.lines.put(line)
        except (OSError, http.client.HTTPException) as e:
            if not self.stop.is_set():
                self.lines.put(e)
        finally:
            conn.close()
            self.lines.put(_END)
            _streams.discard(self)

    def leave(self):
        """The answer is not wanted any more: let the server end it, and wake the reader."""
        if self.stop.is_set():
            return
        self.stop.set()
        if self.sock:
            with contextlib.suppress(OSError):
                self.sock.shutdown(socket.SHUT_WR)
        self.lines.put(_END)


@atexit.register
def _drain_at_exit():
    """At exit, give stopped answers a moment to end, so that the server can finish them."""
    deadline = time.monotonic() + DRAIN_AT_EXIT
    for stream in list(_streams):
        stream.thread.join(max(0, deadline - time.monotonic()))


class Cancel:
    """Stops a chat_stream() from another thread at once, also while it still waits for the first
    word (the model may be loading). Pass it to chat_stream(), then call cancel()."""

    def __init__(self):
        self.cancelled, self.stream = False, None

    def cancel(self):
        self.cancelled = True
        if self.stream:
            self.stream.leave()


def _stream_lines(body, timeout, cancel):
    """The lines of a streaming reply, from a _Stream. However the reader stops before the end
    (cancel(), Ctrl+C, an error, or right after [DONE]), the stream is left so that the server
    can finish the answer: see _Stream."""
    stream = _Stream(URL + "/chat/completions", body, timeout)
    cancel.stream = stream
    if cancel.cancelled:
        stream.leave()
    try:
        while (item := stream.lines.get()) is not _END:
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        stream.leave()
        if cancel.stream is stream:
            cancel.stream = None


def chat_stream(messages, model, temperature=0.5, timeout=600, cancel=None):
    """Yield the reply in pieces, as the model writes it. cancel: a Cancel, to stop it."""
    cancel = cancel or Cancel()
    for line in _stream_lines(_body(messages, model, temperature, True), timeout, cancel):
        if cancel.cancelled:
            return
        line = line.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        chunk = json.loads(data)
        if "error" in chunk:
            raise Error(f"server error: {chunk['error']}")
        piece = plain((chunk.get("choices") or [{}])[0].get("delta", {}).get("content") or "")
        if piece:
            yield piece


def chunks(text, size=1500):
    """Split text at paragraph breaks into parts of about `size` characters.
    Small models drift on long input, so long text goes to the model in parts."""
    buf = ""
    for para in text.split("\n\n"):
        if buf and len(buf) + len(para) > size:
            yield buf
            buf = ""
        buf = f"{buf}\n\n{para}" if buf else para
    if buf.strip():
        yield buf


# --- audio: Whisper speech-to-text ---

RATE = 16000  # Whisper wants 16 kHz mono
# Whisper invents these on silence or noise; such a result counts as nothing heard.
HALLUCINATIONS = ("thank you", "thanks for watching", "дякую за перегляд", "субтитри",
                  "продолжение следует", "спасибо за просмотр", "редактор субтитров",
                  "bedankt voor het kijken", "ondertiteling", "untertitel")


def wav_bytes(pcm):
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def transcribe(pcm, lang=""):
    """Text of 16 kHz mono s16 audio ("" for nothing or a known hallucination).
    lang: a code such as uk or nl; "" lets Whisper guess (unreliable on short audio)."""
    boundary = "uktrboundary7d1f"
    fields = {"model": conf.get("HOTKEYS_ASR_MODEL", "whisper-v3:turbo"), "response_format": "json"}
    if lang:
        fields["language"] = lang
    body = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in fields.items())
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
             "Content-Type: audio/wav\r\n\r\n").encode() + wav_bytes(pcm) + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(conf.get("HOTKEYS_ASR_URL", URL).rstrip("/") + "/audio/transcriptions",
                                 body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with _open(req, timeout=120) as r:
        text = plain(json.load(r).get("text", "")).strip()
    if not any(c.isalnum() for c in text) or text.lower().strip(" .!…") in HALLUCINATIONS:
        return ""  # "***", "..." or a known hallucination: nothing was said
    return text


def rms(pcm):
    """Loudness of s16 audio (every 4th sample is enough). The average is taken off first:
    some microphones add a constant offset (here -4678) that is not sound."""
    import array
    a = array.array("h", pcm[:len(pcm) & ~1])[::4]  # a short last block from parec can be odd
    if not a:
        return 0.0
    mean = sum(a) / len(a)
    return (sum((x - mean) ** 2 for x in a) / len(a)) ** 0.5


# --- files ---

def run(cmd, what, timeout=600):
    """The output of a helper such as pdftotext or pandoc. A crafted document can keep a
    helper busy forever; from the Dolphin menu nobody could cancel that, so it is stopped."""
    try:
        return subprocess.run(cmd, capture_output=True, check=True, timeout=timeout,
                              encoding="utf-8", errors="replace").stdout
    except FileNotFoundError:
        raise Error(f"{cmd[0]} is not installed (needed for {what})") from None
    except subprocess.TimeoutExpired:
        raise Error(f"{cmd[0]} took more than {timeout:g} s and was stopped") from None
    except subprocess.CalledProcessError as e:
        raise Error(f"{cmd[0]} failed: {e.stderr.strip()[:200]}") from None


def extract(path):
    """The text of a document: .pdf .epub .docx .odt .html, or any text file."""
    ext = os.path.splitext(path)[1].lower()
    path = os.path.abspath(path)  # a file name that starts with "-" is not read as an option
    if ext == ".pdf":
        text = run(["pdftotext", "-layout", path, "-"], "PDF files")
        if not text.strip():
            raise Error("no text layer in this PDF (scanned?); OCR it first, e.g. ocrmypdf")
        return text
    if ext in (".epub", ".docx", ".html", ".htm", ".odt"):
        # --sandbox: pandoc reads no other file and nothing from the network for this document.
        return run(["pandoc", "--sandbox", "-t", "plain", "--wrap=none", path], f"{ext} files")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError as e:
        raise Error(str(e)) from None


# --- desktop: clipboard, notifications, popup window ---

def clipboard():
    """The clipboard text ("" when it is empty or holds no text, such as an image)."""
    r = subprocess.run(["wl-paste", "--no-newline", "--type", "text"], capture_output=True)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def copy(text):
    subprocess.run(["wl-copy"], input=text, text=True)


def notify(msg, app, timeout=3000):
    # The body is markup (Plasma shows links and bold); msg can hold copied text or a file name.
    subprocess.run(["notify-send", "-a", app, "-t", str(timeout), app, html.escape(msg)])


def textbox_lines(text):
    """The lines of text as kdialog --textbox must get them, so that it shows them as they are.
    kdialog shows a line that starts with an HTML tag as rich text: a translated document
    could then hide part of its own translation (a span in a 1 px font) or lose its tags. Each
    line is made explicit rich text with the characters escaped, and white space kept."""
    return [f'<qt><span style="white-space:pre-wrap">{html.escape(line)}</span></qt>'
            for line in text.split("\n")]


def popup(title, text):
    """Show text in a window; it is also copied to the clipboard (as it is)."""
    copy(text)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8") as f:
        f.write("\n".join(textbox_lines(text)))
        f.flush()
        subprocess.run(["kdialog", "--title", title, "--textbox", f.name, "800", "500"])


@contextlib.contextmanager
def errors(app, gui):
    """Report any failure: a notification when started from a hotkey or Dolphin (gui=True,
    nobody sees stderr there), else a one-line message on stderr and exit status 1."""
    try:
        yield
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as e:
        msg = plain(str(e) if isinstance(e, Error) else f"{type(e).__name__}: {e}")
        if gui:
            notify(f"failed: {msg}", app, 10000)
            sys.exit(1)
        sys.exit(f"{app}: {msg}")
