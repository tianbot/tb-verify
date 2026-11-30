"""Package the tb-verify binary and product plugins and write their archive checksum."""

import argparse
import hashlib
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ("linux-amd64", "linux-arm64", "windows-amd64", "darwin-amd64", "darwin-arm64")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=TARGETS)
    parser.add_argument("version", help="release tag or build commit name")
    args = parser.parse_args()

    dist = ROOT / "dist"
    windows = args.target.startswith("windows-")
    suffix = ".exe" if windows else ""
    if not args.version.isascii() or not args.version.replace(".", "").replace("-", "").isalnum():
        parser.error("version must contain only ASCII letters, digits, dots and hyphens")
    binary = dist / "release-bin" / args.target / f"tb-verify{suffix}"
    if not binary.is_file():
        parser.error(f"missing build output: {binary}")
    plugins = ROOT / "product-plugins"
    plugin_files = [path for path in sorted(plugins.rglob("*")) if path.is_file()]
    if not plugin_files:
        parser.error(f"missing product plugins: {plugins}")
    entries = [(binary, binary.name)] + [
        (path, path.relative_to(ROOT).as_posix()) for path in plugin_files
    ]

    output = dist / "release"
    output.mkdir(parents=True, exist_ok=True)
    extension = ".zip" if windows else ".tar.gz"
    archive = output / f"tb-verify-{args.version}-{args.target}{extension}"
    if windows:
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as package:
            for path, name in entries:
                package.write(path, arcname=name)
    else:
        with tarfile.open(archive, "w:gz") as package:
            for path, name in entries:
                package.add(path, arcname=name)

    with archive.open("rb") as payload:
        digest = hashlib.file_digest(payload, "sha256").hexdigest()
    archive.with_name(f"{archive.name}.sha256").write_text(
        f"{digest}  {archive.name}\n", encoding="ascii", newline="\n"
    )
    print(archive)


if __name__ == "__main__":
    main()
