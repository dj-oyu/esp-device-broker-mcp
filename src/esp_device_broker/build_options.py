"""Build presets and caller idf.py options: a fixed grammar, never a shell.

A registered project may list named presets (``[build_projects.<id>.builds.<name>]``,
the first is the default). A build request may instead name explicit options. Both
are the same token list and pass the same check: only ``-C <dir>`` and
``-D NAME=VALUE`` are accepted, every path stays inside the registered project
directory (or the receipt-verified source), and names that select tools, include
files, the SDK or the generated configuration are refused, because their values
could run a program or read build code from outside the project. The broker places
the options between its own ``-B``/``SDKCONFIG`` options and ``build``; it never adds
a subcommand, a port or anything else.
"""

import os
import re
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

MAX_ARGS = 16
MAX_DEFAULTS = 8
INVALID = "build_args_invalid"
NOT_FOUND = "build_args_path_not_found"
UNKNOWN_PRESET = "build_preset_unknown"
PRESET_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,32}")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_VALUE = re.compile(r"[A-Za-z0-9_.,:+=@ -]{0,128}")
_SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,64}")
DEFAULTS_NAME = "SDKCONFIG_DEFAULTS"
# Tool, toolchain, include-file, SDK and generated-configuration selections.
_REFUSED_PREFIXES = (
    "CMAKE_",
    "IDF_",
    "ESP_",
    "CCACHE",
    "PYTHON",
    "SDKCONFIG",
    "COMPONENT",
    "EXTRA_COMPONENT",
    "TOOLCHAIN",
    "PROJECT_",
)


def preset_ok(value: Any) -> bool:
    return type(value) is str and PRESET_PATTERN.fullmatch(value) is not None


def _relative(value: str) -> tuple[str, ...]:
    parts = tuple(value.split("/"))
    if not 1 <= len(parts) <= 16 or any(
        _SEGMENT.fullmatch(part) is None or part in (".", "..") for part in parts
    ):
        raise ValueError(INVALID)
    return parts


def parse(args: Any) -> dict[str, Any]:
    """Syntax only; no filesystem access. Raises ValueError(INVALID)."""
    if not isinstance(args, (list, tuple)) or len(args) > MAX_ARGS:
        raise ValueError(INVALID)
    if any(type(token) is not str for token in args):
        raise ValueError(INVALID)
    project_path: tuple[str, ...] | None = None
    defaults: list[tuple[str, ...]] | None = None
    defines: dict[str, str] = {}
    index = 0
    while index < len(args):
        option = args[index]
        if option not in ("-C", "-D") or index + 1 >= len(args):
            raise ValueError(INVALID)
        value = args[index + 1]
        index += 2
        if option == "-C":
            if project_path is not None:
                raise ValueError(INVALID)
            project_path = _relative(value)
            continue
        name, separator, text = value.partition("=")
        if not separator or _NAME.fullmatch(name) is None:
            raise ValueError(INVALID)
        upper = name.upper()
        if upper == DEFAULTS_NAME:
            if defaults is not None:
                raise ValueError(INVALID)
            files = text.split(";")
            if not 1 <= len(files) <= MAX_DEFAULTS:
                raise ValueError(INVALID)
            defaults = [_relative(item) for item in files]
            continue
        if upper.startswith(_REFUSED_PREFIXES) or upper in {key.upper() for key in defines}:
            raise ValueError(INVALID)
        if _VALUE.fullmatch(text) is None:
            raise ValueError(INVALID)
        defines[name] = text
    return {"project_path": project_path, "defaults": defaults, "defines": defines}


def select(
    builds: Mapping[str, Any], preset: str | None, args: Sequence[str] | None
) -> tuple[str | None, list[str]]:
    """The preset name (None for explicit options) and the option tokens."""
    if preset is not None and args is not None:
        raise ValueError(INVALID)
    if args is not None:
        chosen = list(args)
        parse(chosen)
        return None, chosen
    if preset is not None:
        if preset not in builds:
            raise ValueError(UNKNOWN_PRESET)
        return preset, list(builds[preset].args)
    if builds:
        name = next(iter(builds))
        return name, list(builds[name].args)
    return None, []


def _no_link(path: Path) -> os.stat_result:
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    ):
        raise ValueError(NOT_FOUND)
    return info


def _inside(root: Path, parts: tuple[str, ...], *, directory: bool) -> Path:
    path = root
    try:
        for index, part in enumerate(parts):
            path = path / part
            info = _no_link(path)
            last = index == len(parts) - 1
            if not last or directory:
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError(NOT_FOUND)
            elif not stat.S_ISREG(info.st_mode):
                raise ValueError(NOT_FOUND)
    except OSError:
        raise ValueError(NOT_FOUND) from None
    return path


def resolve(root: Path, args: Sequence[str]) -> tuple[Path, list[str]]:
    """Check every named path inside ``root``; return the IDF project directory
    and the option tokens with absolute, link-free paths for execution."""
    parsed = parse(list(args))
    source = root
    if parsed["project_path"] is not None:
        source = _inside(root, parsed["project_path"], directory=True)
    tokens: list[str] = []
    if parsed["project_path"] is not None:
        tokens += ["-C", str(source)]
    if parsed["defaults"] is not None:
        # IDF resolves relative defaults against the project directory.
        files = [_inside(source, parts, directory=False) for parts in parsed["defaults"]]
        tokens += ["-D", DEFAULTS_NAME + "=" + ";".join(path.as_posix() for path in files)]
    for name, value in parsed["defines"].items():
        tokens += ["-D", f"{name}={value}"]
    return source, tokens


def plan_keys(builds: Mapping[str, Any], preset: str | None, options: list[str]) -> dict[str, Any]:
    """Plan keys for the selected options; none for a project without presets
    built without options, so such plans keep their earlier shape.

    An explicit empty option list on a project with presets is recorded as
    ``build_args: []``: re-preparing it must not fall back to the default preset.
    """
    if options:
        return {"build_args": options, **({"build_preset": preset} if preset is not None else {})}
    return {"build_args": []} if builds else {}


def plan_kwargs(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Keyword arguments that re-prepare a stored build plan with the same options."""
    validate_plan(plan)
    if "build_preset" in plan:
        return {"build_preset": plan["build_preset"]}
    if "build_args" in plan:
        return {"build_args": list(plan["build_args"])}
    return {}


def request_kwargs(request: Any) -> dict[str, Any]:
    """The options a prepare request names, as keywords (none when it names none)."""
    return {
        name: getattr(request, name)
        for name in ("build_preset", "build_args")
        if getattr(request, name, None) is not None
    }


def validate_plan(plan: Mapping[str, Any]) -> list[str]:
    """Syntax of stored plan keys; returns the option tokens ([] when absent)."""
    if "build_preset" in plan and (not preset_ok(plan["build_preset"]) or "build_args" not in plan):
        raise ValueError(INVALID)
    if "build_args" not in plan:
        return []
    args = plan["build_args"]
    parse(args)
    if "build_preset" in plan and not args:
        raise ValueError(INVALID)
    return list(args)
