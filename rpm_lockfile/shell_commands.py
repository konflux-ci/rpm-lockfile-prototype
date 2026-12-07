"""
Shell command parsing for RPM package extraction.

Provides bashlex-based AST walking to extract package names from
yum/dnf install, update, and reinstall commands in RUN bodies and
shell scripts.
Handles variable assignments, arch-conditional blocks, subshell
expansions, and bash-to-POSIX preprocessing.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from rpm_lockfile.vendor import bashlex

# Shell subshell expressions that evaluate to the current architecture
ARCH_SUBSHELL_KEYWORDS = (
    "$(arch)",
    "$(uname -m)",
    "$(uname -p)",
    "$(go env GOARCH)",
    "$(rpm --eval %{_arch})",
    "$(rpm --eval '%{_arch}')",
    "$(rpm --eval \"%{_arch}\")",
    "$(rpm --eval %_arch)",
    "$(rpm --eval '%_arch')",
    "$(rpm --eval \"%_arch\")",
)

# Shell variable names that hold the current architecture
ARCH_VAR_NAMES = ("HOSTTYPE", "ARCH", "GOARCH")

# All arch keywords: subshells + variables in both $VAR and ${VAR} forms
ARCH_KEYWORDS = ARCH_SUBSHELL_KEYWORDS + tuple(
    form for name in ARCH_VAR_NAMES for form in (f"${name}", f"${{{name}}}")
)


_ARCH_PATTERN = "|".join(re.escape(kw).replace(r"\ ", r"\s+") for kw in ARCH_KEYWORDS)
ARCH_VALUE_RE = re.compile(
    rf"(?:{_ARCH_PATTERN})"
    r"[\"']?\s*==?\s*[\"']?(\w+)[\"']?"
)


ARCH_NEQ_VALUE_RE = re.compile(
    rf"(?:{_ARCH_PATTERN})"
    r"""[\"']?\s*!=\s*[\"']?(\w+)[\"']?"""
)

_GO_TO_RPM_ARCH = {
    "amd64": "x86_64",
    "arm64": "aarch64",
}


_MAX_EXPANSION_DEPTH = 10

_RE_CONDITIONAL_SET = re.compile(r"\$\{(\w+):\+([^}]*)\}")  # ${VAR:+value}
_RE_CONDITIONAL_DEFAULT = re.compile(r"\$\{(\w+):-([^}]*)\}")  # ${VAR:-default}
_RE_BRACED_VAR = re.compile(r"\$\{(\w+)\}")  # ${VAR}
_RE_PLAIN_VAR = re.compile(r"\$(\w+)")  # $VAR


@dataclass
class RunCommandResult:
    """
    Aggregated result from analyzing RUN command bodies.
    """

    packages: list[str] = field(default_factory=list)
    arch_packages: dict[str, list[str]] = field(default_factory=dict)
    update_targets: list[str] = field(default_factory=list)
    has_update: bool = False
    reinstall_targets: list[str] = field(default_factory=list)
    arch_reinstall_targets: dict[str, list[str]] = field(default_factory=dict)
    builddep_packages: list[str] = field(default_factory=list)
    module_enable: list[str] = field(default_factory=list)
    module_disable: list[str] = field(default_factory=list)


@dataclass
class _WalkContext:
    """
    Mutable state accumulated during bashlex AST walking.
    """

    variables: dict[str, str] = field(default_factory=dict)
    known_arches: frozenset[str] = field(default_factory=frozenset)
    shell_vars: dict[str, str] = field(default_factory=dict)
    arch_shell_vars: dict[str, dict[str, str]] = field(default_factory=dict)
    packages: set[str] = field(default_factory=set)
    arch_packages: dict[str, set[str]] = field(default_factory=dict)
    update_targets: set[str] = field(default_factory=set)
    has_update: bool = False
    reinstall_targets: set[str] = field(default_factory=set)
    arch_reinstall_targets: dict[str, set[str]] = field(default_factory=dict)
    builddep_packages: set[str] = field(default_factory=set)
    module_enable: set[str] = field(default_factory=set)
    module_disable: set[str] = field(default_factory=set)
    command_str: str = ""


def resolve_bash_expansion(text: str, variables: dict[str, str]) -> str:
    """
    Resolve bash-style variable expansions in text.

    Supports ${VAR:+value}, ${VAR:-default}, ${VAR}, and $VAR.
    Unresolved variables are replaced with empty string.
    Iterates up to _MAX_EXPANSION_DEPTH times to handle nested references.

    Arg(s):
        text (str): Text containing variable references.
        variables (dict[str, str]): Variable name to value mapping.
    Return Value(s):
        str: Text with variables resolved.
    """
    for _ in range(_MAX_EXPANSION_DEPTH):
        prev = text
        text = _RE_CONDITIONAL_SET.sub(
            lambda m: m.group(2) if variables.get(m.group(1)) else "", text
        )
        text = _RE_CONDITIONAL_DEFAULT.sub(
            lambda m: variables.get(m.group(1)) or m.group(2), text
        )
        text = _RE_BRACED_VAR.sub(lambda m: variables.get(m.group(1), ""), text)
        text = _RE_PLAIN_VAR.sub(lambda m: variables.get(m.group(1), ""), text)
        if text == prev:
            break
    return text


def _has_arch_test(text: str) -> bool:
    """
    Return True if text contains a known architecture-testing expression.
    """
    return any(kw in text for kw in ARCH_KEYWORDS)


def _extract_arch_values(text: str) -> list[str]:
    """
    Extract architecture names from conditional expressions.
    """
    return ARCH_VALUE_RE.findall(text)


def _preprocess_for_bashlex(text: str) -> str:
    """
    Convert bash-specific syntax to POSIX equivalents for bashlex.

    bashlex doesn't support ``[[ ]]`` (bash test) or ``==`` inside
    test brackets. Convert to ``[ ]`` and ``=`` respectively.
    """
    text = text.replace("[[", "[").replace("]]", "]")
    text = re.sub(r"(\[\s+\S+\s+)==(\s+\S+\s+\])", r"\1=\2", text)
    return text


def _is_valid_package_token(token: str) -> bool:
    """
    Return True if token looks like a package name, file path provide,
    or glob pattern (e.g. golang-*1.23*).
    """
    if not token or token.startswith("-") or token.endswith("-"):
        return False
    if "$" in token:
        return False
    return token not in (">=", "<=", "==", ">", "<", "!=")


def _normalize_arch_names(arches: list[str]) -> list[str]:
    """
    Normalize Go-style arch names (amd64, arm64) to RPM names
    (x86_64, aarch64). Names already in RPM form pass through unchanged.
    """
    return [_GO_TO_RPM_ARCH.get(a, a) for a in arches]


def _extract_condition_arch(node, arch_var_names: set[str] | None = None) -> list[str]:
    """
    Extract architecture names from an if/elif condition node.

    Looks for patterns like ``[ $(arch) = x86_64 ]`` or
    ``[ $ARCH = aarch64 ]`` in the condition's command parts.
    Also handles variables that were assigned an architecture, e.g.
    ``architecture="$(uname -m)"`` followed by
    ``[ "$architecture" = x86_64 ]``.
    Handles ``||`` conditions by collecting arches from all branches.
    """
    if not hasattr(node, "parts"):
        return []
    arches: list[str] = []
    arch_var_names = arch_var_names or set()
    arch_var_re = None
    if arch_var_names:
        var_pattern = "|".join(re.escape(v) for v in arch_var_names)
        arch_var_re = re.compile(
            rf"[\"\']?\$(?:{var_pattern}|\{{{var_pattern}\}})[\"\']?\s*==?\s*[\"\']?(\w+)[\"\']?"
        )
    for part in node.parts:
        if hasattr(part, "parts"):
            words = [p.word for p in part.parts if hasattr(p, "word")]
            text = " ".join(words)
            if _has_arch_test(text):
                arches.extend(_normalize_arch_names(_extract_arch_values(text)))
            elif arch_var_re:
                arches.extend(_normalize_arch_names(arch_var_re.findall(text)))
    return arches


def _extract_list_arch_context(test_node, operator: str) -> list[str] | None:
    """
    Compute effective arch context from a ``[ test ] || cmd`` or
    ``[ test ] && cmd`` pattern.

    Handles:
        ``[ $(arch) != X ] || cmd`` -> [X] (double negation = only on X)
        ``[ $(arch) = X ] && cmd``  -> [X] (direct match = only on X)
        Other combos need full arch set -> returns None (unconditional).
    """
    if not hasattr(test_node, "parts"):
        return None
    words = [p.word for p in test_node.parts if hasattr(p, "word")]
    if not words or words[0] != "[":
        return None
    text = " ".join(words)
    if not _has_arch_test(text):
        return None

    neq_arches = ARCH_NEQ_VALUE_RE.findall(text)
    eq_arches = ARCH_VALUE_RE.findall(text)

    if neq_arches and operator == "||":
        return _normalize_arch_names(neq_arches)
    if eq_arches and operator == "&&":
        return _normalize_arch_names(eq_arches)

    logger = logging.getLogger(__name__)
    logger.debug(
        f"Unsupported arch-conditional pattern (needs full arch set): {text} {operator} cmd"
    )
    return None


def _walk_list_node(
    node,
    ctx: _WalkContext,
    arch_context: list[str] | None = None,
    in_conditional: bool = False,
):
    """
    Walk a list node, detecting ``[ test ] || cmd`` and
    ``[ test ] && cmd`` arch-conditional patterns.
    """
    parts = node.parts
    consumed: set[int] = set()

    for i, part in enumerate(parts):
        if part.kind != "command" or i in consumed:
            continue
        words = [p.word for p in part.parts if hasattr(p, "word")]
        if not words or words[0] != "[":
            continue
        if i + 2 >= len(parts):
            continue
        op_node = parts[i + 1]
        if not hasattr(op_node, "op") or op_node.op not in ("||", "&&"):
            continue
        arch_ctx = _extract_list_arch_context(part, op_node.op)
        if arch_ctx is None:
            continue
        consumed.add(i)
        consumed.add(i + 1)
        consumed.add(i + 2)
        _walk_nodes([parts[i + 2]], ctx, arch_ctx, in_conditional=False)

    remaining = [p for idx, p in enumerate(parts) if idx not in consumed]
    if remaining:
        _walk_nodes(remaining, ctx, arch_context, in_conditional)


def _walk_nodes(
    nodes: list,
    ctx: _WalkContext,
    arch_context: list[str] | None = None,
    in_conditional: bool = False,
):
    """
    Recursively walk bashlex AST nodes, extracting package names,
    variable assignments, and arch-conditional context.
    """
    for node in nodes:
        kind = node.kind

        if kind == "list":
            _walk_list_node(node, ctx, arch_context, in_conditional)

        elif kind == "compound":
            for child in node.list:
                if child.kind == "if":
                    _walk_if_node(child, ctx)
                elif child.kind == "for":
                    body_nodes = [
                        p
                        for p in child.parts
                        if hasattr(p, "kind") and p.kind in ("list", "command")
                    ]
                    _walk_nodes(body_nodes, ctx, arch_context, in_conditional)
                elif child.kind == "function":
                    body_nodes = [
                        p
                        for p in child.parts
                        if hasattr(p, "kind") and p.kind == "compound"
                    ]
                    for body in body_nodes:
                        _walk_nodes([body], ctx, arch_context, in_conditional)
                else:
                    _walk_nodes([child], ctx, arch_context, in_conditional)

        elif kind == "command":
            _process_command_node(node, ctx, arch_context, in_conditional)

        elif kind == "pipeline":
            cmd_nodes = [
                p for p in node.parts if hasattr(p, "kind") and p.kind == "command"
            ]
            for cmd_node in cmd_nodes:
                _process_command_node(cmd_node, ctx, arch_context, in_conditional)

        elif kind == "if":
            _walk_if_node(node, ctx)

        elif kind == "function":
            body_nodes = [
                p for p in node.parts if hasattr(p, "kind") and p.kind == "compound"
            ]
            for body in body_nodes:
                _walk_nodes([body], ctx, arch_context, in_conditional)


def _walk_if_node(node, ctx: _WalkContext):
    """
    Walk an IfNode, detecting arch conditionals in if/elif branches.
    Also walks condition nodes for commands (e.g. ``if ! yum install``).
    """
    parts = list(node.parts)
    i = 0
    while i < len(parts):
        part = parts[i]
        if not hasattr(part, "word"):
            i += 1
            continue
        word = part.word

        if word in ("if", "elif"):
            condition = parts[i + 1] if i + 1 < len(parts) else None
            body = None
            for j in range(i + 2, len(parts)):
                if hasattr(parts[j], "word") and parts[j].word in ("then",):
                    if j + 1 < len(parts):
                        body = parts[j + 1]
                    break

            arch_ctx = None
            if condition:
                arch_ctx = _extract_condition_arch(
                    condition, set(ctx.arch_shell_vars)
                ) or None
                _walk_nodes(
                    [condition], ctx, arch_ctx, in_conditional=not bool(arch_ctx)
                )

            if body:
                _walk_nodes([body], ctx, arch_ctx, in_conditional=not bool(arch_ctx))

        elif word == "else" and i + 1 < len(parts) and hasattr(parts[i + 1], "kind"):
            _walk_nodes([parts[i + 1]], ctx, None, in_conditional=True)

        i += 1


def _process_assignments(
    assignments: list,
    ctx: _WalkContext,
    arch_context: list[str] | None,
    in_conditional: bool,
):
    """
    Process shell variable assignments from a CommandNode.
    """
    for assign in assignments:
        raw = assign.word
        eq_idx = raw.index("=")
        var_name = raw[:eq_idx]
        var_value = raw[eq_idx + 1 :]

        has_cmdsub = any(
            hasattr(p, "kind") and p.kind == "commandsubstitution"
            for p in (assign.parts if hasattr(assign, "parts") and assign.parts else [])
        )

        if has_cmdsub:
            extracted = _extract_subshell_packages(var_value)
            if extracted:
                target_arches = _extract_subshell_arch_condition(
                    var_value, ctx.known_arches
                )
                if target_arches:
                    per_arch = ctx.arch_shell_vars.setdefault(var_name, {})
                    for arch in target_arches:
                        if arch in per_arch:
                            per_arch[arch] = f"{per_arch[arch]} {extracted}"
                        else:
                            per_arch[arch] = extracted
                else:
                    ctx.shell_vars[var_name] = extracted
            elif _has_arch_test(var_value) and ctx.known_arches:
                # The variable holds the current architecture, e.g.
                # architecture="$(uname -m)". Track it per architecture so
                # conditions like [ "$architecture" = x86_64 ] can be
                # recognized as arch-conditional.
                per_arch = ctx.arch_shell_vars.setdefault(var_name, {})
                for arch in ctx.known_arches:
                    per_arch.setdefault(arch, arch)
        elif arch_context:
            per_arch = ctx.arch_shell_vars.setdefault(var_name, {})
            for arch in arch_context:
                if arch in per_arch:
                    per_arch[arch] = f"{per_arch[arch]} {var_value}"
                else:
                    per_arch[arch] = var_value
        else:
            all_vars = {**ctx.variables, **ctx.shell_vars}
            resolved = resolve_bash_expansion(var_value, all_vars)
            if var_name in ctx.shell_vars and in_conditional:
                ctx.shell_vars[var_name] = f"{ctx.shell_vars[var_name]} {resolved}"
            else:
                ctx.shell_vars[var_name] = resolved


def _first_non_flag_subcommand(
    word_values: list[str], after_idx: int
) -> tuple[str | None, int]:
    """
    Return the first word after after_idx that is not a flag (i.e. does not
    start with '-'), paired with its index.  Returns (None, -1) if none found.
    """
    for sub_idx, sub_w in enumerate(word_values[after_idx + 1 :], after_idx + 1):
        if not sub_w.startswith("-"):
            return sub_w.lower(), sub_idx
    return None, -1


def _detect_pkg_action(
    word_values: list[str], ctx: _WalkContext
) -> tuple[str | None, int]:
    """
    Detect install/update/upgrade/reinstall action in a dnf/yum command.

    Return Value(s):
        tuple[str | None, int]: (action, action_index) or (None, -1).
    """
    first_word = word_values[0].lower() if word_values else ""
    if first_word not in ("dnf", "yum", "microdnf"):
        return None, -1

    for idx, w in enumerate(word_values[1:], 1):
        wl = w.lower()
        if wl == "install":
            return "install", idx
        if wl in ("update", "upgrade", "distro-sync", "dsync"):
            return "update", idx
        if wl == "reinstall":
            return "reinstall", idx
        if wl == "swap":
            return "swap", idx
        if wl in ("builddep", "build-dep"):
            return "builddep", idx
        if wl == "module":
            sub_cmd, sub_idx = _first_non_flag_subcommand(word_values, idx)
            if sub_cmd == "install":
                return "module_install", sub_idx
            if sub_cmd == "enable":
                return "module_enable", sub_idx
            if sub_cmd == "disable":
                return "module_disable", sub_idx
            return None, -1
        if wl in ("groupinstall", "group-install"):
            return "groupinstall", idx
        if wl == "group":
            sub_cmd, sub_idx = _first_non_flag_subcommand(word_values, idx)
            if sub_cmd == "install":
                return "groupinstall", sub_idx
            return None, -1

    return None, -1


def _resolve_arch_specific_tokens(
    pkg_words: list[str],
    raw_args: str,
    all_vars: dict[str, str],
    ctx: _WalkContext,
) -> set[str]:
    """
    Resolve arch-specific variable expansions and add per-arch packages.

    Return Value(s):
        set[str]: Tokens already classified as arch-specific (to exclude
            from the common package list).
    """
    arch_resolved: set[str] = set()
    if not ctx.arch_shell_vars:
        return arch_resolved

    used_arch_vars: dict[str, dict[str, str]] = {}
    for var_name, per_arch in ctx.arch_shell_vars.items():
        if f"${var_name}" in raw_args or f"${{{var_name}}}" in raw_args:
            used_arch_vars[var_name] = per_arch

    if not used_arch_vars:
        return arch_resolved

    no_arch_vars = dict.fromkeys(used_arch_vars, "")
    common_resolved_tokens = set()
    for pw in pkg_words:
        r = resolve_bash_expansion(pw, {**all_vars, **no_arch_vars})
        common_resolved_tokens.update(r.split())

    all_arches: set[str] = set()
    for per_arch in used_arch_vars.values():
        all_arches.update(per_arch.keys())
    for arch in all_arches:
        arch_var_vals = {vn: pa.get(arch, "") for vn, pa in used_arch_vars.items()}
        for pw in pkg_words:
            r = resolve_bash_expansion(pw, {**all_vars, **arch_var_vals})
            for token in r.split():
                if (
                    _is_valid_package_token(token)
                    and token not in common_resolved_tokens
                ):
                    ctx.arch_packages.setdefault(arch, set()).add(token)
                    arch_resolved.add(token)

    return arch_resolved


def _add_package(pkg: str, ctx: _WalkContext, arch_context: list[str] | None) -> None:
    """
    Add a package spec to the arch-specific or common package set.
    """
    if arch_context:
        for arch in arch_context:
            ctx.arch_packages.setdefault(arch, set()).add(pkg)
    else:
        ctx.packages.add(pkg)


def _classify_package_tokens(
    resolved_tokens: list[str],
    arch_resolved_tokens: set[str],
    action: str,
    ctx: _WalkContext,
    arch_context: list[str] | None,
):
    """
    Classify resolved tokens into packages, update targets, or
    arch-specific packages.
    """
    if action == "update" and not any(
        _is_valid_package_token(t) for t in resolved_tokens
    ):
        # A bare `dnf upgrade` with no package specs upgrades everything.
        ctx.has_update = True
        return

    if action == "swap":
        # dnf swap <remove-spec> <install-spec>: the first spec is removed
        # and the second is installed; only the install spec ends up in
        # the final image.
        valid = [t for t in resolved_tokens if _is_valid_package_token(t.strip())]
        if len(valid) >= 2:
            _add_package(valid[1], ctx, arch_context)
        return

    skip_next = False
    for token in resolved_tokens:
        if skip_next:
            skip_next = False
            continue
        if token in (">=", "<=", "==", ">", "<", "!="):
            skip_next = True
            continue
        token = re.split(r"\s+(?:>=|<=|==|!=|>|<)\s+", token)[0].strip()

        if not _is_valid_package_token(token):
            continue

        if action == "builddep":
            ctx.builddep_packages.add(token)
        elif action == "module_enable":
            ctx.module_enable.add(token)
        elif action == "module_disable":
            ctx.module_disable.add(token)
        elif action in ("module_install", "groupinstall"):
            if token not in arch_resolved_tokens:
                _add_package(f"@{token}", ctx, arch_context)
        elif action == "update":
            if token not in arch_resolved_tokens:
                ctx.update_targets.add(token)
        elif action == "reinstall":
            if token not in arch_resolved_tokens:
                if arch_context:
                    for arch in arch_context:
                        ctx.arch_reinstall_targets.setdefault(arch, set()).add(token)
                else:
                    ctx.reinstall_targets.add(token)
        else:
            if token not in arch_resolved_tokens:
                _add_package(token, ctx, arch_context)


def _process_command_node(
    node,
    ctx: _WalkContext,
    arch_context: list[str] | None = None,
    in_conditional: bool = False,
):
    """
    Process a single CommandNode — handle assignments and dnf/yum commands.
    """
    assignments = []
    words = []

    for part in node.parts:
        if part.kind == "assignment":
            assignments.append(part)
        elif part.kind == "word":
            words.append(part)

    _process_assignments(assignments, ctx, arch_context, in_conditional)

    if not words:
        return

    word_values = [w.word for w in words]
    all_vars = {**ctx.variables, **ctx.shell_vars}
    resolved_first = (
        resolve_bash_expansion(word_values[0], all_vars) if word_values else ""
    )
    resolved_word_values = (
        [resolved_first] + word_values[1:] if word_values else word_values
    )
    action, action_idx = _detect_pkg_action(resolved_word_values, ctx)
    if not action:
        return

    pkg_word_nodes = words[action_idx + 1 :]
    pkg_words = [w.word for w in pkg_word_nodes]
    combined_arch_vals = {
        k: " ".join(per_arch.values()) for k, per_arch in ctx.arch_shell_vars.items()
    }
    all_vars_with_arch = {
        **all_vars,
        **{
            k: resolve_bash_expansion(v, all_vars)
            for k, v in combined_arch_vals.items()
        },
    }

    resolved_tokens: list[str] = []
    raw_args = " ".join(pkg_words)
    for w_node, pw in zip(pkg_word_nodes, pkg_words):
        resolved = resolve_bash_expansion(pw, all_vars_with_arch)
        # For groupinstall, a quoted word (e.g. "$GROUP") must not be
        # word-split after expansion because the group name may contain
        # spaces ("Development Tools"). For other actions, package names
        # never contain spaces, so the split is always correct and is
        # required for arch-specific variable resolution to work.
        is_quoted_groupinstall = bool(
            action == "groupinstall"
            and ctx.command_str
            and ctx.command_str[w_node.pos[0]] in ('"', "'")
        )
        if " " in pw or is_quoted_groupinstall:
            resolved_tokens.append(resolved)
        else:
            resolved_tokens.extend(resolved.split())

    arch_resolved_tokens: set[str] = set()
    if not arch_context:
        arch_resolved_tokens = _resolve_arch_specific_tokens(
            pkg_words, raw_args, all_vars, ctx
        )

    _classify_package_tokens(
        resolved_tokens, arch_resolved_tokens, action, ctx, arch_context
    )


def _extract_subshell_arch_condition(
    subshell_body: str, known_arches: frozenset[str]
) -> list[str] | None:
    """
    Detect architecture conditions inside a subshell body and return
    the list of arches where the subshell produces output.

    Arg(s):
        subshell_body (str): Text inside a $(...) subshell, e.g.
            'if [ "$(uname -m)" != "s390x" ]; then echo -n mstflint; fi'
        known_arches (frozenset[str]): Full set of architectures being
            resolved, used for complement computation on != patterns.
    Return Value(s):
        list[str] | None: Target arches (RPM names), or None if no
            arch condition detected or pattern is ambiguous.
    """
    if not _has_arch_test(subshell_body):
        return None

    if not known_arches:
        return None

    neq_arches = ARCH_NEQ_VALUE_RE.findall(subshell_body)
    eq_arches = ARCH_VALUE_RE.findall(subshell_body)

    if neq_arches and eq_arches:
        return None

    if neq_arches:
        excluded = set(_normalize_arch_names(neq_arches))
        target = sorted(known_arches - excluded)
        return target if target else None

    if eq_arches:
        if len(eq_arches) > 1:
            return None
        return _normalize_arch_names(eq_arches)

    return None


def _extract_subshell_packages(subshell_body: str) -> str:
    """
    Extract package names from echo commands inside a $(...) subshell.

    Handles patterns like:
        $(if [ "$(uname -m)" != "s390x" ]; then echo -n mstflint; fi)
    """
    packages: list[str] = []
    for match in re.finditer(r"\becho\s+(?:-\w+\s+)*([\w\s-]+)", subshell_body):
        tokens = match.group(1).strip().split()
        for token in tokens:
            if (
                token
                and not token.startswith("-")
                and re.match(r"^[\w][\w.\-]*$", token)
            ):
                packages.append(token)
    return " ".join(packages)


def _parse_and_walk(
    run_values: list[str],
    env_vars: dict[str, str] | None = None,
    arches: list[str] | None = None,
) -> _WalkContext:
    """
    Single pass: preprocess, parse with bashlex, and walk all RUN bodies.

    Arg(s):
        run_values (list[str]): RUN command bodies.
        env_vars (dict[str, str] | None): Variables from ARG/ENV directives.
        arches (list[str] | None): Architectures being resolved, used for
            complement computation in subshell arch conditions.
    Return Value(s):
        _WalkContext: Walk context with accumulated packages and state.
    """
    logger = logging.getLogger(__name__)
    ctx = _WalkContext(
        variables=dict(env_vars or {}),
        known_arches=frozenset(arches) if arches else frozenset(),
    )

    for run_body in run_values:
        preprocessed = _preprocess_for_bashlex(run_body)
        try:
            ast_nodes = bashlex.parse(preprocessed)
        except (bashlex.errors.ParsingError, NotImplementedError, ValueError) as exc:
            logger.warning(f"bashlex failed to parse RUN body, skipping: {exc}")
            continue

        ctx.shell_vars = {}
        ctx.arch_shell_vars = {}
        ctx.command_str = preprocessed
        _walk_nodes(ast_nodes, ctx)

    return ctx


def analyze_run_commands(
    run_values: list[str],
    env_vars: dict[str, str] | None = None,
    arches: list[str] | None = None,
) -> RunCommandResult:
    """
    Single-pass analysis of RUN command bodies.

    Arg(s):
        run_values (list[str]): RUN command bodies.
        env_vars (dict[str, str] | None): Variables from ARG/ENV directives.
        arches (list[str] | None): Architectures being resolved, used for
            complement computation in subshell arch conditions.
    Return Value(s):
        RunCommandResult: Sorted packages, arch-specific packages,
            update targets, builddep patterns, and module specs.
    """
    ctx = _parse_and_walk(run_values, env_vars, arches)
    return RunCommandResult(
        packages=sorted(ctx.packages),
        arch_packages={
            arch: sorted(pkgs) for arch, pkgs in sorted(ctx.arch_packages.items())
        },
        update_targets=sorted(ctx.update_targets),
        has_update=ctx.has_update,
        reinstall_targets=sorted(ctx.reinstall_targets),
        arch_reinstall_targets={
            arch: sorted(pkgs)
            for arch, pkgs in sorted(ctx.arch_reinstall_targets.items())
        },
        builddep_packages=sorted(ctx.builddep_packages),
        module_enable=sorted(ctx.module_enable),
        module_disable=sorted(ctx.module_disable),
    )
