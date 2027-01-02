"""Phone executor tests: Android ADB and iOS WDA plugs, fixture tasks, receipts.

No real adb process and no socket: FakeAdbDevice scripts the AdbRunner protocol
and FakeWdaTransport scripts the WDA HttpTransport protocol from XML/PNG/JSON
fixtures under tests/fixtures/phone/. The 5 Android + 4 iOS fixture tasks run
through the executors and must produce schema-valid, hash-only receipt chains
that verify, detect tampering, and stay dispatch-free in the default dry-run.
"""
import base64
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.drivers.android import AdbRunner  # noqa: E402
from savvy.drivers.wda import HttpTransport, WdaError, WdaNotReady  # noqa: E402
from savvy.gate import Action, ActuationMode  # noqa: E402
from savvy.phone_executor import (  # noqa: E402
    AndroidPhoneExecutor,
    Approval,
    ArtifactStore,
    DeviceAbsentError,
    PhoneTimeoutError,
    SubprocessAdbRunner,
    WdaPhoneExecutor,
)
from savvy.plugs import default_registry  # noqa: E402
from savvy.receipt_schema import validate_chain, validate_receipt  # noqa: E402
from savvy.receipts import ReceiptLog, verify  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "phone"
ANDROID_FIXTURE = json.loads((FIXTURES / "android_tasks.json").read_text(encoding="utf-8"))
IOS_FIXTURE = json.loads((FIXTURES / "ios_tasks.json").read_text(encoding="utf-8"))
ANDROID_XML = (FIXTURES / "android_ui.xml").read_text(encoding="utf-8")
IOS_XML = (FIXTURES / "ios_source.xml").read_text(encoding="utf-8")
SCREENSHOT = (FIXTURES / "screenshot.png").read_bytes()
FORBIDDEN_KEYS = ("screenshot", "audio", "password", "secret", "api_key", "token", "credential")


class FakeAdbDevice:
    """In-memory adb transport: canned UI XML and PNG, records every argv."""

    def __init__(self, ui_xml=ANDROID_XML, screenshot=SCREENSHOT):
        self.ui_xml = ui_xml
        self.screenshot = screenshot
        self.calls = []

    def run(self, argv):
        self.calls.append(list(argv))
        if "uiautomator" in argv and "dump" in argv:
            return 0, b"UI hierchary dumped to: /sdcard/window_dump.xml"
        if "exec-out" in argv and "cat" in argv:
            return 0, self.ui_xml.encode("utf-8")
        if "exec-out" in argv and "screencap" in argv:
            return 0, self.screenshot
        if "shell" in argv:
            return 0, b""
        raise AssertionError(f"unexpected adb call: {argv}")


class FakeWdaTransport:
    """In-memory WDA HTTP transport: session, source, screenshot and actions."""

    def __init__(self, source_xml=IOS_XML, screenshot=SCREENSHOT,
                 session_id="fixture-session", error=None):
        self.source_xml = source_xml
        self.screenshot = screenshot
        self.session_id = session_id
        self.error = error
        self.requests = []

    def request(self, method, path, json_body=None):
        self.requests.append((method, path, json_body))
        if self.error is not None:
            raise self.error
        sid = self.session_id
        if method == "POST" and path == "/session":
            return {"value": {"sessionId": sid, "capabilities": {}}}
        if method == "GET" and path == f"/session/{sid}/source":
            return {"value": self.source_xml}
        if method == "GET" and path == f"/session/{sid}/screenshot":
            return {"value": base64.b64encode(self.screenshot).decode("ascii")}
        if method == "GET" and path == f"/session/{sid}/window/size":
            return {"value": {"width": 390, "height": 844}}
        if method == "POST" and path.startswith(f"/session/{sid}/wda/"):
            return {"value": None}
        if method == "POST" and path == f"/session/{sid}/actions":
            return {"value": None}
        raise AssertionError(f"unexpected WDA request {method} {path}")


def make_action(step):
    return Action(step["kind"], text=step.get("text", ""),
                  target=step.get("target", ""))


def forbidden_key_path(node, path=""):
    """Return the first forbidden key path in a nested receipt payload, or None."""
    if isinstance(node, dict):
        for key, value in node.items():
            text = str(key)
            child = f"{path}.{text}" if path else text
            if any(bad in text.lower() for bad in FORBIDDEN_KEYS):
                return child
            hit = forbidden_key_path(value, child)
            if hit is not None:
                return hit
    elif isinstance(node, list):
        for index, value in enumerate(node):
            hit = forbidden_key_path(value, f"{path}[{index}]")
            if hit is not None:
                return hit
    return None


def read_records(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()]


def assert_artifact_hashed(testcase, artifact):
    path = Path(artifact.path)
    testcase.assertTrue(path.exists(), f"missing artifact {path}")
    raw = path.read_bytes()
    testcase.assertEqual(hashlib.sha256(raw).hexdigest(), artifact.sha256)
    testcase.assertEqual(len(raw), artifact.size)
    testcase.assertEqual(path.name.split(".")[0], artifact.sha256)


def assert_chain_valid(testcase, path, expected_records):
    ok, detail = verify(path)
    testcase.assertTrue(ok, detail)
    valid, errors = validate_chain(path)
    testcase.assertTrue(valid, errors)
    records = read_records(path)
    testcase.assertEqual(len(records), expected_records)
    for record in records:
        testcase.assertEqual(validate_receipt(record), [])
        testcase.assertIsNone(forbidden_key_path(record), forbidden_key_path(record))
        testcase.assertEqual(record["kind"], "phone_action")
    return records


def assert_tamper_detected(testcase, source_path, tmpdir):
    lines = Path(source_path).read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[0])
    record["payload"]["status"] = "tampered"
    lines[0] = json.dumps(record, sort_keys=True)
    tampered = Path(tmpdir) / "tampered.jsonl"
    tampered.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ok, _detail = verify(tampered)
    testcase.assertFalse(ok)
    valid, _errors = validate_chain(tampered)
    testcase.assertFalse(valid)


class FixtureTaskTests(unittest.TestCase):
    def test_android_five_fixture_tasks_produce_valid_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            log = ReceiptLog(Path(tmp) / "android.jsonl")
            store = ArtifactStore(Path(tmp) / "artifacts")
            executor = AndroidPhoneExecutor(
                device, receipts=log, mode=ActuationMode.DRIVE, artifact_store=store)
            total = 0
            artifacts = []
            for task in ANDROID_FIXTURE["tasks"]:
                start = len(device.calls)
                outcomes = [executor.act(make_action(step)) for step in task["steps"]]
                self.assertEqual([o.status for o in outcomes], task["expect_statuses"],
                                 task["id"])
                calls_text = " ".join(" ".join(call) for call in device.calls[start:])
                for fragment in task["expect_commands"]:
                    self.assertIn(fragment, calls_text, f"{task['id']} missing {fragment!r}")
                total += len(outcomes)
                for outcome in outcomes:
                    artifacts.extend(outcome.artifacts)
            self.assertEqual(total, 8)
            self.assertEqual(ANDROID_FIXTURE["platform"], "android")
            records = assert_chain_valid(self, log.path, total)
            self.assertGreaterEqual(len(records), 5)
            kinds = {artifact.kind for artifact in artifacts}
            self.assertEqual(kinds, {"ui_dump", "screenshot"})
            for artifact in artifacts:
                assert_artifact_hashed(self, artifact)
                if artifact.kind == "screenshot":
                    self.assertEqual(Path(artifact.path).read_bytes(), SCREENSHOT)
                else:
                    self.assertEqual(Path(artifact.path).read_text(encoding="utf-8"), ANDROID_XML)
            chain_text = log.path.read_text(encoding="utf-8")
            for forbidden in ("weather", "com.example.notes", "input tap", "<hierarchy"):
                self.assertNotIn(forbidden, chain_text)
            # Receipt artifacts carry hashes and sizes, never paths or bytes.
            for record in records:
                for item in record["payload"]["artifacts"]:
                    self.assertEqual(set(item), {"kind", "sha256", "bytes"})
            assert_tamper_detected(self, log.path, tmp)

    def test_ios_four_fixture_tasks_produce_valid_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            log = ReceiptLog(Path(tmp) / "ios.jsonl")
            store = ArtifactStore(Path(tmp) / "artifacts")
            executor = WdaPhoneExecutor(
                transport, receipts=log, mode=ActuationMode.DRIVE, artifact_store=store)
            total = 0
            artifacts = []
            for task in IOS_FIXTURE["tasks"]:
                start = len(transport.requests)
                outcomes = [executor.act(make_action(step)) for step in task["steps"]]
                self.assertEqual([o.status for o in outcomes], task["expect_statuses"],
                                 task["id"])
                paths = " ".join(path for _method, path, _body in transport.requests[start:])
                for fragment in task["expect_paths"]:
                    self.assertIn(fragment, paths, f"{task['id']} missing {fragment!r}")
                total += len(outcomes)
                for outcome in outcomes:
                    artifacts.extend(outcome.artifacts)
            self.assertEqual(total, sum(len(task["steps"]) for task in IOS_FIXTURE["tasks"]))
            self.assertEqual(IOS_FIXTURE["platform"], "ios")
            records = assert_chain_valid(self, log.path, total)
            self.assertGreaterEqual(len(records), 4)
            kinds = {artifact.kind for artifact in artifacts}
            self.assertEqual(kinds, {"page_source", "screenshot"})
            for artifact in artifacts:
                assert_artifact_hashed(self, artifact)
                if artifact.kind == "screenshot":
                    self.assertEqual(Path(artifact.path).read_bytes(), SCREENSHOT)
                else:
                    self.assertEqual(Path(artifact.path).read_text(encoding="utf-8"), IOS_XML)
            chain_text = log.path.read_text(encoding="utf-8")
            for forbidden in ("weather", "com.apple.Preferences", "com.example.demo", "AppiumAUT"):
                self.assertNotIn(forbidden, chain_text)
            for record in records:
                for item in record["payload"]["artifacts"]:
                    self.assertEqual(set(item), {"kind", "sha256", "bytes"})
            assert_tamper_detected(self, log.path, tmp)

    def test_android_dry_run_default_dispatches_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            log = ReceiptLog(Path(tmp) / "android-dry.jsonl")
            executor = AndroidPhoneExecutor(device, receipts=log)  # DRY_RUN default
            total = 0
            for task in ANDROID_FIXTURE["tasks"]:
                outcomes = [executor.act(make_action(step)) for step in task["steps"]]
                self.assertEqual([o.status for o in outcomes],
                                 ["dry_run"] * len(task["steps"]), task["id"])
                for outcome in outcomes:
                    self.assertEqual(outcome.reason_code, "dry_run")
                    self.assertEqual(outcome.artifacts, ())
                total += len(outcomes)
            self.assertEqual(device.calls, [])
            self.assertEqual(len(executor.planned), total)
            self.assertEqual(executor.artifacts.root.exists(), True)
            self.assertEqual(list(executor.artifacts.root.iterdir()), [])
            assert_chain_valid(self, log.path, total)

    def test_ios_dry_run_default_dispatches_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            log = ReceiptLog(Path(tmp) / "ios-dry.jsonl")
            executor = WdaPhoneExecutor(transport, receipts=log)  # DRY_RUN default
            total = 0
            for task in IOS_FIXTURE["tasks"]:
                outcomes = [executor.act(make_action(step)) for step in task["steps"]]
                self.assertEqual([o.status for o in outcomes],
                                 ["dry_run"] * len(task["steps"]), task["id"])
                total += len(outcomes)
            self.assertEqual(transport.requests, [])
            self.assertEqual(len(executor.planned), total)
            assert_chain_valid(self, log.path, total)


class SemanticTargetTests(unittest.TestCase):
    def test_android_observe_parses_elements_and_ref_tap_uses_last_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            observed = executor.act(Action("observe"))
            self.assertEqual(observed.status, "executed")
            self.assertEqual(observed.result["count"], 4)
            elements = observed.result["elements"]
            self.assertEqual([e["ref"] for e in elements], [1, 2, 3, 4])
            save = elements[2]
            self.assertEqual((save["role"], save["name"]), ("Button", "Save"))
            self.assertEqual(save["bounds"], [900, 2200, 150, 120])
            calls_before = len(device.calls)
            tapped = executor.act(Action("tap", target="#3"))
            self.assertEqual(tapped.status, "executed")
            self.assertEqual(len(device.calls), calls_before + 1)  # ref tap needs no dump
            self.assertEqual(device.calls[-1], ["adb", "shell", "input tap 975 2260"])

    def test_android_semantic_name_tap_dumps_then_taps_center(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcome = executor.act(Action("tap", target="Save"))
            self.assertEqual(outcome.status, "executed")
            self.assertEqual([" ".join(c) for c in device.calls], [
                "adb shell uiautomator dump /sdcard/window_dump.xml",
                "adb exec-out cat /sdcard/window_dump.xml",
                "adb shell input tap 975 2260",
            ])
            self.assertEqual(len(outcome.artifacts), 1)
            self.assertEqual(outcome.artifacts[0].kind, "ui_dump")

    def test_android_type_with_semantic_target_focuses_then_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRY_RUN)
            dry = executor.act(Action("type", text="weather", target="Search"))
            self.assertEqual(dry.status, "dry_run")
            self.assertEqual(device.calls, [])
            self.assertEqual(dry.result, None)
            executor.mode = ActuationMode.DRIVE
            live = executor.act(Action("type", text="weather", target="Search"))
            self.assertEqual(live.status, "executed")
            self.assertEqual(live.result, {"chars": 7, "focused": True})
            self.assertEqual([" ".join(c) for c in device.calls], [
                "adb shell uiautomator dump /sdcard/window_dump.xml",
                "adb exec-out cat /sdcard/window_dump.xml",
                "adb shell input tap 540 260",
                "adb shell input text 'weather'",
            ])

    def test_ios_observe_parses_page_source_and_semantic_tap_uses_logical_points(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            executor = WdaPhoneExecutor(
                transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            observed = executor.act(Action("observe"))
            self.assertEqual(observed.status, "executed")
            self.assertEqual(observed.result["count"], 4)  # hidden node skipped
            elements = observed.result["elements"]
            self.assertEqual([e["ref"] for e in elements], [1, 2, 3, 4])
            self.assertEqual((elements[1]["role"], elements[1]["name"]), ("Button", "General"))
            self.assertFalse(elements[3]["enabled"])
            outcome = executor.act(Action("tap", target="General"))
            self.assertEqual(outcome.status, "executed")
            tap_calls = [body for method, path, body in transport.requests
                         if method == "POST" and path.endswith("/wda/tap/0")]
            self.assertEqual(tap_calls[-1], {"x": 195, "y": 142})
            self.assertEqual(len(outcome.artifacts), 1)
            self.assertEqual(outcome.artifacts[0].kind, "page_source")

    def test_ios_type_with_semantic_target_focuses_then_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            executor = WdaPhoneExecutor(
                transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcome = executor.act(Action("type", text="weather", target="Search"))
            self.assertEqual(outcome.status, "executed")
            self.assertEqual(outcome.result, {"chars": 7, "focused": True})
            tap_calls = [body for method, path, body in transport.requests
                         if method == "POST" and path.endswith("/wda/tap/0")]
            self.assertEqual(tap_calls, [{"x": 195, "y": 238}])
            key_calls = [body for method, path, body in transport.requests
                         if method == "POST" and path.endswith("/wda/keys")]
            self.assertEqual(key_calls, [{"value": ["weather"]}])

    def test_ios_screenshot_launch_and_swipe_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            executor = WdaPhoneExecutor(
                transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            self.assertEqual(executor.act(Action("swipe", target="500,800,500,200,300")).status,
                             "executed")
            drag = [body for method, path, body in transport.requests
                    if path.endswith("/wda/dragfromandto")]
            self.assertEqual(drag[-1], {"fromX": 195, "fromY": 675,
                                        "toX": 195, "toY": 168, "duration": 0.3})
            shot = executor.act(Action("screenshot"))
            self.assertEqual(shot.status, "executed")
            self.assertEqual(Path(shot.artifacts[0].path).read_bytes(), SCREENSHOT)
            launched = executor.act(Action("launch", text="com.apple.Preferences"))
            self.assertEqual(launched.status, "executed")
            launch = [body for method, path, body in transport.requests
                      if path.endswith("/wda/apps/launch")]
            self.assertEqual(launch, [{"bundleId": "com.apple.Preferences"}])

    def test_android_fixture_launch_home_back(self):
        task = next(task for task in ANDROID_FIXTURE["tasks"]
                    if task["id"] == "android-launch-home")
        back = next(task for task in ANDROID_FIXTURE["tasks"]
                    if task["id"] == "android-swipe-back")
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcomes = [executor.act(make_action(step))
                        for item in (task, back) for step in item["steps"]
                        if step["kind"] in ("launch", "keyevent")]
            self.assertEqual([outcome.status for outcome in outcomes],
                             ["executed", "executed", "executed"])
            self.assertEqual(device.calls, [
                ["adb", "shell", "monkey -p com.example.notes "
                 "-c android.intent.category.LAUNCHER 1"],
                ["adb", "shell", "input keyevent 3"],
                ["adb", "shell", "input keyevent 4"],
            ])
            commands = [
                "monkey -p com.example.notes -c android.intent.category.LAUNCHER 1",
                "input keyevent 3", "input keyevent 4",
            ]
            self.assertEqual([outcome.command for outcome in outcomes], commands)
            records = assert_chain_valid(self, Path(tmp) / "r.jsonl", 3)
            self.assertEqual([record["payload"]["command_sha256"] for record in records],
                             [hashlib.sha256(command.encode("utf-8")).hexdigest()
                              for command in commands])

    def test_ios_fixture_launch_home_back(self):
        task = next(task for task in IOS_FIXTURE["tasks"]
                    if task["id"] == "app_launch_home_back")
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            executor = WdaPhoneExecutor(
                transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcomes = [executor.act(make_action(step)) for step in task["steps"]]
            self.assertEqual([outcome.status for outcome in outcomes],
                             task["expect_statuses"])
            calls = {}
            for step, outcome in zip(task["steps"], outcomes):
                calls[step["kind"]] = outcome.command
            self.assertEqual(calls, {
                "launch": "wda POST /session/fixture-session/wda/apps/launch",
                "home": "wda POST /session/fixture-session/wda/pressButton",
                "back": "wda POST /session/fixture-session/wda/dragfromandto",
            })
            self.assertIn({"name": "home"},
                          [body for method, path, body in transport.requests
                           if path.endswith("/wda/pressButton")])
            self.assertIn({"fromX": 1, "fromY": 422, "toX": 195, "toY": 422,
                           "duration": 0.3},
                          [body for method, path, body in transport.requests
                           if path.endswith("/wda/dragfromandto")])
            self.assertEqual(outcomes[-1].result["semantics"], "best_effort")
            records = assert_chain_valid(self, Path(tmp) / "r.jsonl", 3)
            self.assertEqual([record["payload"]["command_sha256"] for record in records],
                             [hashlib.sha256(command.encode("utf-8")).hexdigest()
                              for command in calls.values()])

    def test_ios_launch_home_back_dry_run_dispatches_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            executor = WdaPhoneExecutor(transport, receipts=Path(tmp) / "r.jsonl")
            task = next(task for task in IOS_FIXTURE["tasks"]
                        if task["id"] == "app_launch_home_back")
            outcomes = [executor.act(make_action(step)) for step in task["steps"]]
            self.assertEqual([outcome.status for outcome in outcomes], ["dry_run"] * 3)
            self.assertEqual(transport.requests, [])
            assert_chain_valid(self, Path(tmp) / "r.jsonl", 3)

    def test_ios_home_back_reject_unexpected_payload_before_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            executor = WdaPhoneExecutor(
                transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            for action in (Action("home", text="unexpected"),
                           Action("back", target="500,500")):
                outcome = executor.act(action)
                self.assertEqual((outcome.status, outcome.reason_code),
                                 ("blocked", "invalid_target"))
            self.assertEqual(transport.requests, [])
            assert_chain_valid(self, Path(tmp) / "r.jsonl", 2)

    def test_missing_ref_and_missing_name_are_honest_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            ref_outcome = executor.act(Action("tap", target="#9"))
            self.assertEqual((ref_outcome.status, ref_outcome.reason_code),
                             ("error", "target_not_found"))
            name_outcome = executor.act(Action("tap", target="Nope"))
            self.assertEqual((name_outcome.status, name_outcome.reason_code),
                             ("error", "target_not_found"))
            assert_chain_valid(self, Path(tmp) / "r.jsonl", 2)


class LongPressGestureTests(unittest.TestCase):
    def test_android_long_press_coords_dispatches_zero_distance_swipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcome = executor.act(Action("long_press", target="500,500"))
            self.assertEqual(outcome.status, "executed")
            self.assertEqual([" ".join(c) for c in device.calls],
                             ["adb shell input swipe 540 1200 540 1200 600"])
            self.assertEqual(outcome.command,
                             "input swipe 540 1200 540 1200 600")
            records = assert_chain_valid(self, Path(tmp) / "r.jsonl", 1)
            self.assertEqual(records[0]["payload"]["kind"], "long_press")

    def test_android_long_press_semantic_name_dumps_then_holds_center(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcome = executor.act(Action("long_press", target="Save"))
            self.assertEqual(outcome.status, "executed")
            self.assertEqual([" ".join(c) for c in device.calls], [
                "adb shell uiautomator dump /sdcard/window_dump.xml",
                "adb exec-out cat /sdcard/window_dump.xml",
                "adb shell input swipe 975 2260 975 2260 600",
            ])
            self.assertEqual(len(outcome.artifacts), 1)

    def test_ios_long_press_coords_posts_w3c_touch_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            executor = WdaPhoneExecutor(
                transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcome = executor.act(Action("long_press", target="500,500"))
            self.assertEqual(outcome.status, "executed")
            holds = [body for method, path, body in transport.requests
                     if method == "POST" and path.endswith("/actions")]
            self.assertEqual(len(holds), 1)
            actions = holds[0]["actions"][0]["actions"]
            self.assertEqual(actions[0], {"type": "pointerMove", "duration": 0,
                                          "x": 195, "y": 422})
            self.assertEqual(actions[1], {"type": "pointerDown", "button": 0})
            self.assertEqual(actions[2], {"type": "pause", "duration": 600})
            self.assertEqual(actions[3], {"type": "pointerUp", "button": 0})

    def test_ios_long_press_semantic_ref_uses_logical_points(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            executor = WdaPhoneExecutor(
                transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            observed = executor.act(Action("observe"))
            self.assertEqual(observed.status, "executed")
            outcome = executor.act(Action("long_press", target="#2"))
            self.assertEqual(outcome.status, "executed")
            holds = [body for method, path, body in transport.requests
                     if method == "POST" and path.endswith("/actions")]
            move = holds[-1]["actions"][0]["actions"][0]
            self.assertEqual((move["x"], move["y"]), (195, 142))

    def test_long_press_dry_run_default_dispatches_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(device, receipts=Path(tmp) / "r.jsonl")
            outcome = executor.act(Action("long_press", target="500,500"))
            self.assertEqual(outcome.status, "dry_run")
            self.assertEqual(device.calls, [])

    def test_long_press_needs_a_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcome = executor.act(Action("long_press"))
            self.assertEqual(outcome.status, "blocked")
            self.assertEqual(device.calls, [])


class GateTests(unittest.TestCase):
    def test_credential_text_is_blocked_before_any_dispatch(self):
        for platform in ("android", "ios"):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                if platform == "android":
                    device = FakeAdbDevice()
                    executor = AndroidPhoneExecutor(
                        device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
                else:
                    device = FakeWdaTransport()
                    executor = WdaPhoneExecutor(
                        device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
                outcome = executor.act(Action("type", text="my password is hunter2"))
                self.assertEqual(outcome.status, "blocked")
                self.assertEqual(outcome.reason_code, "gate_blocked")
                calls = device.calls if platform == "android" else device.requests
                self.assertEqual(calls, [])
                records = assert_chain_valid(self, Path(tmp) / "r.jsonl", 1)
                self.assertEqual(records[0]["payload"]["status"], "blocked")
                self.assertNotIn("hunter2", Path(tmp, "r.jsonl").read_text(encoding="utf-8"))

    def test_confirm_needs_approval_and_approval_allows(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            action = Action("tap", text="delete account", target="Save")
            refused = executor.act(action)
            self.assertEqual((refused.status, refused.reason_code),
                             ("needs_approval", "needs_approval"))
            self.assertEqual(device.calls, [])
            denied = executor.act(action, approval=Approval(granted=False))
            self.assertEqual(denied.status, "needs_approval")
            self.assertEqual(device.calls, [])
            allowed = executor.act(action, approval=Approval())
            self.assertEqual(allowed.status, "executed")
            self.assertEqual(device.calls[-1], ["adb", "shell", "input tap 975 2260"])
            assert_chain_valid(self, Path(tmp) / "r.jsonl", 3)

    def test_denied_dict_and_unknown_approval_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for handle in ({"granted": False, "status": "denied"},
                           {"granted": "yes"}, object()):
                device = FakeAdbDevice()
                executor = AndroidPhoneExecutor(
                    device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
                action = Action("tap", text="delete account", target="Save")
                outcome = executor.act(action, approval=handle)
                self.assertEqual(outcome.status, "needs_approval", repr(handle))
                self.assertEqual(device.calls, [])

    def test_unknown_kind_and_invalid_targets_are_blocked_without_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            self.assertEqual(executor.act(Action("scroll", target="500,500")).reason_code,
                             "unsupported_action")
            self.assertEqual(executor.act(Action("launch", text="nodot")).reason_code,
                             "invalid_target")
            self.assertEqual(executor.act(Action("launch", text="com.example.notes; id")).status,
                             "blocked")
            self.assertEqual(executor.act(Action("keyevent", text="bogus")).reason_code,
                             "invalid_target")
            self.assertEqual(executor.act(Action("swipe", target="1,2,3")).reason_code,
                             "invalid_target")
            empty_type = executor.act(Action("type", text=""))
            self.assertEqual(empty_type.status, "blocked")
            self.assertIn(empty_type.reason_code, ("gate_blocked", "invalid_target"))
            self.assertEqual(device.calls, [])
            assert_chain_valid(self, Path(tmp) / "r.jsonl", 6)

    def test_ios_rejects_android_keyevent_and_unsafe_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport()
            executor = WdaPhoneExecutor(
                transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            self.assertEqual(executor.act(Action("keyevent", text="back")).reason_code,
                             "unsupported_action")
            self.assertEqual(executor.act(Action("launch", text="com.apple Preferences")).reason_code,
                             "invalid_target")
            self.assertEqual(transport.requests, [])

    def test_guide_mode_forbids_phone_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.GUIDE)
            outcome = executor.act(Action("tap", target="500,500"))
            self.assertEqual((outcome.status, outcome.reason_code),
                             ("blocked", "mode_forbidden"))
            self.assertEqual(device.calls, [])


class FailureOutcomeTests(unittest.TestCase):
    class RaisingRunner:
        def __init__(self, exc):
            self.exc = exc
            self.calls = []

        def run(self, argv):
            self.calls.append(list(argv))
            raise self.exc

    class ExitRunner:
        def __init__(self, code):
            self.code = code
            self.calls = []

        def run(self, argv):
            self.calls.append(list(argv))
            return self.code, b""

    def test_android_timeout_error_and_device_absent_are_typed(self):
        cases = [
            (PhoneTimeoutError("adb timed out"), "timeout", "timeout"),
            (TimeoutError("timed out"), "timeout", "timeout"),
            (DeviceAbsentError("adb binary not found"), "device_absent", "device_absent"),
            (RuntimeError("boom secret-value"), "error", "transport_error"),
        ]
        for exc, status, code in cases:
            with self.subTest(status=status, exc=type(exc).__name__), \
                    tempfile.TemporaryDirectory() as tmp:
                runner = self.RaisingRunner(exc)
                executor = AndroidPhoneExecutor(
                    runner, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
                outcome = executor.act(Action("screenshot"))
                self.assertEqual((outcome.status, outcome.reason_code), (status, code))
                records = assert_chain_valid(self, Path(tmp) / "r.jsonl", 1)
                self.assertEqual(records[0]["payload"]["status"], status)
                self.assertEqual(records[0]["payload"]["reason"], code)
                self.assertNotIn("secret-value",
                                 Path(tmp, "r.jsonl").read_text(encoding="utf-8"))

    def test_android_nonzero_exit_is_error_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.ExitRunner(1)
            executor = AndroidPhoneExecutor(
                runner, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcome = executor.act(Action("screenshot"))
            self.assertEqual((outcome.status, outcome.reason_code),
                             ("error", "transport_error"))
            assert_chain_valid(self, Path(tmp) / "r.jsonl", 1)

    def test_ios_timeout_error_and_device_absent_are_typed(self):
        cases = [
            (TimeoutError("timed out"), "timeout", "timeout"),
            (WdaNotReady("GET", "/status", None, "WDA unreachable: timed out"),
             "timeout", "timeout"),
            (WdaNotReady("GET", "/status", None, "WDA unreachable: refused"),
             "device_absent", "device_absent"),
            (WdaError("POST", "/session", 500, "boom secret-value"),
             "error", "transport_error"),
            (RuntimeError("boom secret-value"), "error", "transport_error"),
        ]
        for exc, status, code in cases:
            with self.subTest(status=status, exc=type(exc).__name__), \
                    tempfile.TemporaryDirectory() as tmp:
                transport = FakeWdaTransport(error=exc)
                executor = WdaPhoneExecutor(
                    transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
                outcome = executor.act(Action("screenshot"))
                self.assertEqual((outcome.status, outcome.reason_code), (status, code))
                records = assert_chain_valid(self, Path(tmp) / "r.jsonl", 1)
                self.assertEqual(records[0]["payload"]["status"], status)
                self.assertNotIn("secret-value",
                                 Path(tmp, "r.jsonl").read_text(encoding="utf-8"))

    def test_subprocess_runner_maps_missing_binary_and_timeout(self):
        runner = SubprocessAdbRunner(timeout_s=2.0)
        with mock.patch("savvy.phone_executor.subprocess.run",
                        side_effect=FileNotFoundError("adb")):
            with self.assertRaises(DeviceAbsentError):
                runner.run(["adb", "devices"])
        with mock.patch("savvy.phone_executor.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("adb", 2.0)):
            with self.assertRaises(PhoneTimeoutError):
                runner.run(["adb", "devices"])

    def test_default_runner_device_absent_degrades_honestly(self):
        with tempfile.TemporaryDirectory() as tmp:
            executor = AndroidPhoneExecutor(
                SubprocessAdbRunner(), receipts=Path(tmp) / "r.jsonl",
                mode=ActuationMode.DRIVE)
            with mock.patch("savvy.phone_executor.subprocess.run",
                            side_effect=FileNotFoundError("adb")):
                outcome = executor.act(Action("screenshot"))
            self.assertEqual((outcome.status, outcome.reason_code),
                             ("device_absent", "device_absent"))
            assert_chain_valid(self, Path(tmp) / "r.jsonl", 1)

    def test_ios_unreachable_transport_degrades_to_device_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeWdaTransport(
                error=WdaNotReady("POST", "/session", None, "WDA unreachable: refused"))
            executor = WdaPhoneExecutor(
                transport, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcome = executor.act(Action("observe"))
            self.assertEqual((outcome.status, outcome.reason_code),
                             ("device_absent", "device_absent"))
            self.assertIsNone(executor.session_id)  # no session was fabricated


class ArtifactAndCleanupTests(unittest.TestCase):
    def test_artifacts_are_content_addressed_and_cleanup_removes_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            store = ArtifactStore(Path(tmp) / "artifacts")
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl",
                mode=ActuationMode.DRIVE, artifact_store=store)
            outcome = executor.act(Action("screenshot"))
            artifact = outcome.artifacts[0]
            assert_artifact_hashed(self, artifact)
            self.assertEqual(Path(artifact.path).name,
                             f"{hashlib.sha256(SCREENSHOT).hexdigest()}.png")
            self.assertEqual(executor.cleanup(), 1)
            self.assertFalse(Path(artifact.path).exists())
            self.assertTrue(store.root.exists())  # caller-owned root persists
            executor.close()

    def test_default_stores_clean_up_on_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            executor = AndroidPhoneExecutor(
                device, receipts=Path(tmp) / "r.jsonl", mode=ActuationMode.DRIVE)
            outcome = executor.act(Action("screenshot"))
            root = Path(executor.artifacts.root)
            self.assertTrue(Path(outcome.artifacts[0].path).exists())
            executor.close()
            self.assertFalse(root.exists())
            self.assertTrue((Path(tmp) / "r.jsonl").exists())  # caller log persists

    def test_owned_temp_receipts_are_cleaned_on_close(self):
        device = FakeAdbDevice()
        executor = AndroidPhoneExecutor(device)  # owned temp receipts + artifacts
        path = executor.receipt_path
        outcome = executor.act(Action("screenshot"))  # dry_run default
        self.assertEqual(outcome.status, "dry_run")
        self.assertTrue(path.exists())
        executor.close()
        self.assertFalse(path.parent.exists())


class PlugTests(unittest.TestCase):
    def test_phone_plugs_registered_and_created_with_injected_transports(self):
        registry = default_registry()
        self.assertEqual(registry.names("phone"), ["android-adb", "ios-wda"])
        with tempfile.TemporaryDirectory() as tmp:
            device = FakeAdbDevice()
            android = registry.create(
                "phone", "android-adb", device,
                receipts=Path(tmp) / "a.jsonl", mode=ActuationMode.DRY_RUN)
            self.assertIsInstance(android, AndroidPhoneExecutor)
            self.assertEqual(android.act(Action("screenshot")).status, "dry_run")
            self.assertEqual(device.calls, [])
            transport = FakeWdaTransport()
            ios = registry.create(
                "phone", "ios-wda", transport,
                receipts=Path(tmp) / "i.jsonl", mode=ActuationMode.DRY_RUN)
            self.assertIsInstance(ios, WdaPhoneExecutor)
            self.assertEqual(ios.act(Action("screenshot")).status, "dry_run")
            self.assertEqual(transport.requests, [])
            android.close()
            ios.close()

    def test_phone_plug_no_arg_creation_stays_inert(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("android-adb", "ios-wda"):
                with self.subTest(name=name):
                    executor = default_registry().create(
                        "phone", name, receipts=Path(tmp) / f"{name}.jsonl")
                    outcome = executor.act(Action("tap", target="500,500"))
                    self.assertEqual(outcome.status, "dry_run")
                    executor.close()

    def test_fake_transports_satisfy_protocols(self):
        self.assertIsInstance(FakeAdbDevice(), AdbRunner)
        self.assertIsInstance(FakeWdaTransport(), HttpTransport)


if __name__ == "__main__":
    unittest.main()
