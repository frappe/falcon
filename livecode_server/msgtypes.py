"""Message types for livecode.
"""
from pathlib import Path

class InvalidFilename(ValueError):
    """A filename that is not a plain name inside the run directory."""

def check_filename(filename):
    if not isinstance(filename, str) or filename in ("", "..") or "\0" in filename or Path(filename).name != filename:
        raise InvalidFilename(f"invalid filename: {filename!r}")

class ExecMessage:
    """Message for executing code.
    """
    def __init__(self, data):
        self.runtime = data['runtime']
        self.code = data['code']
        self.code_filename = data.get('code_filename')
        self.files = data.get('files') or []
        self.env = data.get('env') or {}
        self.command = data.get('command')

        if self.code_filename:
            check_filename(self.code_filename)
        for f in self.files:
            check_filename(f['filename'])
