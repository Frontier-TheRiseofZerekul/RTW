"""Export RTA's decision surfaces from an exact Git tree, without starting RTA."""
import argparse
import ast
import csv
import io
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_PREFIX = "mob-sweeper/"
SCOPED_CALLS = {
    "action_allowed", "add_argument", "add_mutually_exclusive_group", "check_control", "compare_digest",
    "error", "exit", "getenv", "globs", "getmember", "getmembers", "input", "is_current_frame", "locking",
    "_sleep", "join", "nap", "nap_until_work", "poll", "range", "runner_lock", "set_defaults", "sleep", "tap", "swipe",
    "validate_config", "validate_plan", "wait", "wait_for", "wait_for_screen", "watch_screen",
}
LIMIT_KW = {"default", "limit", "maxlen", "max_attempts", "required", "timeout"}
CPP_CONTROL = re.compile(
    r"\b(?:if|else|switch|case|default|while|for|catch|return|continue|break|throw|"
    r"HRESULT|FAILED|SUCCEEDED|assert|static_assert)\b|std::chrono|deadline|timeout|"
    r"constexpr|^\s*#(?:if|else|endif)"
)
SHELL_COMMENT = re.compile(r"^\s*(?:#|::|rem(?:\s|$))", re.I)


def git(*args):
    return subprocess.check_output(("git", "-C", str(ROOT), *args), encoding="utf-8")


def one_line(statement):
    return " ".join(statement.split())


def render(node):
    return "" if node is None else one_line(ast.unparse(node))


def runtime_file(path):
    if not path.startswith(RUNTIME_PREFIX):
        return False
    relative = Path(path.removeprefix(RUNTIME_PREFIX))
    return (
        relative.suffix == ".py" and relative.parent == Path(".") and
        not relative.name.startswith(("test_", "benchmark_"))
        or relative.suffix in {".bat", ".cmd", ".ps1", ".cpp", ".h"}
        or relative.name in {"config.example.json", "plan.example.json", "plan.expanded.example.json",
                             "requirements.txt", "troop_catalog.test5.json"}
    )


class Inventory(ast.NodeVisitor):
    def __init__(self, path, source):
        self.path = path
        self.source = source
        self.scope = []
        self.conditions = []
        self.rows = []

    def add(self, node, kind, trigger, effect="", *, line=None):
        self.rows.append((self.path, line or node.lineno, getattr(node, "col_offset", 0) + 1,
                          ".".join(self.scope) or "<module>", kind, trigger, effect))

    def visit_ClassDef(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node):
        self.scope.append(node.name)
        for arg, default in zip([*node.args.posonlyargs, *node.args.args][-len(node.args.defaults):],
                                node.args.defaults):
            self.add(default, "default", arg.arg, render(default))
        for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
            if default is not None:
                self.add(default, "default", arg.arg, render(default))
        prior = self.conditions
        self.conditions = []
        self.generic_visit(node)
        self.conditions = prior
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def branch(self, body, condition):
        self.conditions.append(condition)
        for node in body:
            self.visit(node)
        self.conditions.pop()

    def visit_If(self, node):
        condition = render(node.test)
        self.add(node, "if", condition, statement_heads(node.body))
        self.visit(node.test)
        self.branch(node.body, condition)
        self.branch(node.orelse, f"else: {condition}")

    def visit_While(self, node):
        condition = render(node.test)
        self.add(node, "while", condition, statement_heads(node.body))
        self.visit(node.test)
        self.branch(node.body, condition)
        self.branch(node.orelse, f"while exhausted: {condition}")

    def visit_For(self, node):
        iteration = f"{render(node.target)} in {render(node.iter)}"
        self.add(node, "iteration", iteration, statement_heads(node.body))
        self.visit(node.iter)
        self.branch(node.body, iteration)
        self.branch(node.orelse, f"iteration exhausted: {iteration}")

    visit_AsyncFor = visit_For

    def visit_IfExp(self, node):
        self.add(node, "conditional expression", render(node.test),
                 f"{render(node.body)} | else {render(node.orelse)}")
        self.generic_visit(node)

    def visit_comprehension(self, node):
        for predicate in node.ifs:
            self.add(predicate, "collection filter", render(predicate), f"iterate {render(node.iter)}")
        self.generic_visit(node)

    def visit_BoolOp(self, node):
        self.add(node, "short-circuit expression", render(node))
        self.generic_visit(node)

    def visit_Compare(self, node):
        self.add(node, "comparison", render(node))
        self.generic_visit(node)

    def visit_Match(self, node):
        for case in node.cases:
            rule = render(case.pattern)
            if case.guard is not None:
                rule += f" if {render(case.guard)}"
            self.add(case.pattern, "match", f"{render(node.subject)}: {rule}", statement_heads(case.body))
        self.generic_visit(node)

    def visit_Try(self, node):
        self.add(node, "try", "protected statements", statement_heads(node.body))
        if node.finalbody:
            self.add(node.finalbody[0], "finally", "protected statements exited", statement_heads(node.finalbody))
        self.generic_visit(node)

    visit_TryStar = visit_Try

    def visit_With(self, node):
        self.add(node, "context manager", ", ".join(render(item.context_expr) for item in node.items),
                 statement_heads(node.body))
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_ExceptHandler(self, node):
        handler = render(node.type) or "any exception"
        self.add(node, "exception", handler, statement_heads(node.body))
        self.branch(node.body, f"except {handler}")

    def exit(self, node):
        self.add(node, type(node).__name__.lower(), " / ".join(self.conditions), render(node))
        self.generic_visit(node)

    visit_Return = visit_Raise = visit_Assert = visit_Continue = visit_Break = exit

    def visit_Assign(self, node):
        for target in node.targets:
            label = render(target)
            if label.isupper() or re.search(r"(?:limit|budget|timeout|deadline|cutoff|retry)$", label, re.I):
                self.add(node, "setting", label, render(node.value))
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        label = render(node.target)
        if label.isupper() or re.search(r"(?:limit|budget|timeout|deadline|cutoff|retry)$", label, re.I):
            self.add(node, "setting", label, render(node.value))
        self.generic_visit(node)

    def visit_Call(self, node):
        label = render(node.func)
        short_name = label.rsplit(".", 1)[-1]
        if short_name == "get" and len(node.args) >= 2:
            self.add(node, "lookup with fallback", f"{label}({render(node.args[0])})", render(node.args[1]))
        elif short_name in SCOPED_CALLS or any(field.arg in LIMIT_KW for field in node.keywords):
            self.add(node, "guarded call", " / ".join(self.conditions), render(node))
        self.generic_visit(node)


def statement_heads(nodes):
    parts = []
    for node in nodes:
        if isinstance(node, (ast.If, ast.While)):
            parts.append(f"{type(node).__name__.lower()} {render(node.test)}")
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            parts.append(f"for {render(node.target)} in {render(node.iter)}")
        elif isinstance(node, (ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.Match)):
            parts.append(type(node).__name__.lower())
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            parts.append(f"{type(node).__name__} {node.name}")
        else:
            parts.append(render(node))
    return " | ".join(parts)


def text_rows(path, source):
    for line, text in enumerate(source.splitlines(), 1):
        native = path.endswith((".cpp", ".h"))
        if not text.strip() or (not native and SHELL_COMMENT.match(text)):
            continue
        if native and (text.lstrip().startswith("//") or not CPP_CONTROL.search(text)):
            continue
        yield (path, line, len(text) - len(text.lstrip()) + 1, "<file>",
               "native condition" if native else
               "example setting" if path.endswith(".json") else "entrypoint or dependency statement",
               "", text.strip())


def collect(revision):
    paths = [path for path in git("ls-tree", "-r", "--name-only", revision).splitlines() if runtime_file(path)]
    for path in sorted(paths):
        source = git("show", f"{revision}:{path}")
        if path.endswith(".py"):
            visitor = Inventory(path, source)
            visitor.visit(ast.parse(source, filename=path))
            yield from sorted(visitor.rows, key=lambda row: (row[1], row[2], row[4]))
        else:
            yield from text_rows(path, source)


def policy_for(row, rules):
    key = f"{row[0].removeprefix(RUNTIME_PREFIX)}:{row[3]}"
    context = " ".join(row[4:])
    return next(rule for rule in rules if re.search(rule["scope"], key)
                and re.search(rule.get("condition", ""), context))


def export(rows, rules):
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter="\t", lineterminator="\n")
    writer.writerow(("file", "line", "column", "scope", "kind", "trigger", "direct_effect", "review_family",
                     "disposition", "rationale", "effect_on_sweeping", "evidence", "regression"))
    for row in rows:
        rule = policy_for(row, rules)
        writer.writerow((*row, rule["id"], rule["disposition"], rule["basis"], rule["starvation"],
                         rule["evidence"], rule["regression"]))
    return output.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", default="HEAD", help="Git tree to audit")
    parser.add_argument("--output", type=Path, default=ROOT / "audits" / "rta-gates.tsv")
    parser.add_argument("--rules", type=Path, default=ROOT / "audits" / "rta-gate-families.json")
    parser.add_argument("--check", action="store_true", help="Check committed inventory against this Git tree")
    args = parser.parse_args()
    revision = git("rev-parse", "--verify", f"{args.revision}^{{commit}}").strip()
    rules = json.loads(args.rules.read_text(encoding="utf-8"))
    rows = list(collect(revision))
    content = export(rows, rules)
    if args.check:
        if args.output.read_text(encoding="utf-8") != content:
            parser.exit(1, "Gate inventory differs from the selected source tree\n")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("w", encoding="utf-8", newline="") as output:
            output.write(content)
    print(f"{revision} | {len(rows)} records | {len({row[0] for row in rows})} runtime files")
    print(json.dumps(dict(sorted(Counter(row[4] for row in rows).items()))))
    print(json.dumps(dict(sorted(Counter(policy_for(row, rules)["id"] for row in rows).items()))))


if __name__ == "__main__":
    main()
