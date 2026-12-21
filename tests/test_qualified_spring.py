from fastapi.testclient import TestClient

from codebase_knowledge.api import create_app


def test_scan_recognizes_qualified_spring_annotations_without_guessing_packages():
    client = TestClient(create_app())
    source = """
        @org.springframework.web.bind.annotation.RestController
        class Orders {
            @org.springframework.web.bind.annotation.GetMapping(path="/orders")
            public String list() { return "ok"; }
            @demo.GetMapping("/not-a-route")
            public String internal() { return "private"; }
        }
        @demo.Service class Custom {}
    """
    response = client.post("/api/scans", json={"files": [{"path": "Orders.java", "content": source}]})
    assert response.status_code == 200
    types = client.get("/api/scans/" + response.json()["id"] + "/types").json()
    by_name = {item["name"]: item for item in types}
    assert by_name["Orders"]["roles"] == ["controller"]
    assert by_name["Orders"]["annotations"] == ["org.springframework.web.bind.annotation.RestController"]
    assert by_name["Custom"]["roles"] == []
    methods = {m["name"]: m for m in by_name["Orders"]["methods"]}
    assert (methods["list"]["http"], methods["list"]["route"]) == ("GET", "/orders")
    assert methods["internal"]["http"] is None
