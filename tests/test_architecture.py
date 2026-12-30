"""The dependency rules of docs/ARCHITECTURE.md, checked against the source.

Everything here reads the code with `ast`; nothing is imported or run. Imports
inside functions count too: a lazy import hides a dependency, it does not
remove it.
"""
import ast
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PACKAGES = ("daemon", "designer", "schema", "tools", "ui")

# package -> the other first-party packages it may import.
ALLOWED = {
    "schema": set(),
    "daemon": set(),
    "ui": set(),
    "designer": {"schema", "ui", "daemon"},
    "tools": {"schema", "ui", "daemon", "designer"},
}

# Developer tools that sit in a low package but look at the whole product.
EXEMPT = {"ui/widget_catalog.py"}

# Pure data and algorithms: usable by the generators and the CLI without Qt.
QT_FREE = ("designer/model/", "designer/generators/")

# A new module stays under MAX_LINES. The files below were over it when the
# rule was written; each number is a ceiling that may only be lowered. When a
# file shrinks well below its ceiling, lower it. Do not raise one to make this
# test pass: move code out instead.
MAX_LINES = 1000
CEILINGS = {
    "tools/hmi_deployer/mainwindow.py": 2850,
    "tools/hmi_deployer/ai_tab.py": 3400,
    "designer/ui/designer_workspace.py": 2950,
    "designer/layout/compiler.py": 2500,
    "daemon/hmi_hwd.py": 2500,
    "tools/hmi_deployer/ai_generator.py": 2250,
    "designer/layout/reference.py": 1950,
    "designer/canvas/widget_previews.py": 1600,
    "tools/hmi_deployer/ai_design.py": 1350,
    "tools/hmi_deployer/taglab.py": 1250,
    "ui/python/fx/avatar.py": 1200,
    "ui/python/shadcn.py": 1150,
    "tools/hmi_deployer/qt_runtime.py": 1150,
    "tools/hmi_deployer/native_preview.py": 1150,
    "daemon/tagsim.py": 1100,
}


def sources():
    """Repo-relative paths of the first-party Python files, tests excluded."""
    for package in PACKAGES:
        for base, dirs, names in os.walk(os.path.join(ROOT, package)):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", "tests")]
            for name in names:
                if name.endswith(".py"):
                    yield os.path.relpath(os.path.join(base, name), ROOT).replace(os.sep, "/")


def imports(path):
    """(line, dotted module) for every absolute import in a file."""
    with open(os.path.join(ROOT, path), encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            yield node.lineno, node.module


class ArchitectureTests(unittest.TestCase):
    def test_packages_only_import_downwards(self):
        wrong = []
        for path in sources():
            package = path.split("/")[0]
            if path in EXEMPT:
                continue
            for line, module in imports(path):
                target = module.split(".")[0]
                if target in PACKAGES and target != package and target not in ALLOWED[package]:
                    wrong.append(f"{path}:{line} imports {module}")
        self.assertEqual(wrong, [], "see 'Dependency rules' in docs/ARCHITECTURE.md")

    def test_the_model_and_the_generators_do_not_need_qt(self):
        wrong = [f"{path}:{line} imports {module}"
                 for path in sources() if path.startswith(QT_FREE)
                 for line, module in imports(path) if module.startswith("PySide6")]
        self.assertEqual(wrong, [])

    def test_files_do_not_outgrow_their_ceiling(self):
        wrong = []
        for path in sources():
            with open(os.path.join(ROOT, path), encoding="utf-8") as handle:
                count = sum(1 for _ in handle)
            ceiling = CEILINGS.get(path, MAX_LINES)
            if count > ceiling:
                wrong.append(f"{path}: {count} lines, ceiling {ceiling}")
        self.assertEqual(wrong, [], "move code out rather than raising the ceiling")

    def test_every_ceiling_names_a_file(self):
        missing = [path for path in CEILINGS if not os.path.isfile(os.path.join(ROOT, path))]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
