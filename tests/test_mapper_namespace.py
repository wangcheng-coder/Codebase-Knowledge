from codebase_knowledge.index import CodeIndex


def test_only_matching_java_namespace_supplies_methods():
    index = CodeIndex()
    index.add_file("a/Lookup.java", "package a; interface Lookup { int valid(); }")
    index.add_file("b/Lookup.java", "package b; interface Lookup { int wrong(); }")
    index.add_file("Lookup.py", "class Lookup:\n    def wrong(self): pass")
    for ns in ("a.Lookup", "b.Lookup", "c.Lookup"):
        index.add_file(ns + ".xml", f'<mapper namespace="{ns}"><select id="valid">select 1</select>'
                       '<select id="wrong">select 1</select></mapper>')
    result = {(r["path"], r["target"]) for r in index.relations() if r["kind"] == "maps"}
    assert result == {("a.Lookup.xml", "valid"), ("b.Lookup.xml", "wrong")}


def test_duplicate_qualified_java_type_is_not_an_exact_link():
    index = CodeIndex()
    for path in ("main/Lookup.java", "test/Lookup.java"):
        index.add_file(path, "package a; interface Lookup { int load(); }")
    index.add_file("a.xml", '<mapper namespace="a.Lookup"><select id="load">select 1</select></mapper>')
    assert not any(r["kind"] == "maps" for r in index.relations())
