from pathlib import Path

from fastapi.testclient import TestClient

from codebase_knowledge.api import create_app
from codebase_knowledge.index import CodeIndex, answer, context_for_task, outline

SAMPLE = """
package demo.order;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.bind.annotation.GetMapping;
@RestController
public class OrderController {
    @GetMapping("/orders")
    public String list() {
        return orderService.listOrders();
    }
}
interface OrderMapper {
    String find();
}
"""


def test_java_index_marks_calls_as_inferred():
    index = CodeIndex()
    index.add_file("src/OrderController.java", SAMPLE)
    index.add_file("src/Broken.java", "public class {")
    index.add_file("README.md", "not java")
    summary = index.summary()
    assert summary["parsed_files"] == 1
    assert summary["parse_errors"] == 1
    controller = index.find_type("OrderController")[0]
    assert controller["roles"] == ["controller"]
    assert controller["status"] == "exact"
    calls = [rel for rel in index.relations() if rel["kind"] == "calls"]
    assert calls[0]["target"] == "orderService.listOrders"
    assert calls[0]["status"] == "inferred"
    assert calls[0]["line"] == 9
    result = answer(index, "OrderController 的调用有哪些")
    assert result["certainty"] == "parsed"
    assert any("OrderController.java:6" in line for line in result["evidence"])
    unknown = answer(index, "PaymentService 在哪里")
    assert unknown["certainty"] == "unknown"
    prompt = context_for_task(index, "修改 OrderController 的列表接口")
    assert prompt["files"] == ["src/OrderController.java"]
    assert "inferred" in prompt["prompt"]


def test_api_rejects_parent_path():
    client = TestClient(create_app())
    denied = client.post("/api/scans", json={"files": [{"path": "../Secret.java", "content": "class A {}"}]})
    assert denied.status_code == 400
    created = client.post(
        "/api/scans",
        json={"files": [{"path": "src/OrderController.java", "content": SAMPLE}]},
    )
    assert created.status_code == 200
    scan_id = created.json()["id"]
    types = client.get(f"/api/scans/{scan_id}/types").json()
    assert {item["name"] for item in types} == {"OrderController", "OrderMapper"}


def test_interface_extends_is_recorded():
    index = CodeIndex()
    index.add_file(
        "src/Reader.java",
        "interface Reader extends Closeable, Readable { void read(); }",
    )
    reader = index.find_type("Reader")[0]
    assert reader["extends"] == ["Closeable", "Readable"]
    targets = [rel["target"] for rel in index.relations() if rel["kind"] == "extends"]
    assert targets == ["Closeable", "Readable"]


def test_example_project_parses():
    example = Path(__file__).resolve().parents[1] / "examples" / "spring" / "OrderController.java"
    index = CodeIndex()
    index.add_file("examples/spring/OrderController.java", example.read_text(encoding="utf-8"))
    assert index.find_type("OrderController")


ENUM = """
public enum OrderStatus implements Labelled {
    OPEN, CLOSED;
    private String note;
    public String label() { return name(); }
}
"""


def test_enum_symbols_and_outline_skip_broken_files():
    index = CodeIndex()
    index.add_file("src/OrderStatus.java", ENUM)
    index.add_file("src/Broken.java", "public class {")
    index.add_file("README.md", "not java")
    status = index.find_type("OrderStatus")[0]
    assert status["kind"] == "enum"
    assert status["status"] == "exact"
    assert status["implements"] == ["Labelled"]
    assert [item["name"] for item in status["constants"]] == ["OPEN", "CLOSED"]
    assert any(item["name"] == "note" for item in status["fields"])
    assert any(item["name"] == "label" for item in status["methods"])
    constants = index.symbols("constant")
    assert [item["name"] for item in constants] == ["OPEN", "CLOSED"]
    assert constants[0]["owner"] == "OrderStatus"
    assert constants[0]["status"] == "exact"
    assert any(item["name"] == "label" and item["kind"] == "method" for item in index.symbols("method"))
    try:
        index.symbols("package")
    except ValueError as exc:
        assert "未知符号类型" in str(exc)
    else:
        raise AssertionError("未知符号类型应被拒绝")
    text = outline(index)
    assert "enum `OrderStatus`" in text
    assert "constant `OPEN`" in text
    assert "method `label`" in text
    broken = text.split("## src/Broken.java", 1)[1]
    assert "解析失败，没有记录符号" in broken
    assert "OPEN" not in broken
    skipped = text.split("## README.md", 1)[1]
    assert "不是 Java、Python 或 Mapper XML" in skipped
    assert "OPEN" not in skipped

    client = TestClient(create_app())
    created = client.post("/api/scans", json={"files": [{"path": "src/OrderStatus.java", "content": ENUM}]})
    scan_id = created.json()["id"]
    listed = client.get(f"/api/scans/{scan_id}/symbols", params={"kind": "constant"}).json()
    assert [item["name"] for item in listed] == ["OPEN", "CLOSED"]
    page = client.get(f"/api/scans/{scan_id}/outline").json()["markdown"]
    assert "enum `OrderStatus`" in page
    denied = client.get(
        f"/api/scans/{scan_id}/symbols",
        params={"kind": "package"},
        headers={"Accept-Language": "en"},
    )
    assert denied.status_code == 400
    assert denied.json()["detail"] == "Unknown symbol kind"


SAME_FILE = """
public class OrderService {
    public void place() {
        save();
        this.note();
        helper.skip();
        missing();
    }
    public void save() {}
    public void note() {}
}
class Auditor {
    public void review() { save(); }
}
class Other {
    public void run() { save(); }
    public void save() {}
}
class Tail {
    public void finish() { ping(); }
}
class Ping {
    public void ping() {}
}
"""


def test_same_file_method_calls_become_exact_edges():
    index = CodeIndex()
    index.add_file("src/OrderService.java", SAME_FILE)
    calls = [rel for rel in index.relations() if rel["kind"] == "calls"]
    by_source = {}
    for rel in calls:
        by_source.setdefault(rel["source"], []).append(rel)

    place = {rel["target"]: rel["status"] for rel in by_source["OrderService.place"]}
    assert place["OrderService.save"] == "exact"
    assert place["OrderService.note"] == "exact"
    assert place["helper.skip"] == "inferred"
    assert place["missing"] == "inferred"
    assert "save" not in place

    review = by_source["Auditor.review"]
    assert review[0]["target"] == "save"
    assert review[0]["status"] == "inferred"

    other = by_source["Other.run"]
    assert other[0]["target"] == "Other.save"
    assert other[0]["status"] == "exact"

    finish = by_source["Tail.finish"]
    assert finish[0]["target"] == "Ping.ping"
    assert finish[0]["status"] == "exact"
    assert index.callers("ping")[0]["status"] == "exact"
    assert index.callers("skip")[0]["status"] == "inferred"
    assert index.callers("noSuch") == []

    from codebase_knowledge.index import structure

    edges = [edge for edge in structure(index)["edges"] if edge["kind"] == "calls" and edge["status"] == "exact"]
    assert {edge["target"] for edge in edges} == {"OrderService.save", "OrderService.note", "Other.save", "Ping.ping"}


PY_SAMPLE = '''
import dataclasses
from dataclasses import dataclass, field
from typing import ClassVar

@dataclass(frozen=True)
class Order:
    id: int
    name: str = "draft"
    tags: list[str] = field(default_factory=list)
    secret: ClassVar[str] = "no"
    note: "ClassVar[int]" = 1
    debug = True

    def label(self) -> str:
        return self.name

@dataclass
class Child(Order):
    extra: int

class Plain:
    id: int

@dataclasses.dataclass
class Shipment:
    code: str

@dataclass
class Empty:
    """nothing"""

def factory():
    @dataclass
    class Hidden:
        secret_field: int
        skip: InitVar[str]
'''


def test_python_dataclass_fields_are_exact_symbols():
    index = CodeIndex()
    index.add_file("src/models.py", PY_SAMPLE)
    index.add_file("src/plain_only.py", "class Plain:\n    id: int\n")
    index.add_file("src/empty.py", "")
    index.add_file("src/broken.py", "class @:\n")
    summary = index.summary()
    assert summary["parsed_files"] == 3
    assert summary["parse_errors"] == 1
    order = index.find_type("Order")[0]
    assert order["roles"] == ["dataclass"]
    assert order["annotations"] == ["dataclass"]
    assert order["status"] == "exact"
    assert [item["name"] for item in order["fields"]] == ["id", "name", "tags"]
    assert order["fields"][0]["line"] == PY_SAMPLE.splitlines().index("    id: int") + 1
    assert order["fields"][0]["status"] == "exact"
    assert index.symbols("method") == []
    child = index.find_type("Child")[0]
    assert [item["name"] for item in child["fields"]] == ["extra"]
    assert child["extends"] == "Order"
    assert index.find_type("Plain") == []
    assert index.find_type("Empty")[0]["fields"] == []
    hidden = index.find_type("Hidden")[0]
    assert [item["name"] for item in hidden["fields"]] == ["secret_field"]
    shipment = index.find_type("Shipment")[0]
    assert shipment["annotations"] == ["dataclass"]
    assert [item["name"] for item in shipment["fields"]] == ["code"]
    by_owner = {}
    for item in index.symbols("field"):
        assert item["status"] == "exact"
        by_owner.setdefault(item["owner"], []).append(item["name"])
    assert by_owner["Order"] == ["id", "name", "tags"]
    assert "secret" not in by_owner["Order"]
    assert "note" not in by_owner["Order"]
    assert "debug" not in by_owner["Order"]
    assert by_owner["Hidden"] == ["secret_field"]
    assert all(item["path"] != "src/plain_only.py" for item in index.symbols())
    extends = [rel for rel in index.relations("exact") if rel["kind"] == "extends"]
    assert extends[0]["source"] == "Child"
    assert extends[0]["target"] == "Order"
    text = outline(index)
    assert "field `id`" in text
    assert "field `extra`" in text
    assert "class `Plain`" not in text
    assert "field `secret`" not in text
    assert "method `label`" not in text
    plain = text.split("## src/plain_only.py", 1)[1]
    assert "没有解析到类型" in plain
    assert "field `id`" not in plain
    broken = text.split("## src/broken.py", 1)[1]
    assert "解析失败，没有记录符号" in broken
    assert "secret_field" not in broken
    assert index.issues[0]["path"] == "src/broken.py"

    client = TestClient(create_app())
    created = client.post(
        "/api/scans",
        json={
            "files": [
                {"path": "src/models.py", "content": PY_SAMPLE},
                {"path": "src/broken.py", "content": "class @:\n"},
            ]
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["summary"]["parsed_files"] == 1
    assert body["summary"]["parse_errors"] == 1
    scan_id = body["id"]
    listed = client.get(f"/api/scans/{scan_id}/symbols", params={"kind": "field"}).json()
    assert [item["name"] for item in listed if item["owner"] == "Order"] == ["id", "name", "tags"]
    page = client.get(f"/api/scans/{scan_id}/outline").json()["markdown"]
    assert "field `code`" in page
    assert "class `Plain`" not in page


PREFIX_JAVA = """
public class OrderService {
    private String orderId;
    public OrderService() {}
    public String findOrder() { return orderId; }
    public String id() { return "x"; }
}
class OrderNote {
    public void format() {}
}
"""

PREFIX_PYTHON = """
from dataclasses import dataclass

@dataclass
class Order:
    name: str
"""


def test_symbol_prefix_returns_only_parsed_names():
    index = CodeIndex()
    index.add_file("src/OrderService.java", PREFIX_JAVA)
    index.add_file("src/models.py", PREFIX_PYTHON)
    index.add_file("src/Broken.java", "public class {")
    index.add_file("README.md", "OrderService")
    pairs = [(item["kind"], item["name"], item["path"]) for item in index.find_symbols("Order")]
    assert pairs == [
        ("class", "OrderService", "src/OrderService.java"),
        ("constructor", "OrderService", "src/OrderService.java"),
        ("class", "OrderNote", "src/OrderService.java"),
        ("class", "Order", "src/models.py"),
    ]
    assert all(item["status"] == "exact" for item in index.find_symbols("Order"))
    assert [(item["kind"], item["name"]) for item in index.find_symbols("order")] == [("field", "orderId")]
    assert [item["name"] for item in index.find_symbols("find", "method")] == ["findOrder"]
    assert index.find_symbols("Order", "method") == []
    assert index.find_symbols("Order", "field") == []
    assert [item["name"] for item in index.find_symbols("name")] == ["name"]
    assert index.find_symbols("Missing") == []
    assert all(item["path"] not in {"src/Broken.java", "README.md"} for item in index.find_symbols("O"))
    for bad in ("", "1Order", "Order-Service", "a.b"):
        try:
            index.find_symbols(bad)
        except ValueError as exc:
            assert str(exc) == "符号前缀必须是标识符"
        else:
            raise AssertionError("非法前缀应被拒绝")
    try:
        index.find_symbols("Order", "package")
    except ValueError as exc:
        assert "未知符号类型" in str(exc)
    else:
        raise AssertionError("未知符号类型应被拒绝")

    client = TestClient(create_app())
    created = client.post(
        "/api/scans",
        json={
            "files": [
                {"path": "src/OrderService.java", "content": PREFIX_JAVA},
                {"path": "src/models.py", "content": PREFIX_PYTHON},
                {"path": "src/Broken.java", "content": "public class {"},
            ]
        },
    )
    assert created.status_code == 200
    scan_id = created.json()["id"]
    listed = client.get(f"/api/scans/{scan_id}/symbols", params={"prefix": "Order"}).json()
    assert [(item["kind"], item["name"]) for item in listed] == [
        ("class", "OrderService"),
        ("constructor", "OrderService"),
        ("class", "OrderNote"),
        ("class", "Order"),
    ]
    methods = client.get(f"/api/scans/{scan_id}/symbols", params={"prefix": "find", "kind": "method"}).json()
    assert [item["name"] for item in methods] == ["findOrder"]
    assert client.get(f"/api/scans/{scan_id}/symbols", params={"prefix": "Missing"}).json() == []
    denied = client.get(
        f"/api/scans/{scan_id}/symbols",
        params={"prefix": "1Order"},
        headers={"Accept-Language": "en"},
    )
    assert denied.status_code == 400
    assert denied.json()["detail"] == "A symbol prefix must be an identifier"
    fields = client.get(f"/api/scans/{scan_id}/symbols", params={"kind": "field"}).json()
    assert [item["name"] for item in fields] == ["orderId", "name"]


MARKERS = """
package demo;
import java.lang.Deprecated;
public class OrderService {
    @Override
    public String find() { return "a"; }
    @Deprecated
    @Override
    public void save() {}
    @java.lang.Deprecated
    public void oldName() {}
    public void keep() {}
}
"""


def test_java_method_override_and_deprecated_come_from_source():
    index = CodeIndex()
    index.add_file("src/OrderService.java", MARKERS)
    index.add_file("src/Broken.java", "public class {")
    index.add_file("README.md", "@Override")
    service = index.find_type("OrderService")[0]
    flags = {item["name"]: (item["override"], item["deprecated"]) for item in service["methods"]}
    assert flags == {
        "find": (True, False),
        "save": (True, True),
        "oldName": (False, True),
        "keep": (False, False),
    }
    assert all(item["status"] == "exact" for item in service["methods"])
    assert index.find_type("OrderService")[0]["path"] == "src/OrderService.java"
    assert all(file["path"] != "src/Broken.java" or not file.get("types") for file in index.files)
    broken = next(file for file in index.files if file["path"] == "src/Broken.java")
    assert broken["parsed"] is False
    assert broken["types"] == []
    text = outline(index)
    assert "method `find` @Override" in text
    assert "method `save` @Override @Deprecated" in text
    assert "method `oldName` @Deprecated" in text
    assert "method `keep`" in text
    assert "@Override" not in text.split("method `keep`", 1)[1].split("\n", 1)[0]
    broken_text = text.split("## src/Broken.java", 1)[1]
    assert "解析失败，没有记录符号" in broken_text
    assert "find" not in broken_text

    client = TestClient(create_app())
    created = client.post(
        "/api/scans",
        json={
            "files": [
                {"path": "src/OrderService.java", "content": MARKERS},
                {"path": "src/Broken.java", "content": "public class {"},
            ]
        },
    )
    assert created.status_code == 200
    scan_id = created.json()["id"]
    page = client.get(f"/api/scans/{scan_id}/outline").json()["markdown"]
    assert "method `save` @Override @Deprecated" in page
    assert "解析失败，没有记录符号" in page


def test_java_files_are_listed_by_import_degree():
    many = "import java.util.List;\nimport java.util.Map;\npublic class Many {}\n"
    star = "import java.util.*;\npublic class Star {}\n"
    none = "public class None {}\n"
    same = "import java.util.Set;\npublic class Same {}\n"
    index = CodeIndex()
    index.add_file("src/b/Same.java", same)
    index.add_file("src/Many.java", many)
    index.add_file("src/a/Star.java", star)
    index.add_file("src/None.java", none)
    index.add_file("src/Broken.java", "public class {")
    index.add_file("src/models.py", "import os\n")
    index.add_file("src/OrderMapper.xml", "<mapper namespace='demo.OrderMapper'></mapper>")
    rows = index.import_degrees()
    assert rows == [
        {"path": "src/Many.java", "imports": 2, "status": "exact"},
        {"path": "src/a/Star.java", "imports": 1, "status": "exact"},
        {"path": "src/b/Same.java", "imports": 1, "status": "exact"},
        {"path": "src/None.java", "imports": 0, "status": "exact"},
    ]
    assert all(row["path"].endswith(".java") for row in rows)
    assert "src/Broken.java" not in {row["path"] for row in rows}

    client = TestClient(create_app())
    created = client.post(
        "/api/scans",
        json={
            "files": [
                {"path": "src/Many.java", "content": many},
                {"path": "src/Broken.java", "content": "public class {"},
                {"path": "src/models.py", "content": "import os\n"},
            ]
        },
    )
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/imports").json()
    assert listed == [{"path": "src/Many.java", "imports": 2, "status": "exact"}]


UNCALLED = """
public class OrderService {
    public void save() { keep(); }
    public void keep() {}
    public void alone() {}
}
class Other {
    public void save() {}
    public void run() { other.save(); }
}
"""

BARE = """
public class Caller {
    public void go() { save(); }
}
"""


def test_methods_with_no_inbound_call_skip_unparsed_files():
    index = CodeIndex()
    index.add_file("src/OrderService.java", UNCALLED)
    index.add_file("src/Broken.java", "public class {")
    index.add_file("src/models.py", "def save():\n    return 1\n")
    rows = [(item["owner"], item["name"]) for item in index.uncalled_methods()]
    assert rows == [
        ("OrderService", "save"),
        ("OrderService", "alone"),
        ("Other", "save"),
        ("Other", "run"),
    ]
    assert all(item["status"] == "exact" and item["kind"] == "method" for item in index.uncalled_methods())
    assert all(item["path"] == "src/OrderService.java" for item in index.uncalled_methods())
    keep = [item for item in index.uncalled_methods() if item["name"] == "keep"]
    assert keep == []

    index.add_file("src/Caller.java", BARE)
    names = {(item["owner"], item["name"]) for item in index.uncalled_methods()}
    assert ("OrderService", "save") not in names
    assert ("Other", "save") not in names
    assert ("Caller", "go") in names
    assert ("OrderService", "alone") in names
    assert ("OrderService", "keep") not in names

    client = TestClient(create_app())
    created = client.post(
        "/api/scans",
        json={
            "files": [
                {"path": "src/OrderService.java", "content": UNCALLED},
                {"path": "src/Broken.java", "content": "public class {"},
            ]
        },
    )
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/uncalled").json()
    assert [(item["owner"], item["name"]) for item in listed] == rows


DUPLICATE = """
public class OrderService {
    public void save() {}
    public void save(String id) {}
    public void keep() {}
}
class Other {
    public void save() {}
}
interface Gate {
    void open();
}
class Solo {
    public void once() {}
    public void once(int n) {}
}
"""

REMOTE = """
public class Remote {
    public void open() {}
    public void alone() {}
}
"""


def test_duplicate_method_names_span_parsed_types_only():
    index = CodeIndex()
    index.add_file("src/a/OrderService.java", DUPLICATE)
    index.add_file("src/b/Remote.java", REMOTE)
    index.add_file("src/Broken.java", "public class {")
    index.add_file("src/models.py", "class OrderService:\n    def save(self):\n        return 1\n")
    rows = [(item["name"], item["path"], item["owner"]) for item in index.duplicate_methods()]
    assert rows == [
        ("open", "src/a/OrderService.java", "Gate"),
        ("open", "src/b/Remote.java", "Remote"),
        ("save", "src/a/OrderService.java", "OrderService"),
        ("save", "src/a/OrderService.java", "Other"),
    ]
    assert all(item["status"] == "exact" and item["kind"] == "method" for item in index.duplicate_methods())
    assert all(isinstance(item["line"], int) and item["line"] > 0 for item in index.duplicate_methods())
    names = {item["name"] for item in index.duplicate_methods()}
    assert "keep" not in names
    assert "once" not in names
    assert "alone" not in names
    assert all(item["path"] not in {"src/Broken.java", "src/models.py"} for item in index.duplicate_methods())
    save_rows = [item for item in index.duplicate_methods() if item["owner"] == "OrderService"]
    assert len(save_rows) == 1

    client = TestClient(create_app())
    created = client.post(
        "/api/scans",
        json={
            "files": [
                {"path": "src/a/OrderService.java", "content": DUPLICATE},
                {"path": "src/b/Remote.java", "content": REMOTE},
                {"path": "src/Broken.java", "content": "public class {"},
            ]
        },
    )
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/duplicates").json()
    assert [(item["name"], item["path"], item["owner"]) for item in listed] == rows


def test_frozen_dataclass_fields_follow_the_literal_flag():
    index = CodeIndex()
    index.add_file("src/models.py", PY_SAMPLE)
    index.add_file(
        "src/loose.py",
        "from dataclasses import dataclass\n@dataclass(frozen=False)\nclass Loose:\n    id: int\n",
    )
    index.add_file(
        "src/odd.py",
        "from dataclasses import dataclass\n@dataclass(frozen=1)\nclass Odd:\n    id: int\n",
    )
    index.add_file("src/broken.py", "class @:\n")
    index.add_file("src/Box.java", "public class Box {\n    private String id;\n}\n")

    order = index.find_type("Order")[0]
    assert [item["name"] for item in order["fields"]] == ["id", "name", "tags"]
    assert all(item["frozen"] is True and item["status"] == "exact" for item in order["fields"])
    assert all(item["frozen"] is False for item in index.find_type("Child")[0]["fields"])
    assert all(item["frozen"] is False for item in index.find_type("Shipment")[0]["fields"])
    assert all(item["frozen"] is False for item in index.find_type("Hidden")[0]["fields"])
    assert index.find_type("Loose")[0]["fields"][0]["frozen"] is False
    assert index.find_type("Odd")[0]["fields"][0]["frozen"] is False
    assert "frozen" not in index.find_type("Box")[0]["fields"][0]
    assert all(item["path"] != "src/broken.py" for item in index.symbols("field"))

    order_symbols = [item for item in index.symbols("field") if item["owner"] == "Order"]
    assert [item["name"] for item in order_symbols] == ["id", "name", "tags"]
    assert all(item["frozen"] is True for item in order_symbols)
    text = outline(index)
    assert "field `id` frozen" in text
    assert "field `extra` frozen" not in text
    assert "field `code` frozen" not in text

    client = TestClient(create_app())
    created = client.post("/api/scans", json={"files": [{"path": "src/models.py", "content": PY_SAMPLE}]})
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/symbols", params={"kind": "field"}).json()
    assert all(item["frozen"] is True for item in listed if item["owner"] == "Order")
    assert all(item["frozen"] is False for item in listed if item["owner"] == "Child")


def test_parsed_files_are_ranked_by_source_lines():
    index = CodeIndex()
    short = "public class Short {\n    void a() {}\n}\n"
    longer = "public class LongFile {\n    void a() {}\n    void b() {}\n    void c() {}\n}\n"
    index.add_file("src/b/LongFile.java", longer)
    index.add_file("src/a/Short.java", short)
    index.add_file("src/a/Also.java", short)
    index.add_file("src/Broken.java", "public class {")
    index.add_file("README.md", "not java\nline\n")
    index.add_file("src/empty.py", "")
    rows = index.line_ranking()
    assert [(item["path"], item["lines"]) for item in rows] == [
        ("src/b/LongFile.java", 5),
        ("src/a/Also.java", 3),
        ("src/a/Short.java", 3),
        ("src/empty.py", 0),
    ]
    assert all(item["status"] == "exact" for item in rows)
    assert all(item["path"] not in {"src/Broken.java", "README.md"} for item in rows)

    client = TestClient(create_app())
    created = client.post(
        "/api/scans",
        json={
            "files": [
                {"path": "src/b/LongFile.java", "content": longer},
                {"path": "src/Broken.java", "content": "public class {"},
                {"path": "src/a/Short.java", "content": short},
            ]
        },
    )
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/loc").json()
    assert [(item["path"], item["lines"]) for item in listed] == [
        ("src/b/LongFile.java", 5),
        ("src/a/Short.java", 3),
    ]


PRIVATE = """
public class OrderService {
    private void hidden() {}
    public void open() { hidden(); }
    private void unused() {}
    void packageVisible() {}
}
class Other {
    private void hidden() {}
    public void open() {}
}
"""


def test_unused_private_methods_skip_public_and_called_methods():
    index = CodeIndex()
    index.add_file("src/OrderService.java", PRIVATE)
    index.add_file("src/Broken.java", "public class {")
    index.add_file("src/models.py", "class Box:\n    def hidden(self):\n        return 1\n")
    rows = [(item["owner"], item["name"]) for item in index.unused_private_methods()]
    assert rows == [("OrderService", "unused"), ("Other", "hidden")]
    assert all(item["status"] == "exact" and item["kind"] == "method" for item in index.unused_private_methods())
    assert all(item["path"] == "src/OrderService.java" for item in index.unused_private_methods())
    names = {item["name"] for item in index.unused_private_methods()}
    assert "open" not in names
    assert "packageVisible" not in names
    assert "hidden" in names
    service = index.find_type("OrderService")[0]
    flags = {item["name"]: item["private"] for item in service["methods"]}
    assert flags["hidden"] is True
    assert flags["open"] is False
    assert flags["unused"] is True
    assert flags["packageVisible"] is False

    client = TestClient(create_app())
    created = client.post(
        "/api/scans",
        json={
            "files": [
                {"path": "src/OrderService.java", "content": PRIVATE},
                {"path": "src/Broken.java", "content": "public class {"},
            ]
        },
    )
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/unused-private").json()
    assert [(item["owner"], item["name"]) for item in listed] == rows


RECORDS = """
package demo;

public class Box {
    private String id;
    public String id() { return id; }
}

public record Point(int x, String name) {}

record Order(
    String id,
    int qty
) {}

record Empty() {}
"""


def test_java_record_components_are_exact_and_broken_files_add_none():
    index = CodeIndex()
    index.add_file("src/Records.java", RECORDS)
    index.add_file("src/Broken.java", "public record Point(int x) {}\npublic class {\n")
    index.add_file("src/Bad.java", "public record Point(List<String name) {}\n")
    index.add_file("src/Note.java", "public class Note {\n    String text = \"record Ghost(int z)\";\n}\n")

    point = index.find_type("Point")[0]
    point_line = RECORDS.splitlines().index("public record Point(int x, String name) {}") + 1
    assert point["kind"] == "record"
    assert point["status"] == "exact"
    assert point["line"] == point_line
    assert [(item["name"], item["line"], item["component"]) for item in point["fields"]] == [
        ("x", point_line, True),
        ("name", point_line, True),
    ]
    order = index.find_type("Order")[0]
    assert [(item["name"], item["line"]) for item in order["fields"]] == [
        ("id", RECORDS.splitlines().index("    String id,") + 1),
        ("qty", RECORDS.splitlines().index("    int qty") + 1),
    ]
    assert index.find_type("Empty")[0]["kind"] == "record"
    assert index.find_type("Empty")[0]["fields"] == []
    box = index.find_type("Box")[0]
    assert box["kind"] == "class"
    assert box["fields"][0]["name"] == "id"
    assert "component" not in box["fields"][0]
    assert [item["name"] for item in box["methods"]] == ["id"]
    assert index.find_type("Ghost") == []
    assert all(item["path"] == "src/Records.java" for item in index.symbols("record"))
    assert {item["name"] for item in index.symbols("record")} == {"Point", "Order", "Empty"}
    components = [item for item in index.symbols("field") if item.get("component") is True]
    assert {(item["owner"], item["name"]) for item in components} == {
        ("Point", "x"),
        ("Point", "name"),
        ("Order", "id"),
        ("Order", "qty"),
    }
    assert index.issues
    assert {item["path"] for item in index.issues} >= {"src/Broken.java", "src/Bad.java"}
    text = outline(index)
    assert "record `Point`" in text
    assert "component `x`" in text
    assert "record `Ghost`" not in text

    client = TestClient(create_app())
    created = client.post("/api/scans", json={"files": [{"path": "src/Records.java", "content": RECORDS}]})
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/symbols", params={"kind": "record"}).json()
    assert {item["name"] for item in listed} == {"Point", "Order", "Empty"}


def test_package_import_cycles_are_hints_from_parsed_files_only():
    index = CodeIndex()
    index.add_file(
        "src/a/Foo.java",
        "package com.a;\nimport com.b.Bar;\nimport com.b.*;\npublic class Foo {}\n",
    )
    index.add_file(
        "src/a/Also.java",
        "package com.a;\nimport com.b.Bar;\npublic class Also {}\n",
    )
    index.add_file(
        "src/b/Bar.java",
        "package com.b;\nimport com.a.Foo;\npublic class Bar {}\n",
    )
    index.add_file(
        "src/c/Solo.java",
        "package com.c;\nimport java.util.List;\nimport com.a.Foo;\npublic class Solo {}\n",
    )
    index.add_file("src/Broken.java", "package com.a;\npublic class {\n")
    index.add_file("src/Plain.java", "public class Plain {}\n")
    rows = index.package_cycles()
    assert rows == [{"packages": ["com.a", "com.b", "com.a"], "status": "hint"}]
    assert all(item["status"] == "hint" for item in rows)
    assert "com.c" not in rows[0]["packages"]
    assert "java.util" not in rows[0]["packages"]

    one_way = CodeIndex()
    one_way.add_file("src/a/Foo.java", "package com.a;\nimport com.b.Bar;\npublic class Foo {}\n")
    one_way.add_file("src/b/Bar.java", "package com.b;\npublic class Bar {}\n")
    assert one_way.package_cycles() == []

    client = TestClient(create_app())
    created = client.post(
        "/api/scans",
        json={
            "files": [
                {"path": "src/a/Foo.java", "content": "package com.a;\nimport com.b.Bar;\npublic class Foo {}\n"},
                {"path": "src/b/Bar.java", "content": "package com.b;\nimport com.a.Foo;\npublic class Bar {}\n"},
                {"path": "src/Broken.java", "content": "package com.a;\npublic class {\n"},
            ]
        },
    )
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/package-cycles").json()
    assert listed == [{"packages": ["com.a", "com.b", "com.a"], "status": "hint"}]


def test_wildcard_imports_come_only_from_parsed_files():
    java = "\n".join(
        [
            "package com.demo;",
            "import java.util.*;",
            "import java.util.List;",
            "import static java.lang.Math.*;",
            "import static java.lang.Math.PI;",
            "public class Demo {}",
            "",
        ]
    )
    index = CodeIndex()
    index.add_file("src/Demo.java", java)
    index.add_file("src/star.py", "from os.path import *\nfrom os import path\n")
    index.add_file("src/Broken.java", "package com.demo;\npublic class {\n")
    index.add_file("src/bad.py", "def (\n")
    rows = index.wildcard_imports()
    assert rows == [
        {
            "path": "src/Demo.java",
            "target": "java.util",
            "line": java.splitlines().index("import java.util.*;") + 1,
            "static": False,
            "status": "exact",
        },
        {
            "path": "src/Demo.java",
            "target": "java.lang.Math",
            "line": java.splitlines().index("import static java.lang.Math.*;") + 1,
            "static": True,
            "status": "exact",
        },
        {"path": "src/star.py", "target": "os.path", "line": 1, "static": False, "status": "exact"},
    ]
    assert all(item["path"] not in {"src/Broken.java", "src/bad.py"} for item in rows)

    client = TestClient(create_app())
    created = client.post("/api/scans", json={"files": [{"path": "src/Demo.java", "content": java}]})
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/wildcard-imports").json()
    assert [item["target"] for item in listed] == ["java.util", "java.lang.Math"]


def test_python_protocols_list_annotated_fields_only():
    source = "\n".join(
        [
            "from typing import Protocol, ClassVar",
            "class Reader(Protocol):",
            "    name: str",
            "    token: ClassVar[str]",
            "    def read(self) -> str: ...",
            "class Box:",
            "    name: str",
            "class Named(typing.Protocol):",
            "    label: str",
            "",
        ]
    )
    index = CodeIndex()
    index.add_file("src/models.py", source)
    index.add_file("src/Broken.py", "class Reader(Protocol)\n")
    index.add_file("src/Demo.java", "public class Reader {}\n")
    rows = index.protocols()
    assert rows == [
        {
            "kind": "protocol",
            "name": "Reader",
            "path": "src/models.py",
            "line": source.splitlines().index("class Reader(Protocol):") + 1,
            "fields": [{"name": "name", "line": source.splitlines().index("    name: str") + 1, "status": "exact"}],
            "status": "exact",
        },
        {
            "kind": "protocol",
            "name": "Named",
            "path": "src/models.py",
            "line": source.splitlines().index("class Named(typing.Protocol):") + 1,
            "fields": [{"name": "label", "line": source.splitlines().index("    label: str") + 1, "status": "exact"}],
            "status": "exact",
        },
    ]
    assert all(item["path"] == "src/models.py" for item in rows)

    client = TestClient(create_app())
    created = client.post("/api/scans", json={"files": [{"path": "src/models.py", "content": source}]})
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/protocols").json()
    assert [item["name"] for item in listed] == ["Reader", "Named"]


def test_annotation_retention_comes_only_from_parsed_annotation_types():
    source = "\n".join(
        [
            "import java.lang.annotation.Retention;",
            "import java.lang.annotation.RetentionPolicy;",
            "@Retention(RetentionPolicy.RUNTIME)",
            "public @interface Live {}",
            "@Retention(RetentionPolicy.SOURCE)",
            "@interface Gone {}",
            "@Retention(value = RetentionPolicy.CLASS)",
            "@interface Stored {}",
            "public @interface Bare {}",
            "@Retention(RetentionPolicy.RUNTIME)",
            "public class NotAnn {}",
            "",
        ]
    )
    index = CodeIndex()
    index.add_file("src/Live.java", source)
    index.add_file("src/Broken.java", "public @interface {\n")
    rows = index.annotation_retentions()
    assert [item["name"] for item in rows] == ["Live", "Gone", "Stored"]
    assert [item["retention"] for item in rows] == ["RUNTIME", "SOURCE", "CLASS"]
    assert all(item["status"] == "exact" and item["kind"] == "annotation" for item in rows)
    assert all(item["path"] == "src/Live.java" for item in rows)

    client = TestClient(create_app())
    created = client.post("/api/scans", json={"files": [{"path": "src/Live.java", "content": source}]})
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/annotation-retentions").json()
    assert [item["retention"] for item in listed] == ["RUNTIME", "SOURCE", "CLASS"]


def test_static_methods_skip_instance_methods_and_broken_files():
    source = "\n".join(
        [
            "public class Demo {",
            "    public static int n() { return 1; }",
            "    private static void hidden() {}",
            "    public void instance() {}",
            "}",
            "",
        ]
    )
    index = CodeIndex()
    index.add_file("src/Demo.java", source)
    index.add_file("src/Broken.java", "public class {\n")
    rows = index.static_methods()
    assert [item["name"] for item in rows] == ["n", "hidden"]
    assert all(item["owner"] == "Demo" and item["status"] == "exact" for item in rows)
    assert all(item["path"] == "src/Demo.java" for item in rows)

    client = TestClient(create_app())
    created = client.post("/api/scans", json={"files": [{"path": "src/Demo.java", "content": source}]})
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/static-methods").json()
    assert [item["name"] for item in listed] == ["n", "hidden"]


def test_python_enums_list_assigned_members_only():
    source = "\n".join(
        [
            "import enum",
            "class Color(enum.Enum):",
            "    RED = 1",
            "    BLUE = 2",
            "    def label(self):",
            "        return self.name",
            "class Plain:",
            "    RED = 1",
            "class Access(enum.Flag):",
            "    READ = 1",
            "",
        ]
    )
    index = CodeIndex()
    index.add_file("src/colors.py", source)
    index.add_file("src/Broken.py", "class Color(enum.Enum)\n")
    rows = index.python_enums()
    assert [item["name"] for item in rows] == ["Color", "Access"]
    assert rows[0]["members"] == [
        {"name": "RED", "line": source.splitlines().index("    RED = 1") + 1, "status": "exact"},
        {"name": "BLUE", "line": source.splitlines().index("    BLUE = 2") + 1, "status": "exact"},
    ]
    assert [member["name"] for member in rows[1]["members"]] == ["READ"]
    assert all(item["path"] == "src/colors.py" and item["kind"] == "enum" for item in rows)

    client = TestClient(create_app())
    created = client.post("/api/scans", json={"files": [{"path": "src/colors.py", "content": source}]})
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/python-enums").json()
    assert [item["name"] for item in listed] == ["Color", "Access"]


def test_deprecated_types_ignore_method_only_markers_and_broken_files():
    source = "\n".join(
        [
            "@Deprecated",
            "public class Old {}",
            "public class Current {",
            "    @Deprecated",
            "    void m() {}",
            "}",
            "@java.lang.Deprecated",
            "interface Gone {}",
            "",
        ]
    )
    index = CodeIndex()
    index.add_file("src/Old.java", source)
    index.add_file("src/Broken.java", "public class {\n")
    rows = index.deprecated_types()
    assert [item["name"] for item in rows] == ["Old", "Gone"]
    assert [item["kind"] for item in rows] == ["class", "interface"]
    assert all(item["path"] == "src/Old.java" and item["status"] == "exact" for item in rows)
    assert "Current" not in {item["name"] for item in rows}

    client = TestClient(create_app())
    created = client.post("/api/scans", json={"files": [{"path": "src/Old.java", "content": source}]})
    assert created.status_code == 200
    listed = client.get(f"/api/scans/{created.json()['id']}/deprecated-types").json()
    assert [item["name"] for item in listed] == ["Old", "Gone"]
