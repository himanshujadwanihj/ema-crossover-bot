import ast
import builtins
import importlib
import os
import py_compile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CORE_MODULES = [
    "config",
    "state",
    "indicators",
    "market_cache",
    "signal_analyser",
    "fetcher",
    "pullback_tracker",
    "executor",
    "main",
    "scanner_engines",
    "telegram_bot",
    "filter_bot",
    "admin_panel",
    "user_prefs",
    "channel_manager",
    "message_sync",
    "paper_trader",
    "web_dashboard",
    "dynamic_config",
]

BUILTIN_NAMES = set(dir(builtins)) | {"__file__", "__name__", "__package__", "__doc__", "__spec__"}


def _collect_target_names(node, out_set):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            out_set.add(sub.id)


def _collect_local_bindings(stmts):
    """Collects all names bound in a scope body (not crossing into inner def/class/lambda bodies)."""
    bound = set()
    stack = list(stmts)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound.add(alias.asname or alias.name.split(".")[0])
            continue
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    bound.add(alias.asname or alias.name)
            continue
        if isinstance(node, ast.Global):
            # Declared global, not necessarily bound here unless assigned
            continue
        if isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if hasattr(node, "targets") else [node.target]
            for t in targets:
                _collect_target_names(t, bound)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _collect_target_names(node.target, bound)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars:
                    _collect_target_names(item.optional_vars, bound)
        elif isinstance(node, ast.NamedExpr):
            bound.add(node.target.id)
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                stack.append(child)
    return bound


class ScopeUndefinedNameChecker(ast.NodeVisitor):
    """Checks reachable AST nodes for references to undefined symbols (missing imports / typos)."""

    def __init__(self, filename: str):
        self.filename = filename
        # Each frame is (names_set, is_class_scope); per Python LEGB, functions skip class scopes.
        self.env_stack = [(set(BUILTIN_NAMES), False)]
        self.in_func_depth = 0
        self.errors = []

    def _is_defined(self, name: str) -> bool:
        for names, is_class in reversed(self.env_stack):
            if self.in_func_depth > 0 and is_class:
                continue
            if name in names:
                return True
        return False

    def _visit_stmt_block(self, stmts):
        for stmt in stmts:
            self.visit(stmt)
            # Stop checking unreachable dead statements after unconditional return/raise
            if isinstance(stmt, (ast.Return, ast.Raise)):
                break

    def visit_Module(self, node):
        mod_defs = _collect_local_bindings(node.body)
        self.env_stack.append((mod_defs, False))
        self._visit_stmt_block(node.body)
        self.env_stack.pop()

    def _visit_func(self, node):
        for dec in node.decorator_list:
            self.visit(dec)
        for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
            self.visit(d)
        arg_names = {
            a.arg for a in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs)
        }
        if node.args.vararg:
            arg_names.add(node.args.vararg.arg)
        if node.args.kwarg:
            arg_names.add(node.args.kwarg.arg)
        local_defs = arg_names | _collect_local_bindings(node.body)
        self.env_stack.append((local_defs, False))
        self.in_func_depth += 1
        try:
            self._visit_stmt_block(node.body)
        finally:
            self.in_func_depth -= 1
            self.env_stack.pop()

    def visit_FunctionDef(self, node):
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node):
        self._visit_func(node)

    def visit_ClassDef(self, node):
        for dec in node.decorator_list:
            self.visit(dec)
        for b in node.bases:
            self.visit(b)
        for kw in node.keywords:
            self.visit(kw.value)
        cls_defs = _collect_local_bindings(node.body)
        # Class-body assignments see cls_defs; methods inside skip is_class=True via LEGB.
        saved_depth = self.in_func_depth
        self.in_func_depth = 0
        self.env_stack.append((cls_defs, True))
        try:
            self._visit_stmt_block(node.body)
        finally:
            self.env_stack.pop()
            self.in_func_depth = saved_depth

    def visit_Lambda(self, node):
        for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
            self.visit(d)
        arg_names = {
            a.arg for a in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs)
        }
        if node.args.vararg:
            arg_names.add(node.args.vararg.arg)
        if node.args.kwarg:
            arg_names.add(node.args.kwarg.arg)
        self.env_stack.append((arg_names, False))
        self.in_func_depth += 1
        try:
            self.visit(node.body)
        finally:
            self.in_func_depth -= 1
            self.env_stack.pop()

    def _visit_comp(self, node, extra_exprs):
        # First generator iter is evaluated in enclosing scope
        comp_vars = set()
        for idx, gen in enumerate(node.generators):
            if idx == 0:
                self.visit(gen.iter)
                _collect_target_names(gen.target, comp_vars)
                self.env_stack.append((comp_vars, False))
            else:
                self.visit(gen.iter)
                _collect_target_names(gen.target, comp_vars)
            for cond in gen.ifs:
                self.visit(cond)
        for expr in extra_exprs:
            self.visit(expr)
        if node.generators:
            self.env_stack.pop()

    def visit_ListComp(self, node):
        self._visit_comp(node, [node.elt])

    def visit_SetComp(self, node):
        self._visit_comp(node, [node.elt])

    def visit_GeneratorExp(self, node):
        self._visit_comp(node, [node.elt])

    def visit_DictComp(self, node):
        self._visit_comp(node, [node.key, node.value])

    def visit_If(self, node):
        self.visit(node.test)
        self._visit_stmt_block(node.body)
        self._visit_stmt_block(node.orelse)

    def visit_Try(self, node):
        self._visit_stmt_block(node.body)
        for handler in node.handlers:
            if handler.type:
                self.visit(handler.type)
            self._visit_stmt_block(handler.body)
        self._visit_stmt_block(node.orelse)
        self._visit_stmt_block(node.finalbody)

    def visit_For(self, node):
        self.visit(node.iter)
        self.visit(node.target)
        self._visit_stmt_block(node.body)
        self._visit_stmt_block(node.orelse)

    def visit_AsyncFor(self, node):
        self.visit_For(node)

    def visit_While(self, node):
        self.visit(node.test)
        self._visit_stmt_block(node.body)
        self._visit_stmt_block(node.orelse)

    def visit_With(self, node):
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars:
                self.visit(item.optional_vars)
        self._visit_stmt_block(node.body)

    def visit_AsyncWith(self, node):
        self.visit_With(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load) and not self._is_defined(node.id):
            self.errors.append(f"{self.filename}:L{node.lineno}: undefined name '{node.id}'")


class TestStaticIntegrity(unittest.TestCase):
    def test_all_root_python_files_compile(self):
        py_files = [
            f for f in sorted(os.listdir(REPO_ROOT))
            if f.endswith(".py") and os.path.isfile(os.path.join(REPO_ROOT, f))
        ]
        self.assertGreater(len(py_files), 10)
        for fn in py_files:
            full = os.path.join(REPO_ROOT, fn)
            py_compile.compile(full, doraise=True)

    def test_no_undefined_names_in_core_modules(self):
        all_errors = []
        for mod in CORE_MODULES:
            path = os.path.join(REPO_ROOT, f"{mod}.py")
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=path)
            checker = ScopeUndefinedNameChecker(f"{mod}.py")
            checker.visit(tree)
            all_errors.extend(checker.errors)
        self.assertEqual(all_errors, [], f"Undefined names detected:\n" + "\n".join(all_errors))

    def test_runtime_core_modules_import_cleanly(self):
        for mod in ["config", "state", "indicators", "market_cache", "signal_analyser", "fetcher", "pullback_tracker", "executor", "main"]:
            imported = importlib.import_module(mod)
            self.assertIsNotNone(imported)

    def test_checker_catches_missing_import(self):
        sample = "def f():\n    return unimported_helper()\n"
        checker = ScopeUndefinedNameChecker("sample.py")
        checker.visit(ast.parse(sample))
        self.assertEqual(len(checker.errors), 1)
        self.assertIn("unimported_helper", checker.errors[0])


if __name__ == "__main__":
    unittest.main()
