"""Offline source-surface checks for Git-only release-note candidates."""

from __future__ import annotations

import io
import json
import re
import subprocess
import tarfile
from collections import defaultdict, deque
from functools import lru_cache
from pathlib import Path, PurePosixPath

from generate import ChangelogError, git_bytes, git_env


ARCHIVE_ROOTS = (
    "fulfillment-service/internal/cmd/cli",
    "fulfillment-service/internal/cmd/service/start/mcpserver",
    "fulfillment-service/internal/cmd/service/start/grpcserver",
    "fulfillment-service/internal/servers",
    "fulfillment-service/charts/service",
    "bare-metal-fulfillment-operator/charts/operator",
    "osac-aap/charts/aap",
    "osac-metering/charts/osac-metering",
    "osac-operator/charts/operator",
    "proto/osac/public/v1",
    "osac-ui/libs/ui-components/src",
    "osac-installer/charts",
)
CLI_ROOT = "fulfillment-service/internal/cmd/cli/root_cmd.go"
MCP_ROOT = "fulfillment-service/internal/cmd/service/start/mcpserver/"
UI_ROOT = "osac-ui/libs/ui-components/src/"
INSTALLER_ROOT = "osac-installer/charts/"
INSTALLER_CONSUMER_ROOTS = (
    INSTALLER_ROOT,
    "fulfillment-service/charts/service/",
    "bare-metal-fulfillment-operator/charts/operator/",
    "osac-aap/charts/aap/",
    "osac-metering/charts/osac-metering/",
    "osac-operator/charts/operator/",
)
PUBLIC_SERVER_ROOTS = (
    "fulfillment-service/internal/servers/",
    "fulfillment-service/internal/cmd/service/start/grpcserver/",
)

NON_PRODUCT_SEGMENTS = {
    ".agentic-ci", ".agents", ".ai-bot", ".claude", ".codex", ".copr", ".cursor",
    ".gitlab", ".github", ".tekton", "__tests__", "ci", "docs", "e2e", "e2e-tests",
    "evals", "examples", "fixtures", "it", "mocks", "scripts", "test", "tests", "testdata",
}
NON_PRODUCT_FILES = {
    "agents.md", "claude.md", "gemini.md", "copilot-instructions.md",
    ".ansible-lint.yml", ".ansible-lint.yaml", "makefile",
}
NON_PRODUCT_SUFFIXES = ("_test.go", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx")

GO_FUNCTION_RE = re.compile(
    r"(?m)^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\([^)]*\)[^{]*\{"
)
GO_COMMAND_IMPORT_RE = re.compile(r"(?m)^\s*(?:(\w+)\s+)?(\"(?:[^\"\\]|\\.)+\")\s*$")
GO_ROOT_ADD_RE = re.compile(r"\.AddCommand\(\s*([A-Za-z_]\w*)\.Cmd\(\s*\)\s*\)")
GO_CHILD_ADD_RE = re.compile(r"\.AddCommand\(\s*([A-Za-z_]\w*)\(\s*\)\s*\)")
PROTO_SERVICE_RE = re.compile(r"\bservice\s+([A-Za-z_]\w*)\s*\{")
PROTO_RPC_RE = re.compile(r"\brpc\s+([A-Za-z_]\w*)\s*\(")
PR_CONTEXT_LIMIT = 20_000


def source_is_non_product(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1].lower()
    return (
        name in NON_PRODUCT_FILES
        or any(part.lower() in NON_PRODUCT_SEGMENTS for part in parts)
        or name.endswith(NON_PRODUCT_SUFFIXES)
        or name.startswith("test_")
        or path.startswith("fulfillment-service/.copr/")
    )


@lru_cache(maxsize=8)
def source_snapshot(repo: Path, ref: str) -> dict[str, str]:
    """Read a fixed source slice from a Git ref without touching the checkout."""
    roots = []
    for path in ARCHIVE_ROOTS:
        probe = subprocess.run(
            ["git", "cat-file", "-e", f"{ref}:{path}"],
            cwd=repo,
            env=git_env(),
            capture_output=True,
            check=False,
        )
        if probe.returncode == 0:
            roots.append(path)
    if not roots:
        return {}
    result = subprocess.run(
        ["git", "archive", "--format=tar", ref, *roots],
        cwd=repo,
        env=git_env(),
        capture_output=True,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise ChangelogError(f"cannot read source snapshot {ref}: {detail}")
    files: dict[str, str] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
            for member in archive:
                if not member.isfile() or member.size > 4_000_000:
                    continue
                if ".." in PurePosixPath(member.name).parts:
                    continue
                stream = archive.extractfile(member)
                if stream is None:
                    continue
                files[member.name] = stream.read().decode("utf-8", "replace")
    except tarfile.TarError as exc:
        raise ChangelogError(f"cannot parse source snapshot {ref}: {exc}") from exc
    return files


def _brace_end(text: str, opening: int) -> int | None:
    """Return a matching brace while ignoring comments and quoted strings."""
    depth = 0
    state = "code"
    escaped = False
    index = opening
    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""
        if state == "line":
            if char == "\n":
                state = "code"
        elif state == "block":
            if char == "*" and next_char == "/":
                state = "code"
                index += 1
        elif state in ("double", "single", "raw", "template"):
            terminator = {"double": '"', "single": "'", "raw": "`", "template": "`"}[state]
            if state != "raw" and escaped:
                escaped = False
            elif char == "\\" and state != "raw":
                escaped = True
            elif char == terminator:
                state = "code"
        else:
            if char == "/" and next_char == "/":
                state = "line"
                index += 1
            elif char == "/" and next_char == "*":
                state = "block"
                index += 1
            elif char == '"':
                state = "double"
            elif char == "'":
                state = "single"
            elif char == "`":
                state = "raw"
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return index
        index += 1
    return None


def _function_blocks(text: str) -> dict[str, str]:
    functions = {}
    for match in GO_FUNCTION_RE.finditer(text):
        opening = text.find("{", match.start(), match.end())
        closing = _brace_end(text, opening)
        if closing is not None:
            functions[match.group(1)] = text[opening + 1:closing]
    return functions


def _command_use(body: str) -> str | None:
    match = re.search(r"\bUse\s*:\s*\"([^\"]+)\"", body)
    return match.group(1).strip() if match else None


def _command_tree(
    package_files: dict[str, str],
    root_package: str,
    registration_file: str,
) -> dict[str, dict]:
    functions: dict[str, tuple[str, str, bool, list[str]]] = {}
    for path, text in package_files.items():
        for name, body in _function_blocks(text).items():
            use = _command_use(body)
            if use:
                children = GO_CHILD_ADD_RE.findall(body)
                functions[name] = (use, path, bool(re.search(r"\bRunE?\s*:", body)), children)

    root = functions.get("Cmd")
    if not root:
        return {}
    actions: dict[str, dict] = {}

    def visit(name: str, prefix: tuple[str, ...], seen: frozenset[str]) -> None:
        if name in seen or name not in functions:
            return
        use, path, runnable, children = functions[name]
        word = use.split()[0]
        command_path = (*prefix, word)
        if runnable:
            action_files = {registration_file, path}
            operation_text = package_files[path]
            operation = _api_operations(operation_text)
            key = " ".join(command_path)
            actions[key] = {
                "surface": "cli",
                "symbol": f"{root_package}.Cmd → {name}",
                "action": key,
                "package_suffix": root_package,
                "path": path,
                "registration_path": registration_file,
                "files": sorted(action_files),
                "operation": operation,
                "capability_id": operation["capability_id"] if operation else f"cli:{key}",
                "capability_title": operation["capability_title"] if operation else f"CLI {key}",
                "before": f"`osac-cli {' '.join(command_path)}` is not reachable from the CLI root.",
                "after": f"The CLI root registers `osac-cli {' '.join(command_path)}`.",
            }
        next_seen = seen | {name}
        for child in children:
            visit(child, command_path, next_seen)

    visit("Cmd", (), frozenset())
    return actions


def _cli_commands(snapshot: dict[str, str]) -> tuple[dict[str, dict], set[str]]:
    root_text = snapshot.get(CLI_ROOT, "")
    if not root_text:
        return {}, set()
    imports: dict[str, str] = {}
    import_section = re.search(r"(?s)\bimport\s*\((.*?)\)", root_text)
    if import_section:
        for line in import_section.group(1).splitlines():
            match = GO_COMMAND_IMPORT_RE.match(line)
            if not match:
                continue
            try:
                import_path = json.loads(match.group(2))
            except ValueError:
                continue
            if "/internal/cmd/cli/" in import_path:
                suffix = import_path.split("/internal/cmd/cli/", 1)[1]
                imports[match.group(1) or suffix.split("/")[-1]] = suffix
    direct = set(GO_ROOT_ADD_RE.findall(root_text))
    actions: dict[str, dict] = {}
    for alias in sorted(direct):
        suffix = imports.get(alias)
        if not suffix:
            continue
        prefix = f"fulfillment-service/internal/cmd/cli/{suffix}/"
        package_files = {
            path: text for path, text in snapshot.items()
            if path.startswith(prefix) and path.endswith(".go") and not path.endswith("_test.go")
        }
        package_actions = _command_tree(package_files, suffix, CLI_ROOT)
        actions.update(package_actions)
    return actions, set(imports[alias] for alias in direct if alias in imports)


def _root_registered_packages(snapshot: dict[str, str]) -> set[str]:
    root_text = snapshot.get(CLI_ROOT, "")
    imports: dict[str, str] = {}
    import_section = re.search(r"(?s)\bimport\s*\((.*?)\)", root_text)
    if import_section:
        for line in import_section.group(1).splitlines():
            match = GO_COMMAND_IMPORT_RE.match(line)
            if not match:
                continue
            try:
                path = json.loads(match.group(2))
            except ValueError:
                continue
            if "/internal/cmd/cli/" in path:
                suffix = path.split("/internal/cmd/cli/", 1)[1]
                imports[match.group(1) or suffix.split("/")[-1]] = suffix
    direct = set(GO_ROOT_ADD_RE.findall(root_text))
    return {imports[alias] for alias in direct if alias in imports}


def _api_operations(text: str) -> dict | None:
    client = re.search(r"\bNew([A-Z][A-Za-z0-9]*)Client\s*\(", text)
    method_calls = sorted(set(re.findall(
        r"\.((?:RegenerateSecret|Restart|Update|Create|Delete|Apply|Patch|Set[A-Z]\w*))\s*\(", text
    )))
    if not client or not method_calls:
        return None
    resource = client.group(1)
    if resource.endswith("s"):
        resource = resource[:-1]
    masks = sorted(set(re.findall(r"\bPaths\s*:\s*\[\]string\s*\{\s*\"([^\"]+)\"", text)))
    method = method_calls[0]
    if masks:
        capability_id = f"api:{resource}.{masks[0]}"
        capability_title = "Cluster upgrades" if capability_id == "api:Cluster.spec.version" else f"{resource} {masks[0].split('.')[-1]} changes"
    else:
        capability_id = f"api:{resource}.{method}"
        capability_title = f"{resource} {method}"
    return {
        "resource": resource,
        "methods": method_calls,
        "fields": masks,
        "capability_id": capability_id,
        "capability_title": capability_title,
    }


def _new_cli_surfaces(before: dict[str, str], after: dict[str, str], entry_paths: set[str]) -> list[dict]:
    old_actions, _ = _cli_commands(before)
    new_actions, _ = _cli_commands(after)
    added_packages = _root_registered_packages(after) - _root_registered_packages(before)
    surfaces = []
    for command in sorted(new_actions.keys() - old_actions.keys()):
        action = new_actions[command]
        if not entry_paths.intersection(action["files"]):
            continue
        if CLI_ROOT in entry_paths and added_packages and action["package_suffix"] not in added_packages:
            continue
        surfaces.append({
            "surface": "registered CLI command",
            "file": action["path"],
            "symbol": action["symbol"],
            "action": command,
            "package_suffix": action["package_suffix"],
            "before": action["before"],
            "after": action["after"],
            "delivery_paths": sorted(entry_paths.intersection(action["files"])),
            "capability_id": action["capability_id"],
            "capability_title": action["capability_title"],
            "operation": action["operation"],
        })
    return surfaces


def _mcp_tools(snapshot: dict[str, str]) -> dict[str, dict]:
    tools = {}
    registration = re.compile(r"\bregister(?:Read|Write)Tool\s*\(\s*registry\s*,\s*&mcp\.Tool\s*\{")
    for path, text in snapshot.items():
        if not path.startswith(MCP_ROOT) or not path.endswith(".go") or path.endswith("_test.go"):
            continue
        for match in registration.finditer(text):
            opening = text.find("{", match.start(), match.end())
            closing = _brace_end(text, opening)
            if closing is None:
                continue
            body = text[opening + 1:closing]
            name = re.search(r"\bName\s*:\s*\"([^\"]+)\"", body)
            if not name:
                continue
            title = re.search(r"\bTitle\s*:\s*\"([^\"]+)\"", body)
            tail = text[closing + 1:]
            handler = re.match(
                r"\s*,\s*(?:writeToolContract\s*\{.*?\}\s*,\s*)?([A-Za-z_]\w*)\s*\(",
                tail,
                re.S,
            )
            handler_name = handler.group(1) if handler else ""
            handler_file = next((candidate for candidate, source in snapshot.items()
                                 if candidate.startswith(MCP_ROOT) and candidate.endswith(".go")
                                 and not candidate.endswith("_test.go")
                                 and re.search(rf"\bfunc\s+{re.escape(handler_name)}\s*\(", source)), None)
            tools[name.group(1)] = {
                "name": name.group(1),
                "title": title.group(1) if title else name.group(1),
                "handler": handler_name,
                "file": path,
                "handler_file": handler_file,
                "operation": _api_operations(snapshot.get(handler_file or "", "")),
            }
    return tools


def _new_mcp_surfaces(before: dict[str, str], after: dict[str, str], entry_paths: set[str]) -> list[dict]:
    old_tools, new_tools = _mcp_tools(before), _mcp_tools(after)
    added = [new_tools[name] for name in sorted(new_tools.keys() - old_tools.keys())]
    if not added:
        return []
    related = [tool for tool in added
               if entry_paths.intersection({tool["file"], tool["handler_file"]} - {None})]
    if not related:
        return []
    names = [tool["name"] for tool in related]
    operation = next((tool["operation"] for tool in related if tool["operation"]), None)
    capability_id = operation["capability_id"] if operation and len(related) == 1 else (
        f"mcp:tools:{'+'.join(names)}"
    )
    title = " and ".join(tool["title"] for tool in related)
    return [{
        "surface": "registered MCP tool",
        "file": related[0]["file"],
        "symbol": ", ".join(names),
        "before": "These tool names are not registered by the MCP server.",
        "after": f"The MCP server registers {', '.join(f'`{name}`' for name in names)}.",
        "delivery_paths": sorted({path for tool in related
                                  for path in (tool["file"], tool["handler_file"])
                                  if path in entry_paths}),
        "capability_id": capability_id,
        "capability_title": title,
        "operations": [tool["operation"] for tool in related if tool["operation"]],
        "handlers": [tool["handler"] for tool in related if tool["handler"]],
    }]


def _import_declarations(text: str) -> list[tuple[str, str]]:
    declarations = []
    for match in re.finditer(r"(?m)^\s*import\b", text):
        end = text.find(";", match.start())
        if end < 0:
            continue
        statement = text[match.start():end + 1]
        module = re.search(r"\bfrom\s+[\"']([^\"']+)[\"']", statement)
        if not module:
            continue
        clause = statement[len("import"):statement.rfind("from")].strip()
        names = []
        if "{" in clause and "}" in clause:
            default = clause.split("{", 1)[0].strip().rstrip(",")
            if default and re.fullmatch(r"[A-Za-z_$][\w$]*", default):
                names.append(default)
            named = clause.split("{", 1)[1].split("}", 1)[0]
            for value in named.split(","):
                value = value.strip().removeprefix("type ")
                if not value:
                    continue
                alias = value.split(" as ")[-1].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", alias):
                    names.append(alias)
        else:
            default = clause.strip().removeprefix("type ")
            if re.fullmatch(r"[A-Za-z_$][\w$]*", default):
                names.append(default)
        for name in names:
            declarations.append((name, module.group(1)))
    return declarations


def _resolve_ui_import(source_path: str, module: str, files: dict[str, str]) -> str | None:
    if module.startswith("@osac/ui-components/"):
        stem = "osac-ui/libs/ui-components/src/" + module.removeprefix("@osac/ui-components/")
    elif module.startswith("."):
        stem = str(PurePosixPath(source_path).parent / module)
    else:
        return None
    stem = str(PurePosixPath(stem))
    candidates = [stem, *(stem + suffix for suffix in (".tsx", ".ts", ".jsx", ".js")),
                  *(stem + "/index" + suffix for suffix in (".tsx", ".ts", ".jsx", ".js"))]
    return next((path for path in candidates if path in files), None)


def _jsx_tags(text: str, tag: str):
    pattern = re.compile(rf"<{re.escape(tag)}\b")
    for match in pattern.finditer(text):
        index = match.end()
        brace_depth = 0
        state = "code"
        escaped = False
        while index < len(text):
            char = text[index]
            if state in ("double", "single", "template"):
                terminator = {"double": '"', "single": "'", "template": "`"}[state]
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == terminator:
                    state = "code"
            elif char == '"':
                state = "double"
            elif char == "'":
                state = "single"
            elif char == "`":
                state = "template"
            elif char == "{":
                brace_depth += 1
            elif char == "}":
                brace_depth -= 1
            elif char == ">" and brace_depth == 0:
                yield text[match.end():index], index + 1
                break
            index += 1


def _ui_graph(snapshot: dict[str, str]) -> tuple[dict[str, set[str]], list[dict]]:
    files = {path: text for path, text in snapshot.items()
             if path.startswith(UI_ROOT) and path.endswith((".ts", ".tsx", ".js", ".jsx"))
             and ".test." not in path and ".spec." not in path}
    graph: dict[str, set[str]] = defaultdict(set)
    routes = []
    for path, text in files.items():
        import_targets = {}
        for name, module in _import_declarations(text):
            resolved = _resolve_ui_import(path, module, files)
            if resolved:
                import_targets[name] = resolved
                if re.search(rf"<{re.escape(name)}\b", text):
                    graph[path].add(resolved)
        if not path.endswith("Routes.tsx"):
            continue
        for attrs, _end in _jsx_tags(text, "Route"):
            element = re.search(r"\belement\s*=\s*\{\s*<([A-Za-z_$][\w$]*)\b", attrs)
            route_path = re.search(r"\bpath\s*=\s*[\"']([^\"']*)[\"']", attrs)
            if element and element.group(1) in import_targets:
                routes.append({
                    "file": path,
                    "path": route_path.group(1) if route_path else "index",
                    "component": element.group(1),
                    "component_file": import_targets[element.group(1)],
                })
    return graph, sorted(routes, key=lambda row: (row["file"], row["path"], row["component"]))


def _route_to_file(graph: dict[str, set[str]], routes: list[dict], target: str) -> dict | None:
    for route in routes:
        pending = deque([route["component_file"]])
        seen = set()
        while pending:
            path = pending.popleft()
            if path == target:
                return route
            if path in seen:
                continue
            seen.add(path)
            pending.extend(sorted(graph.get(path, ())))
    return None


def _ui_mutations(text: str) -> list[dict]:
    resources = re.findall(r"\buse(?:Create|Update|Delete)Resource\(\s*([A-Za-z_]\w*)\s*\)", text)
    fields = sorted(set(re.findall(r"\bpaths\s*:\s*\[\s*[\"']([^\"']+)[\"']", text)))
    operations = []
    for resource in sorted(set(resources)):
        singular = resource[:-1] if resource.endswith("s") else resource
        if fields:
            for field in fields:
                key = f"api:{singular}.{field}"
                title = "Cluster upgrades" if key == "api:Cluster.spec.version" else f"{singular} {field.split('.')[-1]} changes"
                operations.append({"resource": singular, "fields": [field],
                                   "capability_id": key, "capability_title": title})
        else:
            operations.append({"resource": singular, "fields": [],
                               "capability_id": f"ui:{singular}",
                               "capability_title": f"{singular} changes"})
    return operations


def _ui_action_operation(path: str, text: str, handler: str,
                         files: dict[str, str], changed_paths: set[str]) -> tuple[str, dict] | None:
    """Connect a click handler to its own mutation or to a state-controlled dialog."""
    operations = _ui_mutations(text)
    if operations and re.search(r"\b(?:mutate|mutateAsync)\s*\(", handler):
        return path, operations[0]

    handler_name = handler.strip()
    if operations and re.fullmatch(r"[A-Za-z_$][\w$]*", handler_name):
        declaration = re.search(
            rf"(?s)\b(?:const|let|function)\s+{re.escape(handler_name)}\b[^=;]*?\{{", text,
        )
        if declaration:
            opening = text.find("{", declaration.start(), declaration.end())
            closing = _brace_end(text, opening)
            if closing is not None and re.search(
                r"\b(?:mutate|mutateAsync)\s*\(", text[opening + 1:closing],
            ):
                return path, operations[0]

    state_pairs = re.findall(
        r"\[\s*([A-Za-z_$][\w$]*)\s*,\s*([A-Za-z_$][\w$]*)\s*\]\s*=\s*useState\b", text,
    )
    for state, setter in state_pairs:
        if not re.search(rf"\b{re.escape(setter)}\b", handler):
            continue
        controlled = {state}
        for alias, expression in re.findall(
            r"(?m)\b(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=([^;\n]+)", text,
        ):
            if any(re.search(rf"\b{re.escape(name)}\b", expression) for name in controlled):
                controlled.add(alias)
        for name, module in _import_declarations(text):
            child = _resolve_ui_import(path, module, files)
            if not child or child not in changed_paths:
                continue
            gated = any(
                re.search(rf"\{{\s*{re.escape(control)}\b[^}}]*<{re.escape(name)}\b", text, re.S)
                or re.search(
                    rf"<{re.escape(name)}\b[^>]*\b(?:open|isOpen)\s*=\s*\{{\s*{re.escape(control)}\b",
                    text,
                    re.S,
                )
                for control in controlled
            )
            if gated and (child_operations := _ui_mutations(files.get(child, ""))):
                return child, child_operations[0]
    return None


def _new_ui_surfaces(before: dict[str, str], after: dict[str, str], entry_paths: set[str],
                     reachability: dict[str, str] | None = None) -> list[dict]:
    graph, routes = _ui_graph(reachability or after)
    surfaces = []
    for path in sorted(entry_paths):
        if not path.startswith(UI_ROOT) or not path.endswith((".tsx", ".jsx")):
            continue
        after_text = after.get(path, "")
        before_text = before.get(path, "")
        old_actions = {
            (label, handler.strip())
            for attrs, end in _jsx_tags(before_text, "Button")
            if (handler_match := re.search(r"\bonClick\s*=\s*\{([^{}]*)\}", attrs))
            and (label_match := re.search(r"\bt\(\s*[\"']([^\"']+)[\"']", before_text[end:]))
            and (label := label_match.group(1))
            and (handler := handler_match.group(1))
        }
        for attrs, end in _jsx_tags(after_text, "Button"):
            handler_match = re.search(r"\bonClick\s*=\s*\{([^{}]*)\}", attrs)
            label_match = re.search(r"\bt\(\s*[\"']([^\"']+)[\"']", after_text[end:])
            if not handler_match or not label_match:
                continue
            label = label_match.group(1)
            handler = handler_match.group(1).strip()
            if (label, handler) in old_actions:
                continue
            route = _route_to_file(graph, routes, path)
            if not route:
                continue
            action = _ui_action_operation(path, after_text, handler, after,
                                          entry_paths.intersection(graph.get(path, set()) | {path}))
            if not action:
                continue
            mutation_file, operation = action
            surfaces.append({
                "surface": "routed UI action",
                "file": path,
                "symbol": f"Button({label}) → {PurePosixPath(mutation_file).stem}",
                "route": {"file": route["file"], "path": route["path"], "component": route["component"]},
                "before": f"The `{route['path']}` route has no reachable `{label}` action.",
                "after": f"The route exposes `{label}`; its action updates {operation['resource']} fields {', '.join(operation['fields']) or '(unspecified)' }.",
                "delivery_paths": sorted({path, mutation_file} & entry_paths),
                "capability_id": operation["capability_id"],
                "capability_title": operation["capability_title"],
                "operation": operation,
            })
    return surfaces


def _proto_methods(snapshot: dict[str, str]) -> dict[tuple[str, str], dict]:
    methods = {}
    for path, text in snapshot.items():
        if not path.startswith("proto/osac/public/v1/") or not path.endswith(".proto"):
            continue
        for service_match in PROTO_SERVICE_RE.finditer(text):
            opening = text.find("{", service_match.start(), service_match.end())
            closing = _brace_end(text, opening)
            if closing is None:
                continue
            body = text[opening + 1:closing]
            for rpc in PROTO_RPC_RE.finditer(body):
                name = rpc.group(1)
                methods[(service_match.group(1), name)] = {"file": path, "symbol": name}
    return methods


def _new_api_surfaces(before: dict[str, str], after: dict[str, str], entry_paths: set[str]) -> list[dict]:
    old_methods, new_methods = _proto_methods(before), _proto_methods(after)
    implementations = {}
    registrations = "\n".join(
        text for path, text in after.items()
        if path.startswith("fulfillment-service/internal/cmd/service/start/grpcserver/")
        and path.endswith(".go") and not path.endswith("_test.go")
    )
    for path, text in after.items():
        if not path.startswith(PUBLIC_SERVER_ROOTS) or not path.endswith(".go") or path.endswith("_test.go"):
            continue
        for match in re.finditer(r"(?m)^func\s+\([^)]*\)\s*([A-Za-z_]\w*)\s*\(", text):
            implementations.setdefault(match.group(1), path)
    surfaces = []
    for service, method in sorted(new_methods.keys() - old_methods.keys()):
        declaration = new_methods[(service, method)]
        implementation = implementations.get(method)
        service_registered = bool(re.search(rf"\bRegister{re.escape(service)}Server\s*\(", registrations))
        if not entry_paths.intersection({declaration["file"], implementation} - {None}):
            continue
        delivery = [implementation] if implementation and implementation in entry_paths else []
        if not implementation or not service_registered:
            reason = (f"Public RPC {service}.{method} is declared, but a registered server implementation "
                      "could not be verified.")
            surfaces.append({
                "surface": "public API",
                "file": declaration["file"],
                "symbol": f"{service}.{method}",
                "before": "The RPC is absent from the public protobuf service.",
                "after": f"The public protobuf service declares {service}.{method}.",
                "delivery_paths": delivery,
                "capability_id": f"api:{service}.{method}",
                "capability_title": f"{service} {method}",
                "evidence_gap": reason,
            })
            continue
        surfaces.append({
            "surface": "public API",
            "file": implementation,
            "symbol": f"{service}.{method}",
            "contract_file": declaration["file"],
            "before": f"The public service has no {service}.{method} operation.",
            "after": f"{service}.{method} is declared, registered, and implemented.",
            "delivery_paths": delivery,
            "capability_id": f"api:{service}.{method}",
            "capability_title": f"{service} {method}",
        })
    return surfaces


def _schema_properties(value: object, prefix: tuple[str, ...] = ()) -> set[str]:
    if not isinstance(value, dict):
        return set()
    properties = value.get("properties")
    if not isinstance(properties, dict):
        return set()
    found = set()
    for name, child in properties.items():
        if not isinstance(name, str):
            continue
        path = (*prefix, name)
        nested = child.get("properties") if isinstance(child, dict) else None
        if isinstance(nested, dict):
            found.update(_schema_properties(child, path))
        else:
            found.add(".".join(path))
    return found


def _template_consumes_value(text: str, key: str) -> bool:
    direct = re.compile(r"\.Values\." + re.escape(key).replace(r"\.", r"\s*\.\s*") + r"\b")
    if direct.search(text):
        return True
    variables: dict[str, str] = {}
    assignment = re.compile(
        r"\{\{[^}]*\$([A-Za-z_]\w*)\s*:=\s*index\s+(\.Values|\$[A-Za-z_]\w*)\s+[\"']([^\"']+)[\"']"
    )
    for match in assignment.finditer(text):
        variable, parent, field = match.groups()
        parent_path = "" if parent == ".Values" else variables.get(parent[1:], "")
        if parent_path or parent == ".Values":
            variables[variable] = f"{parent_path}.{field}".strip(".")
    for variable, path in variables.items():
        if key == path and re.search(rf"\${re.escape(variable)}\b", text):
            return True
        if key.startswith(path + "."):
            suffix = key[len(path) + 1:].split(".")
            access = rf"\${re.escape(variable)}" + "".join(rf"\s*\.\s*{re.escape(part)}" for part in suffix)
            if re.search(access + r"\b", text):
                return True
    return False


def _installer_surfaces(before: dict[str, str], after: dict[str, str], entry_paths: set[str]) -> list[dict]:
    old_keys: dict[str, set[str]] = {}
    new_keys: dict[str, set[str]] = {}
    for path, text in before.items():
        if path.startswith(INSTALLER_ROOT) and path.endswith("values.schema.json"):
            try:
                old_keys[path] = _schema_properties(json.loads(text))
            except (ValueError, TypeError):
                old_keys[path] = set()
    for path, text in after.items():
        if path.startswith(INSTALLER_ROOT) and path.endswith("values.schema.json"):
            try:
                new_keys[path] = _schema_properties(json.loads(text))
            except (ValueError, TypeError):
                new_keys[path] = set()
    surfaces = []
    for schema_path in sorted(new_keys):
        for key in sorted(new_keys[schema_path] - old_keys.get(schema_path, set())):
            consumers = []
            for path, text in after.items():
                if (not path.startswith(INSTALLER_CONSUMER_ROOTS) or path == schema_path
                        or not path.endswith((".yaml", ".yml", ".tpl", ".sh"))):
                    continue
                consumer_keys = [key]
                for root, alias in (
                    ("fulfillment-service/charts/service/", "service"),
                    ("bare-metal-fulfillment-operator/charts/operator/", "bmf"),
                    ("osac-aap/charts/aap/", "aap"),
                    ("osac-metering/charts/osac-metering/", "metering"),
                    ("osac-operator/charts/operator/", "operator"),
                ):
                    if path.startswith(root) and key.startswith(alias + "."):
                        consumer_keys.append(key.removeprefix(alias + "."))
                if any(_template_consumes_value(text, consumer_key) for consumer_key in consumer_keys):
                    consumers.append(path)
            changed_paths = entry_paths.intersection({schema_path, *consumers})
            if not changed_paths:
                continue
            consumer = consumers[0] if consumers else None
            suffix = schema_path.removeprefix(INSTALLER_ROOT).split("/", 1)[0]
            surfaces.append({
                "surface": "supported installer setting",
                "file": schema_path,
                "symbol": key,
                "consumer_file": consumer,
                "before": f"The chart schema does not support `{key}`.",
                "after": (f"The chart validates `{key}` and consumes it in `{consumer}`."
                          if consumer else f"The chart schema adds `{key}`, but no runtime consumer was found."),
                "delivery_paths": sorted(path for path in (schema_path, consumer) if path and path in entry_paths),
                "capability_id": f"installer-setting:{suffix}:{key}",
                "capability_title": f"Installer setting {key}",
                "evidence_gap": None if consumer else f"No template or runtime consumer for `{key}` was found.",
            })
    return surfaces


@lru_cache(maxsize=8)
def _release_surfaces(repo: Path, previous: str, current: str) -> tuple[dict, ...]:
    """Compute the release-range surface index once for repeated entry checks."""
    before, after = source_snapshot(repo, previous), source_snapshot(repo, current)
    changed = _release_net_paths(repo, previous, current)
    paths = {path for path in changed if not source_is_non_product(path)
             and before.get(path) != after.get(path)}
    surfaces = []
    surfaces.extend(_new_cli_surfaces(before, after, paths))
    surfaces.extend(_new_mcp_surfaces(before, after, paths))
    surfaces.extend(_new_ui_surfaces(before, after, paths))
    surfaces.extend(_new_api_surfaces(before, after, paths))
    surfaces.extend(_installer_surfaces(before, after, paths))
    return tuple(sorted(surfaces, key=lambda row: (row["surface"], row["file"], row["symbol"])))


def _unreachable_cli_helper(snapshot: dict[str, str], paths: set[str]) -> str | None:
    cli_paths = [path for path in paths if path.startswith("fulfillment-service/internal/cmd/cli/")
                 and path != CLI_ROOT]
    if not cli_paths:
        return None
    target_paths = {path.rsplit("/", 1)[0] for path in cli_paths}
    root_text = snapshot.get(CLI_ROOT, "")
    imports = set(re.findall(r"/internal/cmd/cli/([^\"\s]+)", root_text))
    for directory in sorted(target_paths):
        suffix = directory.removeprefix("fulfillment-service/internal/cmd/cli/")
        if any(value == suffix or value.startswith(suffix + "/") for value in imports):
            continue
        imported = any(
            path not in cli_paths and f"/internal/cmd/cli/{suffix}" in text
            for path, text in snapshot.items()
            if path.endswith(".go") and not path.endswith("_test.go")
        )
        if not imported:
            return f"CLI helper `{suffix}` has no root registration or production-code importer."
    return None


@lru_cache(maxsize=8)
def _release_net_paths(repo: Path, previous: str, current: str) -> set[str]:
    """Read the exact release-range net diff without consulting the working tree."""
    raw = git_bytes(repo, "diff", "--no-renames", "--name-only", "-z", previous, current)
    return {path.decode("utf-8", "surrogateescape") for path in raw.split(b"\0") if path}


def _entry_snapshots(repo: Path, sha: str, paths: set[str],
                     release_before: dict[str, str], release_after: dict[str, str]
                     ) -> tuple[dict[str, str], dict[str, str], set[str]]:
    """Overlay this entry's first-parent changes on release context for attribution."""
    parent = git_bytes(repo, "rev-parse", "--verify", f"{sha}^1").decode().strip()
    raw = git_bytes(repo, "diff", "--no-renames", "--name-only", "-z", parent, sha)
    changed = {path.decode("utf-8", "surrogateescape") for path in raw.split(b"\0") if path}
    relevant = paths & changed
    before, after = dict(release_before), dict(release_after)
    for path in sorted(relevant):
        for ref, snapshot in ((parent, before), (sha, after)):
            result = subprocess.run(
                ["git", "show", f"{ref}:{path}"], cwd=repo, env=git_env(),
                capture_output=True, check=False,
            )
            if result.returncode == 0:
                snapshot[path] = result.stdout.decode("utf-8", "replace")
            else:
                snapshot.pop(path, None)
    return before, after, relevant


def analyze_entry(repo: Path | None, previous: str, current: str, entry: dict) -> dict:
    """Return deterministic code-surface evidence for one Git-only audit entry."""
    paths = sorted(set(entry.get("surviving_paths", [])))
    product_paths = sorted(path for path in paths if not source_is_non_product(path))
    base: dict = {
        "context": {
            "commit_title": entry.get("title"),
            "release_notes": entry.get("author_notes", entry.get("release_notes", [])),
            "pr_context": entry.get("pr_context"),
        },
        "surviving_paths": paths,
        "code_evidence": [],
        "reasons": [],
    }
    if not product_paths:
        return {**base, "status": "excluded", "reasons": ["All surviving paths are confirmed docs, tests, CI/build, or agent configuration."]}
    if all(path.startswith("fulfillment-service/internal/database/dao/") for path in product_paths):
        return {**base, "status": "excluded", "reasons": ["Internal DAO implementation changed; no public operation or user action changed in the diff."]}
    if not repo:
        return {**base, "status": "needs_review", "reasons": [
            "Local release-tag source is unavailable, so surviving behavior and package delivery cannot be verified."
        ]}

    release_paths = _release_net_paths(repo, previous, current)
    before = source_snapshot(repo, previous)
    after = source_snapshot(repo, current)
    net_paths = {path for path in product_paths if path in release_paths
                 and before.get(path) != after.get(path)}
    if not net_paths:
        return {**base, "release_diff_paths": [], "status": "excluded",
                "reasons": ["No surviving product source change from this entry remains in the net release-tag diff."]}

    sha = entry.get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        return {**base, "release_diff_paths": sorted(net_paths), "status": "needs_review",
                "reasons": ["Entry commit identity is unavailable, so code changes cannot be attributed to this candidate."]}
    try:
        candidate_before, candidate_after, candidate_paths = _entry_snapshots(
            repo, sha, net_paths, before, after,
        )
    except ChangelogError as exc:
        return {**base, "release_diff_paths": sorted(net_paths), "status": "needs_review",
                "reasons": [f"Entry commit comparison is unavailable: {exc}"]}
    if not candidate_paths:
        return {**base, "release_diff_paths": sorted(net_paths), "status": "needs_review",
                "reasons": ["The entry commit has no attributable path change in the net release-tag diff."]}

    candidate_surfaces = []
    candidate_surfaces.extend(_new_cli_surfaces(candidate_before, candidate_after, candidate_paths))
    candidate_surfaces.extend(_new_mcp_surfaces(candidate_before, candidate_after, candidate_paths))
    candidate_surfaces.extend(_new_ui_surfaces(candidate_before, candidate_after, candidate_paths, after))
    candidate_surfaces.extend(_new_api_surfaces(candidate_before, candidate_after, candidate_paths))
    candidate_surfaces.extend(_installer_surfaces(candidate_before, candidate_after, candidate_paths))
    release_surfaces = _release_surfaces(repo, previous, current)

    def survives_release(candidate: dict) -> dict | None:
        if candidate["surface"] == "registered MCP tool":
            expected = set(candidate["symbol"].split(", "))
            for released in release_surfaces:
                if released["surface"] != candidate["surface"] or released["file"] != candidate["file"]:
                    continue
                if expected <= set(released["symbol"].split(", ")):
                    return released
            return None
        return next((released for released in release_surfaces
                     if all(released.get(key) == candidate.get(key)
                            for key in ("surface", "file", "symbol", "capability_id"))), None)

    surfaces = []
    for candidate in candidate_surfaces:
        released = survives_release(candidate)
        if released:
            surfaces.append({**released, **candidate,
                             "delivery_paths": candidate["delivery_paths"]})
    surfaces.sort(key=lambda row: (row["surface"], row["file"], row["symbol"]))
    if surfaces:
        capability_ids = sorted({row["capability_id"] for row in surfaces})
        capability_id = capability_ids[0] if len(capability_ids) == 1 else "entry:" + entry.get("entry_id", "unknown")
        title = (surfaces[0].get("capability_title") if len(capability_ids) == 1 else None) or entry.get("title") or "Code change"
        reasons = [row["evidence_gap"] for row in surfaces if row.get("evidence_gap")]
        return {
            **base,
            "status": "candidate",
            "release_diff_paths": sorted(candidate_paths),
            "title": title,
            "capability_id": capability_id,
            "capability_title": title,
            "code_evidence": surfaces,
            "delivery_paths": sorted({path for row in surfaces for path in row["delivery_paths"]}),
            "reasons": reasons,
        }

    unreachable = _unreachable_cli_helper(candidate_after, set(candidate_paths))
    if unreachable:
        return {**base, "status": "excluded", "reasons": [unreachable]}

    api_paths = [path for path in candidate_paths if path.startswith(PUBLIC_SERVER_ROOTS)
                 or path.startswith("proto/osac/public/v1/")]
    if api_paths:
        reason = "Public API implementation or schema changed, but a new registered RPC and a specific behavior delta could not both be verified."
    elif any(path.startswith(UI_ROOT) for path in candidate_paths):
        reason = "UI code changed, but no new reachable action with a verified operation was found."
    elif any(path.startswith(INSTALLER_ROOT) for path in candidate_paths):
        reason = "Installer code changed, but a schema-backed setting and runtime consumer were not both verified."
    elif any(path.startswith(MCP_ROOT) for path in candidate_paths):
        reason = "MCP code changed, but no newly registered tool with a reachable handler was found."
    else:
        reason = "No registered CLI command, routed UI action, MCP tool, public API operation, or supported installer setting was traced from the surviving diff."
    return {**base, "release_diff_paths": sorted(candidate_paths), "status": "needs_review",
            "reasons": [reason]}


def attach_delivery(evidence: dict, package: dict | None) -> dict:
    """Require target-only component source evidence before promoting a code candidate."""
    if evidence.get("status") != "candidate":
        return evidence
    reasons = list(evidence.get("reasons", []))
    evidence = {**evidence, "delivery": package}
    if package is None:
        reasons.append("No baseline/target package inventory was supplied; release inclusion is unverified.")
    else:
        if package.get("unmapped_components"):
            reasons.append("No package mapping for " + ", ".join(package["unmapped_components"]) + ".")
        charts = package.get("charts", [])
        if not charts:
            reasons.append("No relevant published package or artifact was found for the code evidence.")
        reasons.extend(f"{chart['chart']}: {chart['result']}" for chart in charts
                       if chart.get("result") != "source change found in target component tag only")
    return {**evidence, "status": "needs_review" if reasons else "feature", "reasons": list(dict.fromkeys(reasons))}
