"""Check static reachability without importing application or worker code.

Computed module names and paths are outside the graph. Python API bindings
must be unambiguous in the source file. Operator commands documented in prose
and commands using a pinned install layout can be listed in ENTRYPOINTS.json
when they have no statically visible caller in the checkout.
"""

import ast
from collections import defaultdict
from datetime import date
import importlib.util
import json
import posixpath
from pathlib import Path
import re
import tokenize


BASELINE = Path("ops/ci/reachable_baseline.json")
ENTRYPOINTS = Path("ops/ci/ENTRYPOINTS.json")
BOUNDED_WORKER = Path("ops/bounded_worker")
MODULE = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
MODULE_NAME = re.compile(MODULE)
PYTHON_COMMAND = re.compile(r"python(?:[23](?:\.\d+)?)?")
APP = re.compile(rf"({MODULE}):{MODULE}")
MODULE_COMMAND = re.compile(rf"(?<![\w./-])-m\s+['\"]?({MODULE})(?![\w./-])")
TEXT_APP = re.compile(rf"(?<![\w./-])({MODULE}):{MODULE}(?![\w./-])")
CONFIG_MODULE = re.compile(
    rf"""(?<![\w.-])(?:module|entrypoint)['"]?\s*[:=]\s*['"]?({MODULE})(?![\w./-])"""
)
TEXT_PATH = re.compile(r"(?<![\w./-])(?:[\w.@+-]*/)*[\w.@+-]+\.py(?![\w./-])")
CONFIG_SUFFIXES = {".cfg", ".conf", ".env", ".ini", ".json", ".toml", ".yaml", ".yml"}
DEPLOY_SUFFIXES = {".service", ".timer", ".sh", ".bash", ".zsh"}


def is_test(path):
    return (
        "tests" in path.parts
        or path.name.startswith("test_")
        or path.name.endswith("_test.py")
    )


def is_candidate(path):
    return (
        path.suffix == ".py"
        and (path.is_relative_to("src") or path.is_relative_to(BOUNDED_WORKER))
        and path.name not in {"__init__.py", "__main__.py"}
        and not is_test(path)
    )


def is_entrypoint_text(path):
    return not is_test(path) and (
        path.is_relative_to(".github/workflows")
        or any(suffix in DEPLOY_SUFFIXES for suffix in path.suffixes)
        or (
            not path.is_relative_to("docs")
            and path.suffix in CONFIG_SUFFIXES
        )
        or (path.is_relative_to("deploy") and path.suffix != ".md")
        or path.name in {"Containerfile", "Dockerfile", "Makefile", "Procfile"}
    )


def module_name(path):
    if path.is_relative_to("src"):
        path = path.relative_to("src")
    parts = path.with_suffix("").parts
    return ".".join(parts[:-1] if path.name == "__init__.py" else parts)


def module_targets(name, modules):
    parts = name.split(".")
    for end in range(1, len(parts) + 1):
        for path in modules.get(".".join(parts[:end]), ()):
            if end == len(parts) or path.name == "__init__.py":
                yield path


def path_targets(value, caller, python_paths):
    path = Path(value)
    if path.suffix != ".py":
        return
    if not path.is_absolute():
        for base in (Path(), caller.parent):
            target = Path(posixpath.normpath(base / path))
            if target in python_paths:
                yield target
    # Installed paths can contain a repository-relative suffix.
    for prefix in ("src", "ops"):
        if prefix in path.parts:
            target = Path(*path.parts[path.parts.index(prefix):])
            if target in python_paths:
                yield target


def literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def call_argument(call, position, keyword):
    if len(call.args) > position:
        return call.args[position]
    return next((arg.value for arg in call.keywords if arg.arg == keyword), None)


def source_bindings(nodes):
    """Collect imports and simple assignments with a single binding per name."""
    bindings = defaultdict(list)
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                bindings[name].append(alias.name if alias.asname else name)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                name = alias.asname or alias.name
                value = f"{node.module}.{alias.name}" if not node.level else None
                bindings[name].append(value)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bindings[node.id].append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings[node.name].append(None)
        elif isinstance(node, ast.arg):
            bindings[node.arg].append(None)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            bindings[node.name].append(None)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bindings[node.rest].append(None)
    assigned = {
        node.targets[0].id: node.value
        for node in nodes
        if isinstance(node, ast.Assign) and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and len(bindings[node.targets[0].id]) == 1
    }
    imports = {
        name: values[0] for name, values in bindings.items()
        if len(values) == 1 and isinstance(values[0], str)
    }
    if "__import__" not in bindings:
        imports["__import__"] = "builtins.__import__"
    return imports, assigned


def qualified_name(node, imports):
    if isinstance(node, ast.Name):
        return imports.get(node.id, "")
    if isinstance(node, ast.Attribute):
        parent = qualified_name(node.value, imports)
        if parent:
            return f"{parent}.{node.attr}"
    return ""


def launch_modules(call, api, assigned, imports):
    exec_call = api in {"os.execv", "os.execve", "os.execvp", "os.execvpe"}
    if exec_call:
        argv = call_argument(call, 1, "args")
    elif api in {
        "subprocess.Popen", "subprocess.run", "subprocess.call",
        "subprocess.check_call", "subprocess.check_output",
    }:
        argv = call_argument(call, 0, "args")
    else:
        return
    if isinstance(argv, ast.Name):
        argv = assigned.get(argv.id)
    if not isinstance(argv, (ast.List, ast.Tuple)) or not argv.elts:
        return
    program = call_argument(call, 0, "path") if exec_call else argv.elts[0]
    executable = literal(program)
    if not PYTHON_COMMAND.fullmatch(Path(executable).name) and (
        qualified_name(program, imports) != "sys.executable"
    ):
        # An interpreter chosen by the launcher may have a computed path.
        if not exec_call or executable or program is None:
            return
    arguments = iter(argv.elts[1:])
    for argument in arguments:
        option = literal(argument)
        if option == "-m":
            target = next(arguments, None)
            if isinstance(target, ast.Name):
                target = assigned.get(target.id)
            pending = [target]
            while pending:
                choice = pending.pop()
                if isinstance(choice, ast.IfExp):
                    pending.extend((choice.body, choice.orelse))
                elif MODULE_NAME.fullmatch(literal(choice)):
                    yield literal(choice)
            return
        if option in {"-W", "-X", "--check-hash-based-pycs"}:
            next(arguments, None)
        elif not option.startswith("-") or option in {"-", "-c", "--"}:
            return


def resolve_module(name, package):
    if not name.startswith("."):
        return name
    try:
        return importlib.util.resolve_name(name, package)
    except ImportError:
        return ""


def dynamic_modules(call, name, package):
    keyword = "mod_name" if name == "run_module" else "name"
    target = literal(call_argument(call, 0, keyword))
    if name == "import_module":
        argument = call_argument(call, 1, "package")
        target_package = literal(argument)
        if isinstance(argument, ast.Name) and argument.id == "__package__":
            target_package = package
        target = resolve_module(target, target_package)
    if name == "__import__":
        level = call_argument(call, 4, "level")
        if level is not None:
            if not isinstance(level, ast.Constant) or type(level.value) is not int:
                return
            if level.value < 0 or level.value > package.count(".") + 1:
                return
            target = resolve_module("." * level.value + target, package)
        members = call_argument(call, 3, "fromlist")
        if target and isinstance(members, (ast.List, ast.Tuple)):
            for member in members.elts:
                if attribute := literal(member):
                    yield f"{target}.{attribute}"
    if target:
        yield target


def python_references(tree, package):
    """Yield literal module names and paths referenced by this source file."""
    nodes = list(ast.walk(tree))
    imports, assigned = source_bindings(nodes)
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield "module", alias.name
        elif isinstance(node, ast.ImportFrom):
            name = resolve_module("." * node.level + (node.module or ""), package)
            if name:
                yield "module", name
                for alias in node.names:
                    yield "module", f"{name}.{alias.name}"
        elif isinstance(node, ast.Call):
            api = qualified_name(node.func, imports)
            if api in {"importlib.import_module", "builtins.__import__", "runpy.run_module"}:
                for target in dynamic_modules(node, api.rsplit(".", 1)[1], package):
                    yield "module", target
            elif api == "importlib.util.spec_from_file_location":
                yield "path", literal(call_argument(node, 1, "location"))
            elif api == "runpy.run_path":
                yield "path", literal(call_argument(node, 0, "path_name"))
            for target in launch_modules(node, api, assigned, imports):
                yield "module", target
                yield "module", f"{target}.__main__"
        elif isinstance(node, ast.Constant):
            value = literal(node)
            if match := APP.fullmatch(value):
                yield "module", match[1]


def read_records(root, manifest):
    source = root / manifest
    if not source.exists():
        return set()
    records = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise ValueError(f"{manifest}: expected a list of records")
    seen = set()
    for record in records:
        if not isinstance(record, dict) or set(record) != {"file", "reason", "owner", "expiry"}:
            raise ValueError(f"{manifest}: expected file, reason, owner and expiry")
        if not all(isinstance(value, str) and value.strip() for value in record.values()):
            raise ValueError(f"{manifest}: record fields must be nonempty strings")
        path = Path(record["file"])
        if path.is_absolute() or ".." in path.parts or path in seen:
            raise ValueError(f"{manifest}: invalid or duplicate path {path}")
        if date.fromisoformat(record["expiry"]) <= date.today():
            raise ValueError(f"{manifest}: {path} expired on {record['expiry']}")
        seen.add(path)
    return seen


def unreached_paths(root, paths, explicit_roots=()):
    python_paths = {
        path for path in paths
        if path.suffix == ".py" and not is_test(path) and (
            path.is_relative_to("ops") or path.is_relative_to("src")
        )
    }
    modules = defaultdict(set)
    for path in python_paths:
        modules[module_name(path)].add(path)

    pending = set(explicit_roots)
    for path in python_paths:
        if path.name == "__main__.py" or (
            path.is_relative_to("ops") and not path.is_relative_to(BOUNDED_WORKER)
        ):
            pending.add(path)
    # The manifests describe findings and operator overrides. Their filenames
    # are not launch references.
    for path in filter(is_entrypoint_text, paths - python_paths - {BASELINE, ENTRYPOINTS}):
        text = "\n".join(
            line for line in (root / path).read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith(("#", ";"))
        )
        for match in MODULE_COMMAND.finditer(text):
            pending.update(module_targets(match[1], modules))
            pending.update(modules.get(f"{match[1]}.__main__", ()))
        for pattern in (TEXT_APP, CONFIG_MODULE):
            for match in pattern.finditer(text):
                pending.update(module_targets(match[1], modules))
        for match in TEXT_PATH.finditer(text):
            pending.update(path_targets(match[0], path, python_paths))

    reached = set()
    while pending:
        path = pending.pop()
        if path in reached:
            continue
        reached.add(path)
        name = module_name(path)
        pending.update(module_targets(name, modules))
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        with tokenize.open(root / path) as source:
            tree = ast.parse(source.read(), filename=str(path))
        for kind, value in python_references(tree, package):
            if kind == "module":
                pending.update(module_targets(value, modules))
            else:
                pending.update(path_targets(value, path, python_paths))

    return {path for path in python_paths - reached if is_candidate(path)}


def check(root, paths):
    explicit_roots = read_records(root, ENTRYPOINTS)
    for path in sorted(explicit_roots):
        if path not in paths or not is_candidate(path):
            raise ValueError(f"{ENTRYPOINTS}: invalid entrypoint {path}")
    baseline = read_records(root, BASELINE)
    unreached = unreached_paths(root, paths, explicit_roots)
    for path in sorted(unreached - baseline):
        yield f"Unreached Python file: {path}"
    for path in sorted(baseline - unreached):
        yield f"Stale reachability baseline: {path}"
