"""Flag direct date isinstance checks without a same-subject datetime guard.

This is a syntactic check of boolean expressions. It recognizes the bare and
datetime-qualified type names and does not resolve imports or track control flow.
Guards can match names and attribute chains rooted in names. Attribute reads
are assumed to be stable within the expression. A possible assignment to the
root name between checks prevents a match.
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


def _has_guard(node, subject, parents):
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
