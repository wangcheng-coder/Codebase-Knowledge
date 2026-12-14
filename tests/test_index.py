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
    assert "不是 Java 或 Mapper XML" in skipped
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
