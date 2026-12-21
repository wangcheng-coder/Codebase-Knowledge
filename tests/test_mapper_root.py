from codebase_knowledge.index import CodeIndex


def test_other_root_ending_in_mapper_cannot_create_table_relations():
    index = CodeIndex()
    index.add_file("NotMapper.xml", '<roadmapper><select id="load">SELECT x FROM orders</select></roadmapper>')
    assert not index.files[0]["parsed"]
    assert index.issues
    assert not index.relations()


def test_namespaced_mapper_still_indexes_statements():
    index = CodeIndex()
    index.add_file("Orders.xml", '<m:mapper xmlns:m="urn:test"><m:select id="load">SELECT x FROM orders</m:select></m:mapper>')
    assert index.files[0]["parsed"]
    assert any(r["target"] == "orders" for r in index.relations())
