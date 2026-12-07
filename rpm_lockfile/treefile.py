"""
Find out which packages should be resolved for an rpm-ostree treefile.

Only the keys that affect dependency resolution are processed. They follow the
semantics of rpm-ostree: https://coreos.github.io/rpm-ostree/treefile/
"""

from __future__ import annotations

import operator
import os
import re
from dataclasses import dataclass, field

import yaml

# These variables are always defined automatically, and treefiles can not set
# them in the `variables` section.
RESERVED_VARIABLES = ("basearch", "releasever")

# Same syntax as accepted by rpm-ostree: `<var> <op> <value>`, where value is
# a boolean, a non-negative integer or a string in double quotes.
CONDITION_RE = re.compile(
    r"""
    ^\s*
    (?P<var>[A-Za-z0-9_]+)
    \s*
    (?P<op>\S+)
    \s*
    (?:(?P<true>true)|(?P<false>false)|(?P<number>[0-9]+)|"(?P<string>.*)")
    \s*$
    """,
    re.VERBOSE,
)

OPERATORS = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


@dataclass
class Treefile:
    """Content of a treefile, including everything it includes, that is
    relevant for resolving the transaction.
    """

    packages: set[str] = field(default_factory=set)
    # Names of packages that must not be installed, not even as dependencies.
    exclude_packages: set[str] = field(default_factory=set)
    # Whether to install weak dependencies. None if no treefile sets it.
    recommends: bool | None = None

    def merge(self, other: Treefile):
        """Merge an included treefile into this one. Lists are concatenated,
        but a value set in this treefile takes precedence over the included
        one.
        """
        self.packages |= other.packages
        self.exclude_packages |= other.exclude_packages
        if self.recommends is None:
            self.recommends = other.recommends


def load(path, basearch) -> Treefile:
    """Read the treefile at the given path, together with all files it
    includes for the given base architecture.
    """
    return _load(path, basearch, {}, [])


def _load(path, basearch, variables, including):
    """Read a treefile and the files it includes. The `including` list holds
    the treefiles that include this one, directly or indirectly, and is used
    to detect include loops.
    """
    real_paths = [os.path.realpath(p) for p in including]
    real_path = os.path.realpath(path)
    if real_path in real_paths:
        loop = including[real_paths.index(real_path) :] + [path]
        raise RuntimeError("Include loop detected: " + " -> ".join(map(str, loop)))

    with open(path) as f:
        data = yaml.safe_load(f) or {}

    _add_variables(path, data, basearch, variables)

    result = _read_content(data, basearch)

    includes = _as_list(data.get("include", []))
    includes.extend(_as_list(data.get("arch-include", {}).get(basearch, [])))
    for conditional in _conditional_includes(path, data):
        if not _conditions_hold(path, conditional["if"], variables):
            continue
        if isinstance(conditional["include"], dict):
            # The treefile to include is inlined.
            result.merge(_read_content(conditional["include"], basearch))
        else:
            includes.extend(_as_list(conditional["include"]))

    for include in includes:
        result.merge(
            _load(
                os.path.join(os.path.dirname(path), include),
                basearch,
                variables,
                including + [path],
            )
        )

    return result


def _as_list(value):
    """Normalize an include value, which is a string or a list of strings."""
    return [value] if isinstance(value, str) else list(value)


def _add_variables(path, data, basearch, variables):
    """Add variables defined by the treefile. A variable that is already
    defined, by a treefile that includes this one or that was processed
    earlier, is not overwritten.
    """
    new_variables = dict(data.get("variables") or {})
    for name in RESERVED_VARIABLES:
        if name in new_variables:
            raise RuntimeError(f"{path}: can not define reserved variable '{name}'")
    new_variables["basearch"] = basearch
    if "releasever" in data:
        new_variables["releasever"] = data["releasever"]
    for name, value in new_variables.items():
        variables.setdefault(name, value)


def _conditional_includes(path, data):
    """Get the conditional includes from a treefile, checking that each of
    them has a condition and something to include.
    """
    conditionals = data.get("conditional-include", [])
    if not isinstance(conditionals, list):
        raise RuntimeError(f"{path}: conditional-include must be a list")  # noqa: TRY004 - treefile errors are RuntimeError
    for conditional in conditionals:
        if not (
            isinstance(conditional, dict)
            and "if" in conditional
            and "include" in conditional
        ):
            raise RuntimeError(
                f"{path}: conditional-include entry must be a mapping with 'if' "
                f"and 'include' keys: {conditional!r}"
            )
    return conditionals


def _conditions_hold(path, conditions, variables):
    """Check if all conditions of a conditional include are met."""
    if not isinstance(conditions, list):
        conditions = [conditions]
    # Evaluate every condition, so that a mistake in any of them is reported
    # even if an earlier one is not met.
    results = [_evaluate(path, c, variables) for c in conditions]
    return all(results)


def _evaluate(path, condition, variables):
    m = CONDITION_RE.match(condition) if isinstance(condition, str) else None
    if not m:
        raise RuntimeError(f"{path}: invalid condition: {condition!r}")

    name = m.group("var")
    op = m.group("op")
    if op not in OPERATORS:
        raise RuntimeError(
            f"{path}: invalid operator {op!r} in condition {condition!r}, "
            f"expected one of {', '.join(OPERATORS)}"
        )

    if m.group("true"):
        expected = True
    elif m.group("false"):
        expected = False
    elif m.group("number") is not None:
        expected = int(m.group("number"))
    else:
        expected = m.group("string")

    if name not in variables:
        raise RuntimeError(
            f"{path}: undefined variable '{name}' in condition {condition!r}"
        )
    value = variables[name]
    # Booleans are integers in Python, so isinstance() is not strict enough.
    if type(value) is not type(expected):
        raise RuntimeError(
            f"{path}: variable '{name}' with value {value!r} can not be compared "
            f"to {expected!r} in condition {condition!r}"
        )
    if op not in ("==", "!=") and type(value) is not int:
        raise RuntimeError(
            f"{path}: operator {op!r} can only compare numbers in condition "
            f"{condition!r}"
        )
    return OPERATORS[op](value, expected)


def _read_content(data, basearch):
    """Read the relevant keys from a single treefile, ignoring includes."""
    result = Treefile(recommends=data.get("recommends"))

    for key in ("packages", f"packages-{basearch}"):
        for entry in data.get(key, []):
            result.packages.update(split_packages(entry))

    for entry in data.get("repo-packages", []):
        # The repo should not be needed, as the packages should be present
        # in only one place.
        for e in entry.get("packages", []):
            result.packages.update(split_packages(e))

    result.exclude_packages.update(data.get("exclude-packages", []))

    return result


def split_packages(entry):
    """Split an entry from a list of packages on whitespace. Text enclosed in
    single quotes is kept together, so that a package can be requested with
    a version, e.g. "'podman >= 4.1'".
    """
    parts = entry.split("'")
    if len(parts) % 2 == 0:
        raise RuntimeError(f"Missing terminating quote in package list: {entry}")
    packages = []
    for i, part in enumerate(parts):
        if i % 2:
            # Odd parts are the ones that were enclosed in quotes.
            packages.append(part)
        else:
            packages.extend(part.split())
    return packages
