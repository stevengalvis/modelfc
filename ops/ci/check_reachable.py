"""Check static reachability without importing application or worker code.

Computed module names, executable paths and shell expansions are outside the
graph. Python API bindings must be unambiguous in their lexical scope. Operator
commands documented in prose and commands using a pinned install layout can be
listed in ENTRYPOINTS.json when they have no statically visible caller.
"""

import ast
from collections import ChainMap, defaultdict
from datetime import date
import importlib.util
import json
import posixpath
from pathlib import Path
import re
import shlex
import tokenize


BASELINE = Path("ops/ci/reachable_baseline.json")
ENTRYPOINTS = Path("ops/ci/ENTRYPOINTS.json")
BOUNDED_WORKER = Path("ops/bounded_worker")
MODULE = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
MODULE_NAME = re.compile(MODULE)
PYTHON_COMMAND = re.compile(r"python(?:[23](?:\.\d+)?)?")
APP = re.compile(rf"({MODULE}):{MODULE}")
CONFIG_TARGET = re.compile(
    r"""^['"]?(?:module|entrypoint|app|script)['"]?\s*[:=]\s*(.+?)\s*,?$"""
)
COMMAND_FIELD = re.compile(r"^(?:command\s*[:=]|Exec[A-Z]\w*=|RUN\s+|ENTRYPOINT\s+|CMD\s+)\s*")
SYSTEMD_EXEC_PREFIX = re.compile(r"^[-@:+!]+(?=\S)")
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
SHELL_PART = re.compile(
    r"""(?P<comment>(?<![^ \t;&|()])#.*)|"""
    r"""(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|(?!(?<![^ \t;&|()])#)[^\\'";&|()])+"""
)
APP_SERVERS = {"uvicorn", "gunicorn", "hypercorn"}
WORKFLOW_RUN = re.compile(r"^(?:-\s+)?run:\s*(.*)$")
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


FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
SCOPES = (*FUNCTIONS, ast.ClassDef, *COMPREHENSIONS)


def scope_parts(node):
    """Separate expressions evaluated in the enclosing scope from the body."""
    if isinstance(node, FUNCTIONS):
        arguments = node.args
        parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        parameters.extend(arg for arg in (arguments.vararg, arguments.kwarg) if arg)
        outer = [
            *arguments.defaults, *(arg for arg in arguments.kw_defaults if arg),
            *(arg.annotation for arg in parameters if arg.annotation),
        ]
        if isinstance(node, ast.Lambda):
            return outer, [*parameters, node.body]
        outer.extend(node.decorator_list)
        outer.extend(getattr(node, "type_params", ()))
        if node.returns:
            outer.append(node.returns)
        return outer, [*parameters, *node.body]
    if isinstance(node, ast.ClassDef):
        return [*node.bases, *node.keywords, *node.decorator_list,
                *getattr(node, "type_params", ())], node.body

    first, *rest = node.generators
    result = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
    return [first.iter], [first.target, *first.ifs, *rest, *result]


def local_nodes(body):
    for node in body:
        yield node
        if isinstance(node, SCOPES):
            outer, _ = scope_parts(node)
            yield from local_nodes(outer)
        elif not isinstance(node, ast.arg):
            yield from local_nodes(ast.iter_child_nodes(node))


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
        name: values[0] if len(values) == 1 and isinstance(values[0], str) else ""
        for name, values in bindings.items()
    }
    return imports, {name: assigned.get(name) for name in bindings}


def scoped_nodes(body, imports, assigned, *, class_body=False):
    nodes = list(local_nodes(body))
    local_imports, local_assigned = source_bindings(nodes)
    scope_imports = imports.new_child(local_imports)
    scope_assigned = assigned.new_child(local_assigned)
    for node in nodes:
        yield node, scope_imports, scope_assigned
        if isinstance(node, SCOPES):
            _, inner = scope_parts(node)
            # Methods and comprehensions do not close over class attributes.
            yield from scoped_nodes(
                inner, imports if class_body else scope_imports,
                assigned if class_body else scope_assigned,
                class_body=isinstance(node, ast.ClassDef),
            )


def qualified_name(node, imports):
    if isinstance(node, ast.Name):
        return imports.get(node.id, "")
    if isinstance(node, ast.Attribute):
        parent = qualified_name(node.value, imports)
        if parent:
            return f"{parent}.{node.attr}"
    return ""


def is_python(program, assigned, imports):
    if isinstance(program, ast.Call) and len(program.args) == 1 and not program.keywords:
        if qualified_name(program.func, imports) == "pathlib.Path" or (
            isinstance(program.func, ast.Name) and program.func.id == "str"
            and program.func.id not in imports
        ):
            program = program.args[0]
    if isinstance(program, ast.Name):
        program = assigned.get(program.id) or program
    if isinstance(program, ast.BinOp) and isinstance(program.op, ast.Div):
        # A literal final Path component identifies the executable.
        program = program.right
    if isinstance(program, ast.Call) and qualified_name(program.func, imports) == "pathlib.Path":
        program = program.args[-1] if program.args and not program.keywords else None
    return (
        qualified_name(program, imports) == "sys.executable"
        or PYTHON_COMMAND.fullmatch(Path(literal(program)).name) is not None
    )


def python_target(arguments, string):
    """Find the interpreter's module or script argument before program arguments."""
    arguments = iter(arguments)
    for argument in arguments:
        option = string(argument)
        if option == "-m":
            return "launch", next(arguments, None)
        if option in {"-W", "-X", "--check-hash-based-pycs"}:
            next(arguments, None)
        elif option == "--":
            return "path", next(arguments, None)
        elif option == "-" or option.startswith("-c"):
            break
        elif not option.startswith("-"):
            return "path", argument
    return "", None


def launch_references(call, api, assigned, imports):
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
    if not is_python(program, assigned, imports):
        return
    kind, target = python_target(argv.elts[1:], literal)
    if kind == "path":
        yield kind, literal(target)
    elif kind == "launch":
        if isinstance(target, ast.Name):
            target = assigned.get(target.id)
        pending = [target]
        while pending:
            choice = pending.pop()
            if isinstance(choice, ast.IfExp):
                pending.extend((choice.body, choice.orelse))
            elif MODULE_NAME.fullmatch(literal(choice)):
                yield kind, literal(choice)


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
    for node, imports, assigned in scoped_nodes(
        tree.body, ChainMap({"__import__": "builtins.__import__"}), ChainMap(),
    ):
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
            yield from launch_references(node, api, assigned, imports)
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


def command_references(command):
    """Recognize literal commands and their entrypoint arguments."""
    # Split shell command lists without interpreting quoted command arguments.
    for part in SHELL_PART.finditer(command):
        if part["comment"] is not None:
            break
        try:
            words = shlex.split(part[0], comments=True)
        except ValueError:
            continue
        while words and (ASSIGNMENT.match(words[0]) or words[0] in {
            "env", "exec", "command", "then", "do", "if", "elif", "!",
        }):
            words.pop(0)
        yield from argv_references(words)


def argv_references(words):
    if not words:
        return
    program, *arguments = words
    name = Path(program).name
    if PYTHON_COMMAND.fullmatch(name):
        kind, target = python_target(arguments, str)
        if kind == "launch" and target and MODULE_NAME.fullmatch(target):
            yield kind, target
        elif kind == "path" and target:
            yield kind, target
        if kind == "launch" and target in APP_SERVERS:
            name = target
            arguments = arguments[arguments.index(target) + 1:]
    elif name.endswith(".py"):
        yield "path", program
    if name in APP_SERVERS:
        for argument in arguments:
            if match := APP.fullmatch(argument):
                yield "module", match[1]


def workflow_commands(text):
    """Extract run commands from literal and folded workflow scalars."""
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        raw = lines[index]
        index += 1
        line = raw.lstrip()
        match = WORKFLOW_RUN.fullmatch(line)
        if not match:
            continue
        command = match[1]
        if header := re.fullmatch(r"([|>])([1-9][+-]?|[+-][1-9]?|)(?:\s+#.*)?\s*", command):
            parent = len(raw) - len(line) + (2 if line.startswith("- ") else 0)
            start = index
            while index < len(lines):
                content = lines[index]
                if content.strip() and len(content) - len(content.lstrip()) <= parent:
                    break
                index += 1
            block = lines[start:index]
            first = next((content for content in block if content.strip()), "")
            if not first:
                continue
            explicit = header[2].strip("+-")
            indent = parent + int(explicit) if explicit else len(first) - len(first.lstrip())
            block = [content[indent:] if content.strip() else "" for content in block]
            command = "\n".join(block)
            if header[1] == ">":
                # Fold breaks between ordinary lines. A blank line contributes
                # a newline, and more-indented lines keep their surrounding breaks.
                command = re.sub(
                    r"(?m)^([^ \t\n][^\n]*)\n(\n*)(?=[^ \t\n])",
                    lambda match: match[1] + (match[2] or " "),
                    command,
                )
        elif command.startswith("'") and command.endswith("'"):
            command = command[1:-1].replace("''", "'")
        elif command.startswith('"') and command.endswith('"'):
            try:
                command = json.loads(command)
            except json.JSONDecodeError:
                continue
        yield command


def text_references(path, text):
    workflow = path.is_relative_to(".github/workflows")
    shell = bool({".sh", ".bash", ".zsh"}.intersection(path.suffixes))
    container = path.name in {"Dockerfile", "Containerfile"}
    commands = workflow_commands(text) if workflow else (text,)
    for command in commands:
        yield from script_references(path, command, workflow, shell, container)


def strip_config_comment(value):
    """Strip an unquoted trailing comment from a config field value."""
    quote = None
    escaped = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if quote:
            if quote == '"' and char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
        elif char == "#":
            return value[:index].rstrip()
    return value.rstrip()


def heredoc_delimiters(line):
    """Return active (delimiter, strip_tabs) heredoc operators outside quotes and comments."""
    delimiters = []
    index = 0
    length = len(line)
    quote = None
    while index < length:
        char = line[index]
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\" and index + 1 < length:
                index += 2
                continue
            if char == '"':
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if char in {"'", '"'}:
            quote = char
            index += 1
            continue
        if char == "#" and (index == 0 or line[index - 1] in " \t;&|()"):
            break
        if line.startswith("<<", index):
            if index + 2 < length and line[index + 2] == "<":
                index += 3
                continue
            index += 2
            strip_tabs = False
            if index < length and line[index] == "-":
                strip_tabs = True
                index += 1
            while index < length and line[index] in " \t":
                index += 1
            word = []
            word_quote = None
            while index < length:
                ch = line[index]
                if word_quote == "'":
                    if ch == "'":
                        word_quote = None
                    else:
                        word.append(ch)
                    index += 1
                elif word_quote == '"':
                    if ch == "\\" and index + 1 < length:
                        word.append(line[index + 1])
                        index += 2
                    elif ch == '"':
                        word_quote = None
                        index += 1
                    else:
                        word.append(ch)
                        index += 1
                elif ch == "\\" and index + 1 < length:
                    word.append(line[index + 1])
                    index += 2
                elif ch in {"'", '"'}:
                    word_quote = ch
                    index += 1
                elif ch in " \t;&|()<>":
                    break
                else:
                    word.append(ch)
                    index += 1
            if word:
                delimiters.append(("".join(word), strip_tabs))
            continue
        index += 1
    return delimiters


def script_references(path, text, workflow, shell, container):
    heredocs = []
    for raw in text.replace("\\\n", "").splitlines():
        if heredocs:
            delimiter, strip_tabs = heredocs[0]
            candidate = raw.lstrip("\t") if strip_tabs else raw
            if candidate == delimiter:
                heredocs.pop(0)
            continue
        line = raw.lstrip()
        if not line or line.startswith(("#", ";")):
            continue
        if not (workflow or shell) and (match := COMMAND_FIELD.match(line)):
            instruction = match[0].strip()
            line = line[match.end():]
            if instruction.startswith("Exec") and instruction.endswith("="):
                line = SYSTEMD_EXEC_PREFIX.sub("", line, count=1)
            if container and instruction in {"RUN", "ENTRYPOINT", "CMD"} and line.startswith("["):
                try:
                    words = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(words, list) and all(isinstance(word, str) for word in words):
                    yield from argv_references(words)
                continue
        elif not (workflow or shell):
            if match := CONFIG_TARGET.fullmatch(line):
                target = strip_config_comment(match[1]).rstrip(",").strip().strip("'\"")
                if app := APP.fullmatch(target):
                    yield "module", app[1]
                elif target.endswith(".py"):
                    yield "path", target
                elif MODULE_NAME.fullmatch(target):
                    yield "module", target
            if not path.is_relative_to("deploy") and path.name != "Makefile":
                continue

        heredocs.extend(heredoc_delimiters(line))
        yield from command_references(line)


def add_reference(pending, kind, value, caller, modules, python_paths):
    if kind == "path":
        pending.update(path_targets(value, caller, python_paths))
    else:
        pending.update(module_targets(value, modules))
        if kind == "launch":
            pending.update(modules.get(f"{value}.__main__", ()))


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
        for kind, value in text_references(path, (root / path).read_text(encoding="utf-8")):
            add_reference(pending, kind, value, path, modules, python_paths)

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
            add_reference(pending, kind, value, path, modules, python_paths)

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
