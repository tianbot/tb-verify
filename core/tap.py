"""Private remote capture sessions shared by the runner and capture CLI."""

import base64
import binascii
import posixpath
import uuid
from dataclasses import dataclass

from .ssh import SSHError, shquote

RAW_NAMES = ("from_mcu.raw", "to_mcu.raw")


@dataclass(frozen=True)
class TapSession:
    directory: str
    token: str

    @classmethod
    def create(cls, remote, root):
        root = posixpath.normpath(root)
        token = uuid.uuid4().hex
        directory = posixpath.join(root, "tb-verify-" + token)
        session = cls(directory, token)
        root_arg = shquote(root)
        result = remote.run(
            f"umask 077; mkdir -p -- {root_arg} && "
            f"test ! -L {root_arg} && mkdir -- {shquote(directory)} && "
            f"printf %s {shquote(token)} > {shquote(session.path('.owner'))}",
            record=False,
        )
        if not result.ok:
            raise SSHError("Could not create a private TAP session")
        return session

    def path(self, name):
        return posixpath.join(self.directory, name)

    def guard(self):
        directory = shquote(self.directory)
        marker = shquote(self.path(".owner"))
        return (
            f'test -d {directory} && test ! -L {directory} && '
            f'test -O {directory} && test -f {marker} && test ! -L {marker} && '
            f'test "$(cat -- {marker})" = {shquote(self.token)}'
        )

    def cleanup(self, remote, *extra_names):
        paths = " ".join(shquote(self.path(name)) for name in (*RAW_NAMES, *extra_names, ".owner"))
        return remote.run(
            f"{self.guard()} && rm -f -- {paths} && rmdir -- {shquote(self.directory)}",
            record=False,
        ).ok

    def fetch(self, remote, name, limit):
        path = shquote(self.path(name))
        pipeline = shquote(f"head -c {limit} -- {path} | base64 -w0")
        result = remote.run(
            f"{self.guard()} || exit 1; "
            f"if [ -L {path} ]; then exit 1; "
            f"elif [ ! -e {path} ]; then echo missing; "
            f"elif [ ! -f {path} ] || [ ! -O {path} ]; then exit 1; "
            f"elif [ ! -s {path} ]; then echo empty; "
            f"else bash -o pipefail -c {pipeline}; fi",
            timeout=60, record=False,
        )
        if not result.ok:
            return b"", "error"
        text = result.stdout.strip()
        if text in ("missing", "empty"):
            return b"", text
        try:
            data = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError):
            return b"", "error"
        return (data, "ok") if data else (b"", "error")
