import http.client
import io
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

from aicenter.gateway import Gateway
from aicenter.remote import RemoteManager
from aicenter.storage import Registry
from aicenter.supervisor import Supervisor


class MacAppGatewayTests(unittest.TestCase):
    def make_server(self, root: Path, registry: Registry):
        supervisor = Supervisor(registry, root, "unused")
        gateway = Gateway(root, registry, supervisor, RemoteManager(registry, {}), root)
        server = gateway.serve("127.0.0.1", 0)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        return server, worker

    def request(self, server, method: str, path: str, body: dict | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        payload = None
        headers = {"Origin": f"http://127.0.0.1:{server.server_port}"}
        if body is not None:
            import json
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        data = response.read()
        status = response.status
        response_headers = dict(response.getheaders())
        connection.close()
        return status, response_headers, data

    def test_project_and_chat_actions_preserve_workspace_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = Registry(root / "registry.db")
            project = registry.create_project("Before")
            thread = registry.create_thread(project["workspace"], "code", title="Chat", project_id=project["id"])
            page = Path(project["workspace"]) / "report.html"
            page.write_text("<h1>Report</h1>", encoding="utf-8")
            server, worker = self.make_server(root, registry)
            try:
                status, _, _ = self.request(server, "PATCH", f"/api/v1/projects/{project['id']}", {"title": "After"})
                self.assertEqual(status, 200)
                self.assertEqual(registry.get_project(project["id"])["title"], "After")

                status, _, _ = self.request(server, "PATCH", f"/api/v1/threads/{thread['id']}", {"title": "Renamed"})
                self.assertEqual(status, 200)
                self.assertEqual(registry.get_thread(thread["id"])["title"], "Renamed")

                status, _, _ = self.request(server, "POST", f"/api/v1/threads/{thread['id']}/archive", {})
                self.assertEqual(status, 200)
                self.assertTrue(registry.get_thread(thread["id"])["archived"])
                self.assertNotIn(thread["id"], [value["id"] for value in registry.list_threads()["data"]])
                self.assertIn(thread["id"], [value["id"] for value in registry.list_threads(include_archived=True)["data"]])

                status, _, _ = self.request(server, "POST", f"/api/v1/threads/{thread['id']}/unarchive", {})
                self.assertEqual(status, 200)
                self.assertFalse(registry.get_thread(thread["id"])["archived"])

                status, _, _ = self.request(server, "DELETE", f"/api/v1/projects/{project['id']}")
                self.assertEqual(status, 200)
                self.assertIsNone(registry.get_project(project["id"]))
                self.assertIsNone(registry.get_thread(thread["id"])["project_id"])
                self.assertEqual(page.read_text(encoding="utf-8"), "<h1>Report</h1>")

                status, _, _ = self.request(server, "DELETE", f"/api/v1/threads/{thread['id']}")
                self.assertEqual(status, 200)
                self.assertIsNone(registry.get_thread(thread["id"]))
                self.assertTrue(page.exists())
            finally:
                server.shutdown()
                server.server_close()
                worker.join()
                registry.db.close()

    def test_project_chat_archive_move_and_branch_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = Registry(root / "registry.db")
            project = registry.create_project("Project")
            first = registry.create_thread(project["workspace"], "code", title="First", project_id=project["id"])
            second = registry.create_thread(project["workspace"], "code", title="Second", project_id=project["id"])
            server, worker = self.make_server(root, registry)
            try:
                status, _, _ = self.request(server, "PATCH", f"/api/v1/threads/{first['id']}", {"project_id": None})
                self.assertEqual(status, 200)
                self.assertIsNone(registry.get_thread(first["id"])["project_id"])

                status, _, data = self.request(server, "POST", f"/api/v1/threads/{second['id']}/children", {})
                self.assertEqual(status, 202)
                import json
                child = json.loads(data)["thread"]
                self.assertEqual(child["project_id"], project["id"])

                status, _, data = self.request(server, "POST", f"/api/v1/projects/{project['id']}/archive-chats", {})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(data)["archived"], 2)
                self.assertTrue(registry.get_thread(second["id"])["archived"])
                self.assertTrue(registry.get_thread(child["id"])["archived"])
                self.assertFalse(registry.get_thread(first["id"])["archived"])
            finally:
                server.shutdown()
                server.server_close()
                worker.join()
                registry.db.close()

    def test_workspace_assets_are_served_and_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = Registry(root / "registry.db")
            workspace = root / "workspace"
            workspace.mkdir()
            page = workspace / "report.html"
            page.write_text("<img src='image.png'>", encoding="utf-8")
            image = workspace / "image.png"
            image.write_bytes(b"png-data")
            stylesheet = workspace / "style.css"
            stylesheet.write_text("body { color: red; }", encoding="utf-8")
            private_page = root / "private.html"
            private_page.write_text("private", encoding="utf-8")
            thread = registry.create_thread(str(workspace), "code", title="Preview")
            server, worker = self.make_server(root, registry)
            try:
                status, headers, data = self.request(server, "GET", f"/api/v1/threads/{thread['id']}/assets/report.html")
                self.assertEqual(status, 200)
                self.assertIn("sandbox allow-scripts", headers["Content-Security-Policy"])
                self.assertIn(f"style-src 'unsafe-inline' http://127.0.0.1:{server.server_port}", headers["Content-Security-Policy"])
                self.assertIn("connect-src 'none'", headers["Content-Security-Policy"])
                self.assertEqual(data, b"<img src='image.png'>")

                status, headers, data = self.request(server, "GET", f"/api/v1/threads/{thread['id']}/assets/image.png")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "image/png")
                self.assertEqual(data, b"png-data")

                status, headers, data = self.request(server, "GET", f"/api/v1/threads/{thread['id']}/assets/style.css")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "text/css")
                self.assertEqual(data, b"body { color: red; }")

                status, _, _ = self.request(server, "GET", f"/api/v1/threads/{thread['id']}/assets/%2e%2e/private.html")
                self.assertEqual(status, 404)
                self.assertEqual(private_page.read_text(encoding="utf-8"), "private")

                note = workspace / "notes"
                note.write_text("plain note", encoding="utf-8")
                status, _, data = self.request(server, "GET", f"/api/v1/threads/{thread['id']}/assets/notes")
                self.assertEqual(status, 200)
                self.assertEqual(data, b"plain note")

                report = workspace / "report.docx"
                report.write_bytes(_docx("季度报告"))
                status, headers, data = self.request(server, "GET", f"/api/v1/threads/{thread['id']}/assets/report.docx?view=page")
                self.assertEqual(status, 200)
                self.assertIn("text/html", headers["Content-Type"])
                self.assertIn("季度报告", data.decode())

                sheet = workspace / "sheet.xlsx"
                sheet.write_bytes(_xlsx("合计"))
                status, _, data = self.request(server, "GET", f"/api/v1/threads/{thread['id']}/assets/sheet.xlsx?view=page")
                self.assertEqual(status, 200)
                self.assertIn("合计", data.decode())
            finally:
                server.shutdown()
                server.server_close()
                worker.join()
                registry.db.close()


def _docx(text: str) -> bytes:
    document = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'>"
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


def _xlsx(text: str) -> bytes:
    strings = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        "<sst xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'>"
        f"<si><t>{text}</t></si></sst>"
    )
    sheet = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        "<worksheet xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'>"
        "<sheetData><row r='1'><c r='A1' t='s'><v>0</v></c></row></sheetData></worksheet>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", strings)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
    return buffer.getvalue()


if __name__ == "__main__":
    unittest.main()
