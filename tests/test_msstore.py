"""Tests against a fake submission API on 127.0.0.1 (never the real one).

Run them with `python3 -m unittest discover tests`.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import msstore  # noqa: E402

SECRET = "sig=SECRET-SIGNATURE"

PUBLISHED: dict[str, Any] = {
    "status": "Published",
    "applicationPackages": [{"fileName": "old.msix", "fileStatus": "Uploaded"}],
    "listings": {
        "en-us": {
            "baseListing": {
                "title": "App",
                "features": ["one"],
                "images": [
                    {"fileName": "old.png", "fileStatus": "Uploaded", "imageType": "Screenshot"},
                    {"fileName": "logo.png", "fileStatus": "Uploaded", "imageType": "StoreLogo"},
                ],
            },
            "platformOverrides": {},
        }
    },
}


class FakeStore(ThreadingHTTPServer):
    """One app with a published submission, and at most one pending one."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.pending: dict[str, Any] | None = None
        self.statuses = ["CommitStarted", "PreProcessing"]
        self.log: list[str] = []
        self.blob: bytes | None = None
        # "METHOD kind" -> the HTTP statuses to answer with first (0: hang up).
        self.failures: dict[str, list[int]] = {}

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    server: FakeStore

    def log_message(self, *args: Any) -> None:
        pass

    def answer(self, value: Any = None, status: int = 200) -> None:
        data = b"" if value is None else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self) -> None:
        store = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("?")[0]
        kind = path.rsplit("/", 1)[-1]
        if kind == "sub-2":
            kind = "submission"
        call = f"{self.command} {kind}"
        store.log.append(call)
        if store.failures.get(call):
            status = store.failures[call].pop(0)
            if status:
                self.answer({"code": "Failed"}, status)
            else:
                self.close_connection = True
            return
        if call == "GET APP":
            app: dict[str, Any] = {"lastPublishedApplicationSubmission": {"id": "sub-1"}}
            if store.pending:
                app["pendingApplicationSubmission"] = {"id": "sub-2"}
            self.answer(app)
        elif call == "POST submissions":
            store.pending = copy.deepcopy(PUBLISHED) | {"id": "sub-2", "status": "PendingCommit"}
            self.answer(store.pending | {"fileUploadUrl": f"{store.url}/blob?{SECRET}"})
        elif call == "PUT submission":
            store.pending = json.loads(body)
            self.answer(store.pending)
        elif call == "PUT blob":
            store.blob = body
            self.answer(status=201)
        elif call == "POST commit":
            self.answer({"status": "CommitStarted"}, 202)
        elif call == "GET status":
            state = store.statuses.pop(0) if len(store.statuses) > 1 else store.statuses[0]
            self.answer({"status": state, "statusDetails": {"errors": [{"code": "Why"}]}})
        elif call == "DELETE submission":
            store.pending = None
            self.answer(status=204)
        else:
            self.answer({"code": "NotFound"}, 404)

    do_GET = do_POST = do_PUT = do_DELETE = handle_any


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeStore()
        thread = threading.Thread(target=self.store.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.store.server_close)
        self.addCleanup(self.store.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for patch in (
            mock.patch.object(msstore, "API", self.store.url),
            mock.patch.object(msstore, "store_token", lambda: "token"),
            mock.patch.object(msstore.time, "sleep", lambda _seconds: None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_command(self, *args: str) -> tuple[str, str]:
        """Runs msstore.py; returns its output, and why it failed ("" if not)."""
        output, failure = io.StringIO(), ""
        argv = ["msstore.py", args[0], "--app-id", "APP", *args[1:]]
        with (
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            try:
                msstore.main()
            except SystemExit as err:
                failure = str(err.code) if err.code else ""
        # In a job, GitHub takes these lines out of the log and hides the values.
        lines = output.getvalue().splitlines(keepends=True)
        return "".join(line for line in lines if not line.startswith("::add-mask::")), failure

    def write(self, name: str, text: str) -> Path:
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def submit_listing(self, toml: str, *args: str) -> tuple[str, str]:
        listing = self.write("listings/en-us.toml", toml)
        return self.run_command("submit", "--listings", str(listing.parent), *args)


class SubmitTest(StoreTest):
    def test_the_package_and_the_screenshots_are_replaced(self) -> None:
        package = self.write("new.msix", "package")
        self.write("listings/shots/1.png", "image")
        output, failure = self.submit_listing(
            'title = "New"\n[[screenshots]]\nfile = "shots/1.png"\ncaption = "One"\n',
            "--package", str(package), "--images",
        )
        self.assertEqual(failure, "")
        assert self.store.pending and self.store.blob
        packages = self.store.pending["applicationPackages"]
        self.assertEqual(
            [(p["fileName"], p["fileStatus"]) for p in packages],
            [("old.msix", "PendingDelete"), ("new.msix", "PendingUpload")],
        )
        images = self.store.pending["listings"]["en-us"]["baseListing"]["images"]
        self.assertEqual(
            [(i["fileName"], i["fileStatus"]) for i in images],
            [("old.png", "PendingDelete"), ("logo.png", "Uploaded"),
             ("en-us/1.png", "PendingUpload")],
        )
        with zipfile.ZipFile(io.BytesIO(self.store.blob)) as archive:
            self.assertEqual(sorted(archive.namelist()), ["en-us/1.png", "new.msix"])
        self.assertIn("POST commit", self.store.log)
        self.assertNotIn(SECRET, output)

    def test_a_wrong_listing_file_leaves_no_draft_behind(self) -> None:
        # A pending submission stops every later submit until it is discarded.
        for toml, reason in [
            ("title = ", "en-us.toml"),
            ('[[screenshots]]\nfile = "missing.png"\n', "missing.png"),
            ('[[screenshots]]\ncaption = "no file"\n', "screenshots"),
            ('features = "one"\n', "features"),
            ("title = 1\n", "title"),
        ]:
            with self.subTest(toml=toml):
                self.store.log.clear()
                self.store.pending = None
                _output, failure = self.submit_listing(toml, "--images")
                self.assertIn(reason, failure)
                self.assertNotIn("POST submissions", self.store.log)

    def test_an_unknown_field_is_pointed_out(self) -> None:
        output, failure = self.submit_listing('release_note = "typo"\n')
        self.assertEqual(failure, "")
        self.assertIn("release_note", output)

    def test_screenshots_of_the_same_name_do_not_replace_each_other(self) -> None:
        self.write("listings/a/1.png", "first")
        self.write("listings/b/1.png", "second")
        _output, failure = self.submit_listing(
            '[[screenshots]]\nfile = "a/1.png"\n[[screenshots]]\nfile = "b/1.png"\n', "--images"
        )
        self.assertIn("1.png", failure)
        self.assertNotIn("POST submissions", self.store.log)

    def test_a_failure_halfway_tells_how_to_go_on(self) -> None:
        self.store.failures["PUT submission"] = [400]
        output, failure = self.submit_listing('title = "New"\n')
        self.assertIn("HTTP 400", failure)
        self.assertIn("discard", output + failure)
        self.assertNotIn("POST commit", self.store.log)

    def test_the_upload_url_stays_out_of_the_failures(self) -> None:
        for status in (403, 0):
            with self.subTest(status=status):
                self.store.pending = None
                self.store.failures["PUT blob"] = [status] * 10
                package = self.write("new.msix", "package")
                output, failure = self.run_command("submit", "--package", str(package))
                self.assertIn("/blob", failure)
                self.assertNotIn(SECRET, output + failure)


class FailureTest(StoreTest):
    def test_a_passing_failure_does_not_end_the_run(self) -> None:
        self.store.failures = {
            "GET APP": [503],
            "PUT submission": [500],
            "GET status": [502, 0, 429],
        }
        _output, failure = self.submit_listing('title = "New"\n')
        self.assertEqual(failure, "")

    def test_a_lasting_failure_is_reported_without_a_traceback(self) -> None:
        for status, reason in ((503, "HTTP 503"), (0, "GET http")):
            with self.subTest(status=status):
                self.store.failures["GET APP"] = [status] * 10
                _output, failure = self.run_command("check")
                self.assertIn(reason, failure)

    def test_what_may_have_worked_is_not_sent_twice(self) -> None:
        for call in ("POST submissions", "POST commit"):
            with self.subTest(call=call):
                self.store.pending = None
                self.store.log.clear()
                self.store.failures = {call: [500, 500]}
                _output, failure = self.submit_listing('title = "New"\n')
                self.assertIn("HTTP 500", failure)
                self.assertEqual(self.store.log.count(call), 1)

    def test_a_failed_state_fails_the_run(self) -> None:
        for state in ("CommitFailed", "PreProcessingFailed", "CertificationFailed", "Canceled"):
            with self.subTest(state=state):
                self.store.pending = {"id": "sub-2"}
                self.store.statuses = ["CommitStarted", state]
                output, failure = self.run_command("commit")
                self.assertIn(f"status: {state}", output)
                self.assertIn("Why", failure)

    def test_a_commit_not_started_yet_is_followed(self) -> None:
        self.store.pending = {"id": "sub-2"}
        self.store.statuses = ["PendingCommit", "CommitStarted", "CommitFailed"]
        _output, failure = self.run_command("commit")
        self.assertIn("failed", failure)

    def test_a_pending_submission_points_to_the_commands(self) -> None:
        self.store.pending = {"id": "sub-2"}
        _output, failure = self.submit_listing('title = "New"\n')
        self.assertIn("commit command", failure)
        self.assertIn("discard command", failure)


if __name__ == "__main__":
    unittest.main()
