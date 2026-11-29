"""The intercom's debug console, through the bench service's API on 127.0.0.1:3521.

A line goes in with POST /console, which answers the cursor of its marker in the serial log; the reply
is the device's lines after that cursor, up to its prompt.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

BENCH_URL = "http://127.0.0.1:3521"
PROMPT = "intercom> "
# An ESP-IDF log line, which the device may print in the middle of a reply.
LOG_LINE = re.compile(r"^[EWIDV] \(\d+\) ")


class ConsoleError(RuntimeError):
    pass


class Console:
    def __init__(self, url=BENCH_URL):
        self.url = url
        self.transcript = []

    def _call(self, method, path, body=None, params=None, timeout=60):
        url = self.url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        deadline = time.monotonic() + 20
        while True:
            request = urllib.request.Request(url, data=data, method=method)
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                text = error.read().decode(errors="replace")
                # A job such as another agent's flash holds the bench: wait for it.
                if error.code == 409 and time.monotonic() < deadline:
                    time.sleep(1)
                    continue
                raise ConsoleError(f"{method} {path}: {error.code} {text}") from None

    def run(self, line, expect=None, timeout=15):
        """The reply's lines, the device's log lines among them left out. With `expect`, a regex one of
        them must match."""
        cursor = self._call("POST", "/console", {"line": line})["cursor"]
        answer = self._call(
            "GET", "/log", params={"since": cursor, "wait": PROMPT, "timeout": timeout}, timeout=timeout + 10
        )
        lines = []
        for entry in answer["lines"]:
            if entry.get("marker"):
                continue
            text = entry["text"]
            if text.startswith(PROMPT):
                # A log line printed right after the prompt shares its line.
                text = text[len(PROMPT) :]
                if not text:
                    continue
            if LOG_LINE.match(text):
                continue
            lines.append(text)
        self.transcript.append({"time": time.time(), "line": line, "reply": lines})
        if any(text.startswith("Unknown command") or text.startswith("Usage:") for text in lines):
            raise ConsoleError(f"{line!r}: {' / '.join(lines)}")
        if expect and not any(re.search(expect, text) for text in lines):
            raise ConsoleError(f"{line!r}: {' / '.join(lines) or 'no reply'}")
        return lines

    def commands(self):
        """The command names help lists: each starts a line, its description is indented."""
        names = set()
        for text in self.run("help"):
            match = re.match(r"^([a-z][\w-]*)\b", text)
            if match:
                names.add(match.group(1))
        return names

    def heap(self):
        """Internal RAM's free, minimum-ever-free and largest block, in bytes."""
        for text in self.run("heap"):
            match = re.match(r"^internal\s+free\s+(\d+)\s+min free\s+(\d+)\s+largest block\s+(\d+)", text)
            if match:
                free, min_free, largest = (int(g) for g in match.groups())
                return {"internal_free": free, "internal_min_free": min_free, "internal_largest": largest}
        raise ConsoleError("heap: no internal line in the reply")

    def log_cursor(self):
        """The serial log's cursor now, to read the device's lines of a span afterwards."""
        return self._call("GET", "/status")["log"]["cursor"]

    def state(self):
        for text in self.run("state"):
            if text.startswith("{"):
                return json.loads(text)
        raise ConsoleError("state: no JSON in the reply")
