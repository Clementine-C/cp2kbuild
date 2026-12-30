"""Keep the NEB image files next to the input file that references them.

A ``RUN_TYPE BAND`` job is not one file: the input points at a list of
``&REPLICA`` coordinates.  When the input is saved somewhere else (or the IDPP
images were written next to the reactant) the folder that gets copied to the
cluster has to contain those images too, otherwise every replica is missing.
These helpers copy the existing image files into the input's directory and
report what they could not do - the input then references whatever is really
there.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class CopyResult:
    """What :func:`copy_replicas` did.

    ``paths`` has one entry per input file, in the same order: the path that
    should go into the ``&REPLICA`` block (the copy in the target directory,
    or the original string when nothing was copied).
    """

    paths: list[str] = field(default_factory=list)
    #: destination files actually written
    copied: list[str] = field(default_factory=list)
    #: destinations that exist with different content (never overwritten here)
    conflicts: list[str] = field(default_factory=list)
    #: input files that do not exist (kept as given, nothing created)
    missing: list[str] = field(default_factory=list)


def _same_bytes(first: Path, second: Path) -> bool:
    try:
        if first.stat().st_size != second.stat().st_size:
            return False
        return first.read_bytes() == second.read_bytes()
    except OSError:
        return False


def _is_same_file(first: Path, second: Path) -> bool:
    try:
        return first.resolve() == second.resolve()
    except OSError:
        return False


def find_replica_conflicts(files: list[str], target_dir: str | Path) -> list[str]:
    """Destinations in ``target_dir`` that exist with *different* content.

    The caller asks the user before those are overwritten; without a conflict
    :func:`copy_replicas` can be called straight away.
    """
    target = Path(target_dir)
    found: list[str] = []
    for item in files:
        source = Path(item)
        if not source.is_file():
            continue
        destination = target / source.name
        if _is_same_file(destination, source):
            continue
        if destination.exists() and not _same_bytes(source, destination):
            text = str(destination)
            if text not in found:
                found.append(text)
    return found


def copy_replicas(files: list[str], target_dir: str | Path, *,
                  overwrite: bool = False) -> CopyResult:
    """Copy every existing image file into ``target_dir``.

    * a file already in ``target_dir`` (the same file) stays where it is and
      its path is kept as the user wrote it;
    * a destination with identical bytes is reused;
    * a destination with different bytes is overwritten only with
      ``overwrite=True``, otherwise it is reported in ``conflicts`` and the
      original path is kept;
    * two input files with the same base name but different content are both
      kept - the later one is copied as ``<stem>-2<suffix>``, and so on;
    * missing input files are reported and never created.
    """
    target = Path(target_dir)
    result = CopyResult()
    # destination name -> resolved source it holds
    claimed: dict[str, str] = {}
    for item in files:
        source = Path(item)
        if not source.is_file():
            result.missing.append(item)
            result.paths.append(item)
            continue
        name = source.name
        destination = target / name
        if name in claimed and claimed[name] != str(source.resolve()):
            if _same_bytes(source, Path(claimed[name])):
                result.paths.append(str(destination))
                continue
            number = 2
            while True:
                candidate = f"{source.stem}-{number}{source.suffix}"
                if candidate not in claimed:
                    name = candidate
                    destination = target / name
                    break
                number += 1
        if _is_same_file(destination, source):
            claimed[name] = str(source.resolve())
            result.paths.append(item)
            continue
        if destination.exists():
            if _same_bytes(source, destination):
                claimed[name] = str(source.resolve())
                result.paths.append(str(destination))
                continue
            if not overwrite:
                result.conflicts.append(str(destination))
                result.paths.append(item)
                continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        claimed[name] = str(source.resolve())
        result.copied.append(str(destination))
        result.paths.append(str(destination))
    return result
