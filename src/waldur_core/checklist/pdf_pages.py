"""Count the pages of a PDF read from stdin, as a script of its own.

``models.count_pdf_pages`` runs this file in a child process (``python -I``),
never imports it: a small crafted PDF can keep a parser busy for minutes or
fill memory, and pypdf logs a warning for each broken object of it. Here the
process limits its own CPU time and memory before reading anything, and its
output is a single line: the number of pages, ``locked`` for a PDF that needs
a password to open, or ``unreadable``.

Usage: ``pdf_pages.py <cpu seconds> <memory bytes> <max stream bytes>``
"""

import io
import logging
import resource
import sys
from typing import Any

from pypdf import PdfReader, apply_configuration


def limits(max_stream_bytes: int) -> dict[str, Any]:
    """pypdf's limits on the work of reading a PDF, each at most
    ``max_stream_bytes`` for a stream decoded by any filter, and four times
    that for all the decoding of one file: a few kilobytes of a compressed
    stream can expand to gigabytes, whichever filter it names."""
    return {
        "maximum_declared_stream_length": max_stream_bytes,
        "array_based_stream_maximum_output_length": max_stream_bytes,
        "jbig2_maximum_output_length": max_stream_bytes,
        "lzw_maximum_output_length": max_stream_bytes,
        "run_length_maximum_output_length": max_stream_bytes,
        "zlib_maximum_output_length": max_stream_bytes,
        "brotli_maximum_output_length": max_stream_bytes,
        "image_maximum_buffer_size": max_stream_bytes,
        "stream_decoding_work_maximum_length": 4 * max_stream_bytes,
    }


def main(cpu_seconds: int, memory_bytes: int, max_stream_bytes: int) -> str:
    logging.disable(logging.CRITICAL)
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    try:
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    except (ValueError, OSError):
        pass  # not every OS limits address space; the CPU limit still holds
    content = sys.stdin.buffer.read()
    try:
        with apply_configuration(**limits(max_stream_bytes)):
            reader = PdfReader(io.BytesIO(content))
            # A PDF encrypted only against editing opens with an empty password.
            if reader.is_encrypted and not reader.decrypt(""):
                return "locked"
            return str(len(reader.pages))
    except Exception:
        return "unreadable"


if __name__ == "__main__":
    print(main(*(int(arg) for arg in sys.argv[1:4])))
