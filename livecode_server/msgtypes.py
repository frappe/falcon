"""Message types for livecode.
"""
from pathlib import Path

from . import config


# Bytes a file system allows.
MAX_FILENAME = 255

# Files of a request besides its code. Writing very many of them stops the server for everyone.
MAX_FILES = 100


class InvalidMessage(ValueError):
    """A request that can not be run, with the reason to give to its sender."""


class ExecMessage:
    """Message for executing code.
    """
    def __init__(self, data):
        if not isinstance(data, dict):
            raise InvalidMessage("the message must be an object")

        self.runtime = data.get('runtime')
        self.code = data.get('code')
        self.code_filename = data.get('code_filename')
        self.files = data.get('files') or []
        self.env = data.get('env') or {}
        # replaces what the image runs
        self.command = data.get('command')
        # passed to what the image runs
        self.args = data.get('args') or []
        self.validate()

    def validate(self):
        if not isinstance(self.runtime, str) or not config.has_runtime(self.runtime):
            raise InvalidMessage(f"unknown runtime: {self.runtime!r}")
        if self.code is not None:
            check_text("code", self.code)
        if self.code_filename:
            check_filename(self.code_filename)
        if self.command and not is_list_of(self.command, str):
            raise InvalidMessage("command must be a list of strings")
        if not is_list_of(self.args, str):
            raise InvalidMessage("args must be a list of strings")
        if not isinstance(self.env, dict):
            raise InvalidMessage("env must be an object")
        if "" in self.env:
            raise InvalidMessage("a name in env is empty")
        if any("\0" in str(text) for text in [*(self.command or []), *self.args, *self.env, *self.env.values()]):
            raise InvalidMessage("command, args and env can not contain a null character")
        if not is_list_of(self.files, dict):
            raise InvalidMessage("files must be a list of objects")
        if len(self.files) > MAX_FILES:
            raise InvalidMessage(f"at most {MAX_FILES} files are allowed")
        for f in self.files:
            check_filename(f.get('filename'))
            check_text("contents of a file", f.get('contents'))


def is_list_of(value, item_type):
    return isinstance(value, list) and all(isinstance(item, item_type) for item in value)


def check_text(name, value):
    if not isinstance(value, str):
        raise InvalidMessage(f"{name} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidMessage(f"{name} must be valid unicode") from None


def check_filename(filename):
    """Only a plain name is allowed, so that the file stays inside the run directory."""
    check_text("filename", filename)
    if filename in ("", "..") or "\0" in filename or Path(filename).name != filename \
            or len(filename.encode()) > MAX_FILENAME:
        raise InvalidMessage(f"invalid filename: {filename!r}")
