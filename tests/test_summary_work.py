from unittest.mock import patch

from codebase_knowledge.index import CodeIndex


def test_summary_builds_each_inventory_once_and_keeps_status_counts():
    index = CodeIndex()
    index.add_file("Lookup.java", "package a; interface Lookup { int count(); }")
    index.add_file("Lookup.xml", '<mapper namespace="a.Lookup"><select id="count">select 1</select></mapper>')
    index.add_file("Empty.py", "")
    relations = index.relations()
    with patch.object(index, "types", wraps=index.types) as types, patch.object(
        index, "_statement_links", wraps=index._statement_links
    ) as mapper_links:
        summary = index.summary()
    assert summary["types"] == 1
    assert summary["exact_relations"] == sum(row["status"] == "exact" for row in relations)
    assert summary["inferred_relations"] == sum(row["status"] == "inferred" for row in relations)
    types.assert_called_once_with()
    mapper_links.assert_called_once_with()
