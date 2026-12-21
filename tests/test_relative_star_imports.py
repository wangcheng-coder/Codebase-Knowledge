from codebase_knowledge.index import CodeIndex


def test_wildcard_imports_preserve_explicit_relative_depth_and_module():
    index = CodeIndex()
    index.add_file("app/pkg/views.py", "from x import *\nfrom .x import *\nfrom ..x import *\nfrom . import *\nfrom ... import y\n")
    rows = index.wildcard_imports()
    assert [(r["target"], r["line"]) for r in rows] == [
        ("x", 1), (".x", 2), ("..x", 3), (".", 4),
    ]
