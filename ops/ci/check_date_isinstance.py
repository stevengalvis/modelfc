"""Flag direct date isinstance checks without a same-subject datetime guard.

This is a syntactic check of boolean expressions and local statement guards
(early-exit ``if isinstance(x, datetime): return/raise/break/continue`` and
``if isinstance(x, datetime): ... else/elif ...`` branches). It recognizes bare
and datetime-qualified type names and does not resolve imports. Guards can
match names and attribute chains rooted in names. Attribute reads are assumed
to be stable unless the root name or guarded attribute path is rebound between
the guard and the date check.
"""

import ast
import tokenize


def _isinstance_subject(node, type_name):
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "isinstance"
        and len(node.args) == 2
        and not node.keywords
    ):
        return None

    subject, type_expr = node.args
    if isinstance(type_expr, ast.Name) and type_expr.id == type_name:
        return subject
    if (
        isinstance(type_expr, ast.Attribute)
        and isinstance(type_expr.value, ast.Name)
        and type_expr.value.id == "datetime"
        and type_expr.attr == type_name
    ):
        return subject
    return None


def _subject_path(node):
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute):
        base = _subject_path(node.value)
        if base is not None:
            return (*base, node.attr)
    return None


def _forced_by_datetime(node, subject, outcome):
    """Whether a same-subject datetime forces the requested boolean outcome."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _forced_by_datetime(node.operand, subject, not outcome)
    if isinstance(node, ast.BoolOp):
        combine = all if isinstance(node.op, ast.And) == outcome else any
        return combine(_forced_by_datetime(value, subject, outcome) for value in node.values)
    return outcome and _subject_path(_isinstance_subject(node, "datetime")) == subject


def _rebinds(node, name):
    return any(
        isinstance(child, ast.NamedExpr) and child.target.id == name
        for child in ast.walk(node)
    )


def _node_rebinds_subject(node, subject):
    root_name = subject[0]
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del)) and child.id == root_name:
            return True
        if isinstance(child, ast.Attribute) and isinstance(child.ctx, (ast.Store, ast.Del)):
            path = _subject_path(child)
            if path is not None and path == subject[:len(path)]:
                return True
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and child.name == root_name:
            return True
        if isinstance(child, ast.ExceptHandler) and child.name == root_name:
            return True
        if isinstance(child, (ast.Import, ast.ImportFrom)):
            for alias in child.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                if bound == root_name:
                    return True
    return False


def _stmt_always_exits(stmt):
    if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
        return True
    if isinstance(stmt, ast.If) and stmt.orelse:
        return _block_always_exits(stmt.body) and _block_always_exits(stmt.orelse)
    return False


def _block_always_exits(stmts):
    return any(_stmt_always_exits(stmt) for stmt in stmts)


def _containing_block(parent, stmt):
    for attr in ("body", "orelse", "finalbody"):
        block = getattr(parent, attr, None)
        if isinstance(block, list) and stmt in block:
            return attr, block
    return None, None


def _has_boolean_guard(node, subject, parents):
    # For a datetime, the date check starts true. Track that polarity through
    # negations and look for a sibling that blocks it from determining the result.
    outcome = True
    while (parent := parents.get(node)) is not None:
        if _rebinds(node, subject[0]):
            break
        if isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not):
            outcome = not outcome
        elif isinstance(parent, ast.BoolOp):
            if isinstance(parent.op, ast.And) == outcome:
                index = parent.values.index(node)
                for siblings in (reversed(parent.values[:index]), parent.values[index + 1:]):
                    for sibling in siblings:
                        if _rebinds(sibling, subject[0]):
                            break
                        if _forced_by_datetime(sibling, subject, not outcome):
                            return True
        else:
            break
        node = parent
    return False


def _has_statement_guard(node, subject, parents):
    current = node
    while not isinstance(current, ast.stmt):
        parent = parents.get(current)
        if parent is None:
            return False
        if isinstance(parent, ast.Lambda):
            return False
        current = parent

    while current is not None:
        parent = parents.get(current)
        if parent is None:
            return False

        attr, block = _containing_block(parent, current)
        if block is not None:
            idx = block.index(current)
            rebound = False
            for prev in reversed(block[:idx]):
                if (
                    isinstance(prev, ast.If)
                    and not _rebinds(prev.test, subject[0])
                    and _forced_by_datetime(prev.test, subject, True)
                    and _block_always_exits(prev.body)
                    and not any(_node_rebinds_subject(stmt, subject) for stmt in prev.orelse)
                ):
                    return True
                if _node_rebinds_subject(prev, subject):
                    rebound = True
                    break
            if rebound:
                return False
            if (
                attr == "orelse"
                and isinstance(parent, ast.If)
                and not _rebinds(parent.test, subject[0])
                and _forced_by_datetime(parent.test, subject, True)
            ):
                return True

        if isinstance(parent, (ast.For, ast.AsyncFor)) and _node_rebinds_subject(parent.target, subject):
            return False
        if isinstance(parent, (ast.With, ast.AsyncWith)):
            if any(item.optional_vars is not None and _node_rebinds_subject(item.optional_vars, subject) for item in parent.items):
                return False
        if isinstance(parent, ast.ExceptHandler) and parent.name == subject[0]:
            return False
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            return False
        current = parent
    return False


def _has_guard(node, subject, parents):
    return _has_boolean_guard(node, subject, parents) or _has_statement_guard(node, subject, parents)


def check(root, tracked_paths):
    for path in sorted(tracked_paths):
        if path.suffix != ".py" or path.parts[0] not in {"src", "ops"}:
            continue
        with tokenize.open(root / path) as source:
            tree = ast.parse(source.read(), filename=str(path))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            date_subject = _isinstance_subject(node, "date")
            if date_subject is None:
                continue
            subject = _subject_path(date_subject)
            if subject is None or not _has_guard(node, subject, parents):
                yield f"{path}:{node.lineno}: date isinstance check needs a same-subject datetime exclusion"
