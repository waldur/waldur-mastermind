"""Ask ty's language server where definitions are referred to.

``ty check`` has no rule for unused code, but the server that editors use
answers "find references", and resolves types to do so: two functions with the
same name in different modules are different functions to it.
"""

from __future__ import annotations

import json
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlparse

# How long the server may stay silent, in seconds. An answer takes a fraction of
# one, after some for the first.
PATIENCE = 120


class Location(NamedTuple):
    path: str  # relative to the root
    line: int  # from 1
    column: int = 0  # from 0


def ty_binary() -> str:
    """The ty of the running interpreter's environment, else the one on PATH."""
    beside = str(Path(sys.executable).parent)
    found = shutil.which("ty", path=beside) or shutil.which("ty")
    if not found:
        raise SystemExit("ty is not installed: run `uv sync --group dev`.")
    return found


class Server:
    """A ty language server for one project, spoken to over its pipes."""

    def __init__(self, root: Path, source: str = "src") -> None:
        self.root = root.resolve()
        self.source = source
        self.last_id = 0

    def __enter__(self) -> Server:
        self.log = tempfile.TemporaryFile()
        self.process = subprocess.Popen(
            [ty_binary(), "server"],
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
        )
        # Read in a thread: the server stops reading when nobody takes what it
        # writes, and both sides would wait for the other.
        self.messages: queue.SimpleQueue[dict | None] = queue.SimpleQueue()
        threading.Thread(target=self.read, daemon=True).start()
        uri = self.root.as_uri()
        self.request(
            "initialize",
            {
                "processId": None,
                "rootUri": uri,
                "workspaceFolders": [{"uri": uri, "name": self.root.name}],
                "capabilities": {},
                "initializationOptions": {
                    "configuration": {
                        "environment": {
                            # src/ has an __init__.py, so ty does not take it
                            # for a source root and would read the modules from
                            # wherever the environment installed them: another
                            # checkout, where nothing refers to these files.
                            "root": [f"./{self.source}"],
                            "python": sys.prefix,
                        }
                    }
                },
            },
        )
        self.send({"method": "initialized", "params": {}})
        return self

    def __exit__(self, *exc_info) -> None:
        self.process.kill()
        self.process.communicate()
        self.log.close()

    def send(self, message: dict) -> None:
        body = json.dumps({"jsonrpc": "2.0", **message}).encode()
        assert self.process.stdin
        self.process.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        self.process.stdin.flush()

    def read(self) -> None:
        """Queue what the server writes, then ``None`` once it stops."""
        assert self.process.stdout
        length = 0
        while header := self.process.stdout.readline():
            name, _, value = header.partition(b":")
            if name.lower() == b"content-length":
                length = int(value)
            elif header == b"\r\n":
                self.messages.put(json.loads(self.process.stdout.read(length)))
        self.messages.put(None)

    def next_message(self) -> dict:
        try:
            message = self.messages.get(timeout=PATIENCE)
        except queue.Empty:
            raise SystemExit(
                f"ty's language server did not answer in {PATIENCE} seconds."
            ) from None
        if message is None:
            self.log.seek(0)
            log = self.log.read().decode(errors="replace")
            raise SystemExit(f"ty's language server stopped:\n{log[-2000:]}")
        return message

    def start(self, method: str, params: dict) -> int:
        self.last_id += 1
        self.send({"id": self.last_id, "method": method, "params": params})
        return self.last_id

    def answer(self) -> tuple[int, dict]:
        """The next answer to a request, answering the server's own on the way."""
        while True:
            message = self.next_message()
            if "method" not in message:
                if "error" in message:
                    raise SystemExit(f"ty's language server: {message['error']}")
                return message["id"], message.get("result") or {}
            if "id" in message:
                self.send({"id": message["id"], "result": None})

    def request(self, method: str, params: dict) -> dict:
        self.start(method, params)
        return self.answer()[1]

    def locations(self, result: Iterable[dict]) -> Iterator[Location]:
        for item in result:
            path = Path(unquote(urlparse(item["uri"]).path))
            if path.is_relative_to(self.root):
                start = item["range"]["start"]
                yield Location(
                    path.relative_to(self.root).as_posix(),
                    start["line"] + 1,
                    start["character"],
                )

    def references(
        self, definitions: Iterable[Location], at_once: int = 8
    ) -> dict[Location, list[Location]]:
        """Where each definition is referred to, other than where it is defined.

        A definition is given by the position of its name.
        """
        definitions = list(definitions)
        # The files are opened before the first question: opening one cancels
        # the questions the server is working on.
        for path in sorted({d.path for d in definitions}):
            file = self.root / path
            document = {
                "uri": file.as_uri(),
                "languageId": "python",
                "version": 1,
                "text": file.read_text(),
            }
            self.send(
                {
                    "method": "textDocument/didOpen",
                    "params": {"textDocument": document},
                }
            )
        waiting = iter(definitions)
        asked: dict[int, Location] = {}
        found: dict[Location, list[Location]] = {}

        def ask() -> None:
            definition = next(waiting, None)
            if definition is None:
                return
            request = self.start(
                "textDocument/references",
                {
                    "textDocument": {"uri": (self.root / definition.path).as_uri()},
                    "position": {
                        "line": definition.line - 1,
                        "character": definition.column,
                    },
                    "context": {"includeDeclaration": False},
                },
            )
            asked[request] = definition

        for _ in range(at_once):
            ask()
        while asked:
            request, result = self.answer()
            found[asked.pop(request)] = list(self.locations(result))
            ask()
        return found


def find_references(
    root: Path, definitions: Iterable[Location]
) -> dict[Location, list[Location]]:
    with Server(root) as server:
        return server.references(definitions)
