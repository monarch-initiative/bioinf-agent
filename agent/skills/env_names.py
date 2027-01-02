"""The name of a frozen environment.

A name the caller gives is the environment's name. One that is left out is made from the
tools the environment is for: each tool's name in lower case, in sorted order, joined by
`_` (`bwa_samtools`), with no version in it.

A name holds ONE install, and no install is written over another. When the plain name is
another install's, one tool asked for at a version takes `<name>_<version>`
(`samtools_1.21`), and anything else the next of `_v2`, `_v3`, … A name the caller gives
that another install holds is refused, with the name this install would be given.

A made name longer than `NAME_LIMIT` is not cut here: what a short name should say is the
caller's to judge, so the refusal asks for one.
"""
from __future__ import annotations

import re
from typing import Callable, Iterator, Optional, Sequence, Union

from agent.skills.freeze import name_holders
from agent.skills.outcomes import refused

#: The longest name that is made from the tools. A name the caller gives may be longer.
NAME_LIMIT = 25

_NOT_IN_A_NAME = re.compile(r"[^a-z0-9._-]+")
_SEPARATORS = re.compile(r"[._-]{2,}")


def _part(text) -> str:
    """`text` as it stands inside a name: lower case, each run of what a file name cannot
    hold as one `_`, no two separators in a row and none at either end. A name made of
    such parts is also one an image can be tagged with."""
    part = _NOT_IN_A_NAME.sub("_", str(text or "").strip().lower())
    return _SEPARATORS.sub("_", part).strip("._-")


def candidates(tools: Sequence[tuple[str, Optional[str]]]) -> Iterator[str]:
    """The names an environment for `tools` [(name, version or None)] may take, in the order
    they are tried. Nothing, when no tool has a name.

    A version goes into a name only when it is one: a spec that carries a comparison
    (`samtools>=1.2`) asks for a range, and its number would read as a pin."""
    parts = sorted({part for part in (_part(name) for name, _version in tools) if part})
    if not parts:
        return
    stem = "_".join(parts)
    yield stem
    if len(tools) == 1:
        name, version = tools[0]
        pin = _part(version)
        if pin and pin == str(version).strip().lower() and parts[0] == str(name).strip().lower():
            stem = f"{stem}_{pin}"
            yield stem
    n = 2
    while True:
        yield f"{stem}_v{n}"
        n += 1


def taken(name: str, held_by: Sequence[str], free_name: str = "", arg: str = "name") -> dict:
    """The refusal for a name that another install holds. `free_name` is the name this
    install is given when `arg` is left out, "" when that is not known."""
    remedy = (f"leave `{arg}` out and this environment is named {free_name!r}, or give a name no environment has"
              if free_name else f"leave `{arg}` out for a name made from the tools, or give a name no environment has")
    return refused("freeze.name_taken", success=False, stage="name", name=name,
                   held_by=list(held_by), free_name=free_name,
                   error=(f"the name {name!r} is the environment of another install ({', '.join(held_by)}). "
                          f"A name holds one install, and nothing is written over it."),
                   remedy=remedy)


def resolve(given: str, tools: Sequence[tuple[str, Optional[str]]],
            key: Union[str, Callable[[str], str]], cache, *, arg: str = "name",
            same: Optional[Callable[[dict], bool]] = None) -> tuple[str, Optional[dict]]:
    """The name a freeze goes under, or the refusal that stops it before any work:
    `(name, None)` or `("", refusal)`.

    `given` is the name the caller typed, "" for none. `tools` is what the environment is
    for. `key` is the install's request key, or a function of the name where the key is
    made from it (an image built here is tagged with its name). `arg` is the argument a
    name is passed as, for the refusal's words. `same(record)` says whether the record
    already under `key` is this install; left out, it is.

    An install that is frozen already keeps its name: a freeze of it with no name goes
    under that name again, and one that names another is refused."""
    records = {k: r for k, r in cache.all().items() if isinstance(r, dict)}
    key_of = key if callable(key) else (lambda _name: key)
    is_this_install = same or (lambda _record: True)

    def held(name: str) -> list[str]:
        """The request keys of the other installs under `name`: those of other keys, and
        the one under this install's own key when that record is not this install."""
        own_key = key_of(name)
        keys = name_holders(records, name, own_key)
        own = records.get(own_key)
        if own is not None and str(own.get("name") or "").lower() == name.lower() and not is_this_install(own):
            keys = sorted([*keys, own_key])
        return keys

    def made() -> tuple[str, str]:
        """(the free name the tools give, "") or ("", that name when it is too long)."""
        for name in candidates(tools):
            if not held(name):
                return (name, "") if len(name) <= NAME_LIMIT else ("", name)
        return "", ""

    frozen_as = ""
    if not callable(key):
        own = records.get(key)
        if own is not None and is_this_install(own):
            frozen_as = str(own.get("name") or "")

    if given:
        if frozen_as and frozen_as != given:
            return "", refused(
                "freeze.frozen_under_another_name", success=False, stage="name",
                name=given, frozen_as=frozen_as,
                error=(f"this install is already frozen as {frozen_as!r} and cannot also be {given!r}: "
                       f"an install has one name, and its record is kept under it"),
                remedy=f"freeze it as {frozen_as!r}, or leave `{arg}` out")
        held_by = held(given)
        if held_by:
            return "", taken(given, held_by, made()[0], arg)
        return given, None

    if frozen_as and not held(frozen_as):
        return frozen_as, None
    name, too_long = made()
    if name:
        return name, None
    if too_long:
        error = (f"the name made from the tools, {too_long!r}, is {len(too_long)} characters; "
                 f"a made name holds at most {NAME_LIMIT}")
        remedy = f"give `{arg}` a short name (at most {NAME_LIMIT} characters) that says what the environment is for"
    else:
        error = "no name can be made for this environment: `tools` names no tool"
        remedy = f"name the tools the environment is for in `tools`, or give `{arg}` a name"
    return "", refused("freeze.name_needed", success=False, stage="name",
                       made_name=too_long, limit=NAME_LIMIT, error=error, remedy=remedy)
