"""Secret vault indirection + redaction boundary tests.

Covers: scoped resolution, unknown/malformed handles failing closed, encrypted
file vault at-rest checks, actuator-only resolution with domain/app/target
scoping, secret absence from prompt/log/screenshot/receipt fixtures, and the
pluggable vault interface.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from savvy.actuator import Actuator  # noqa: E402
from savvy.api import Savvy  # noqa: E402
from savvy.config import SavvyConfig  # noqa: E402
from savvy.gate import Action, ActuationMode, GateDecision, classify  # noqa: E402
from savvy.locate import Element  # noqa: E402
from savvy.observe import Observation  # noqa: E402
from savvy.planner import LinePlanner, PlannerError, build_plan_prompt  # noqa: E402
from savvy.plugs import PlugRegistry, default_registry  # noqa: E402
from savvy.privacy import (  # noqa: E402
    known_secret_values,
    redact_for_model,
    redact_for_receipt,
    redact_payload,
)
from savvy.receipts import ReceiptLog, verify  # noqa: E402
from savvy.identity_gate import IdentityVerdict  # noqa: E402
from savvy.readback import ReadBackSnapshot, ReadBackSpec, WriteReadBack  # noqa: E402
from savvy.vault import (  # noqa: E402
    EncryptedFileVault,
    InMemoryVault,
    SecretScope,
    SecretScopeError,
    SecretVault,
    SecretVaultError,
    UnknownSecretError,
    VaultDecryptionError,
    has_placeholder,
    mask_placeholders,
    resolve_text,
    strip_placeholders,
)

SECRET = "V4ult-S3cret-9182"


def make_vault():
    vault = InMemoryVault()
    vault.put(
        "bank_password",
        SECRET,
        domains=("bank.example",),
        apps=("browser",),
        targets=("login-password",),
        actions=("type",),
    )
    return vault


ALLOWED_SCOPE = SecretScope(domain="bank.example", app="browser",
                            target="login-password")


class FakeExecutor:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def run(self, command):
        self.calls.append(command)
        if self.error is not None:
            raise self.error
        return "ok"


class VaultFakeClock:
    """Deterministic clock for the read-back poller."""

    def __init__(self, now=0):
        self.now = now

    def now_ms(self):
        return self.now


class VaultFakeSleeper:
    def __init__(self, clock):
        self.clock = clock

    def sleep_ms(self, ms):
        self.clock.now += ms


class VaultFakeProbe:
    """First capture is the before state, later captures show a change."""

    def __init__(self):
        self.calls = 0

    def capture(self, action, element):
        self.calls += 1
        frame = "frame-a" if self.calls == 1 else "frame-b"
        return ReadBackSnapshot(window_key="win-1", frame_sha256=frame,
                                target_present=True, target_enabled=True,
                                target_value=None, captured_at_ms=1000 + self.calls)


class OkIdentityGate:
    """Stub gate: vault tests focus on scoping, identity is asserted elsewhere."""

    def verify(self, planned_context):
        return IdentityVerdict(ok=True, reason_code="ok", detail="stubbed",
                               confidence=1.0)


def live_plugs():
    """identity gate + read-back plugs required for live writes."""
    clock = VaultFakeClock()
    return {
        "identity_gate": OkIdentityGate(),
        "readback": WriteReadBack(
            VaultFakeProbe(), clock=clock, sleeper=VaultFakeSleeper(clock),
            default_spec=ReadBackSpec(kind="state_changed")),
    }


def PLANNED():
    # An opaque context: the stub identity gate only checks presence.
    return object()


class FakeTransport:
    def __init__(self, chunks=(), error=None):
        self.chunks = list(chunks)
        self.error = error
        self.messages = None

    def stream(self, messages, model):
        self.messages = messages
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error


class FakePlanner:
    def __init__(self):
        self.intents = []

    def plan(self, intent):
        self.intents.append(intent)
        return iter(["say ok"])


class FakeDecider:
    def __init__(self):
        self.questions = []

    def speech_for_me(self, question):
        from savvy.decider import Judgment

        self.questions.append(question)
        return Judgment(name="speech_for_me", value=True, reason="test", confidence=1.0)


class InMemoryVaultTests(unittest.TestCase):
    def test_scoped_resolve_allowed(self):
        vault = make_vault()
        self.assertEqual(vault.names(), ("bank_password",))
        self.assertEqual(vault.values(), (SECRET,))
        self.assertEqual(
            vault.resolve("bank_password", scope=ALLOWED_SCOPE, action="type"),
            SECRET,
        )
        # URL-shaped domain and mixed case normalize to the same scope.
        self.assertEqual(
            vault.resolve(
                "bank_password",
                scope={"domain": "https://BANK.example/login", "app": "Browser",
                       "target": "Login-Password"},
                action="TYPE",
            ),
            SECRET,
        )

    def test_wrong_scope_or_action_denied_without_leaking_value(self):
        vault = make_vault()
        for scope, action in (
            (SecretScope(domain="evil.example", app="browser", target="login-password"), "type"),
            (SecretScope(domain="bank.example", app="terminal", target="login-password"), "type"),
            (SecretScope(domain="bank.example", app="browser", target="other-field"), "type"),
            (SecretScope(domain="bank.example", app="browser", target="login-password"), "script"),
            (None, "type"),
        ):
            with self.subTest(scope=scope, action=action):
                with self.assertRaises(SecretScopeError) as ctx:
                    vault.resolve("bank_password", scope=scope, action=action)
                self.assertNotIn(SECRET, str(ctx.exception))

    def test_unknown_handle_fails_closed(self):
        vault = make_vault()
        with self.assertRaises(UnknownSecretError) as ctx:
            vault.resolve("missing", scope=ALLOWED_SCOPE, action="type")
        self.assertIn("missing", str(ctx.exception))
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_put_requires_value_name_and_scope(self):
        vault = InMemoryVault()
        with self.assertRaises(ValueError):
            vault.put("no_scope", SECRET)
        with self.assertRaises(ValueError):
            vault.put("bad name", SECRET, domains=("bank.example",))
        with self.assertRaises(ValueError):
            vault.put("empty", "", domains=("bank.example",))
        with self.assertRaises(ValueError):
            vault.put("no_action", SECRET, domains=("bank.example",), actions=())
        self.assertEqual(vault.names(), ())

    def test_wildcard_domain_matches_subdomain(self):
        vault = InMemoryVault()
        vault.put("token", SECRET, domains=("*.example.com",))
        scope = SecretScope(domain="app.example.com")
        self.assertEqual(vault.resolve("token", scope=scope, action="type"), SECRET)
        with self.assertRaises(SecretScopeError):
            vault.resolve("token", scope=SecretScope(domain="example.org"), action="type")

    def test_repr_and_str_never_contain_value(self):
        vault = make_vault()
        self.assertNotIn(SECRET, repr(vault))
        self.assertNotIn(SECRET, str(vault))

    def test_remove(self):
        vault = make_vault()
        self.assertTrue(vault.remove("bank_password"))
        self.assertFalse(vault.remove("bank_password"))
        self.assertEqual(vault.names(), ())


class EncryptedFileVaultTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "vault.json"

    def test_encrypts_at_rest_and_reloads(self):
        vault = EncryptedFileVault(self.path, "correct horse battery staple")
        vault.put(
            "bank_password",
            SECRET,
            domains=("bank.example",),
            apps=("browser",),
            targets=("login-password",),
        )
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, raw)
        self.assertNotIn(SECRET, repr(vault))

        reloaded = EncryptedFileVault(self.path, "correct horse battery staple")
        self.assertEqual(reloaded.names(), ("bank_password",))
        self.assertEqual(
            reloaded.resolve("bank_password", scope=ALLOWED_SCOPE, action="type"),
            SECRET,
        )
        self.assertEqual(reloaded.values(), (SECRET,))

    def test_wrong_passphrase_fails_closed(self):
        vault = EncryptedFileVault(self.path, "right-passphrase", iterations=1000)
        vault.put("bank_password", SECRET, domains=("bank.example",))
        with self.assertRaises(VaultDecryptionError) as ctx:
            EncryptedFileVault(self.path, "wrong-passphrase", iterations=1000)
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_tampered_ciphertext_fails_closed(self):
        vault = EncryptedFileVault(self.path, "passphrase", iterations=1000)
        vault.put("bank_password", SECRET, domains=("bank.example",))
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        entry = payload["entries"]["bank_password"]
        ciphertext = entry["ciphertext"]
        flipped = ("0" if ciphertext[0] != "0" else "1") + ciphertext[1:]
        entry["ciphertext"] = flipped
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(VaultDecryptionError):
            EncryptedFileVault(self.path, "passphrase", iterations=1000)

    def test_remove_persists(self):
        vault = EncryptedFileVault(self.path, "passphrase", iterations=1000)
        vault.put("bank_password", SECRET, domains=("bank.example",))
        self.assertTrue(vault.remove("bank_password"))
        reloaded = EncryptedFileVault(self.path, "passphrase", iterations=1000)
        self.assertEqual(reloaded.names(), ())


class PlaceholderTests(unittest.TestCase):
    def test_resolve_text_replaces_handles(self):
        vault = make_vault()
        self.assertTrue(has_placeholder("type {{secret:bank_password}}"))
        self.assertFalse(has_placeholder("type hello"))
        self.assertEqual(
            resolve_text("type {{ secret:bank_password }}", vault,
                         scope=ALLOWED_SCOPE, action="type"),
            f"type {SECRET}",
        )
        self.assertEqual(
            mask_placeholders("type {{secret:bank_password}}"),
            "type [SECRET]",
        )
        self.assertEqual(
            strip_placeholders("{{secret:bank_password}}"),
            "",
        )

    def test_unknown_malformed_and_missing_vault_fail_closed(self):
        vault = make_vault()
        with self.assertRaises(UnknownSecretError):
            resolve_text("{{secret:missing}}", vault,
                         scope=ALLOWED_SCOPE, action="type")
        with self.assertRaises(SecretVaultError):
            resolve_text("{{secret:}}", vault,
                         scope=ALLOWED_SCOPE, action="type")
        with self.assertRaises(SecretVaultError):
            resolve_text("{{secret:bad name}}", vault,
                         scope=ALLOWED_SCOPE, action="type")
        with self.assertRaises(SecretVaultError):
            resolve_text("{{secret:bank_password}}", None,
                         scope=ALLOWED_SCOPE, action="type")
        with self.assertRaises(SecretVaultError):
            resolve_text("{{secret:bank_password", vault,
                         scope=ALLOWED_SCOPE, action="type")

    def test_gate_allows_placeholder_but_blocks_literal_credentials(self):
        _risk, decision, _ = classify(
            Action(kind="type", text="{{secret:bank_password}}"))
        self.assertIs(decision, GateDecision.ALLOW)
        _risk, decision, _ = classify(
            Action(kind="type", text="password: hunter2"))
        self.assertIs(decision, GateDecision.BLOCK)
        _risk, decision, _ = classify(
            Action(kind="type", text="password is {{secret:bank_password}}"))
        self.assertIs(decision, GateDecision.BLOCK)


class ActuatorSecretTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.receipts = ReceiptLog(self.path)
        self.vault = make_vault()

    def records(self):
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def assert_secret_absent_everywhere(self, outcome):
        serialized = json.dumps({
            "outcome": {
                "status": outcome.status,
                "command": outcome.command,
                "reason": outcome.reason,
                "kind": outcome.action.kind,
                "text": outcome.action.text,
                "target": outcome.action.target,
            },
            "receipts": self.records(),
        })
        self.assertNotIn(SECRET, serialized)
        if self.path.exists():
            self.assertNotIn(SECRET, self.path.read_text(encoding="utf-8"))

    def test_domain_scoped_typing_allowed(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE,
                            executor=executor, vault=self.vault,
                            **live_plugs())
        outcome = actuator.act(
            Action(kind="type", text="{{secret:bank_password}}"),
            None, None, scope=ALLOWED_SCOPE, planned_context=PLANNED(),
        )
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(executor.calls, [f"input text '{SECRET}'"])
        self.assertIn("[SECRET]", outcome.command)
        self.assert_secret_absent_everywhere(outcome)
        self.assertEqual(self.records()[-1]["payload"]["status"], "executed")
        ok, message = verify(self.path)
        self.assertTrue(ok, message)

    def test_scope_mapping_accepted(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE,
                            executor=executor, vault=self.vault,
                            **live_plugs())
        outcome = actuator.act(
            Action(kind="type", text="{{secret:bank_password}}"),
            None, None, planned_context=PLANNED(),
            scope={"domain": "bank.example", "app": "browser",
                   "target": "login-password"},
        )
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(len(executor.calls), 1)
        self.assert_secret_absent_everywhere(outcome)

    def test_domain_scoped_typing_blocked_for_wrong_scope(self):
        for scope in (
            SecretScope(domain="evil.example", app="browser", target="login-password"),
            SecretScope(domain="bank.example", app="notes", target="login-password"),
            SecretScope(domain="bank.example", app="browser", target="other-field"),
            None,
        ):
            with self.subTest(scope=scope):
                executor = FakeExecutor()
                actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE,
                                    executor=executor, vault=self.vault,
                                    **live_plugs())
                outcome = actuator.act(
                    Action(kind="type", text="{{secret:bank_password}}"),
                    None, None, scope=scope, planned_context=PLANNED(),
                )
                self.assertEqual(outcome.status, "blocked")
                self.assertIn("secret denied", outcome.reason)
                self.assertEqual(executor.calls, [])
                self.assert_secret_absent_everywhere(outcome)
        ok, message = verify(self.path)
        self.assertTrue(ok, message)

    def test_unknown_handle_fails_closed(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE,
                            executor=executor, vault=self.vault,
                            **live_plugs())
        outcome = actuator.act(
            Action(kind="type", text="{{secret:does_not_exist}}"),
            None, None, scope=ALLOWED_SCOPE, planned_context=PLANNED(),
        )
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("unknown secret handle", outcome.reason)
        self.assertEqual(executor.calls, [])
        self.assert_secret_absent_everywhere(outcome)
        ok, message = verify(self.path)
        self.assertTrue(ok, message)

    def test_missing_vault_fails_closed(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE,
                            executor=executor, **live_plugs())
        outcome = actuator.act(
            Action(kind="type", text="{{secret:bank_password}}"),
            None, None, scope=ALLOWED_SCOPE, planned_context=PLANNED(),
        )
        self.assertEqual(outcome.status, "blocked")
        self.assertIn("secret denied", outcome.reason)
        self.assertEqual(executor.calls, [])

    def test_dry_run_masks_command(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, executor=executor, vault=self.vault)
        outcome = actuator.act(
            Action(kind="type", text="{{secret:bank_password}}"),
            None, None, scope=ALLOWED_SCOPE, planned_context=PLANNED(),
        )
        self.assertEqual(outcome.status, "dry_run")
        self.assertEqual(executor.calls, [])
        self.assertIn("[SECRET]", outcome.command)
        self.assert_secret_absent_everywhere(outcome)

    def test_executor_error_redacts_secret(self):
        executor = FakeExecutor(error=RuntimeError(f"failed typing {SECRET}"))
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE,
                            executor=executor, vault=self.vault,
                            **live_plugs())
        outcome = actuator.act(
            Action(kind="type", text="{{secret:bank_password}}"),
            None, None, scope=ALLOWED_SCOPE, planned_context=PLANNED(),
        )
        self.assertEqual(outcome.status, "blocked")
        self.assertNotIn(SECRET, outcome.reason)
        self.assert_secret_absent_everywhere(outcome)
        self.assertEqual(self.records()[-1]["payload"]["reason"], "executor error")

    def test_placeholder_in_target_or_non_type_action_denied(self):
        executor = FakeExecutor()
        actuator = Actuator(self.receipts, mode=ActuationMode.DRIVE,
                            executor=executor, vault=self.vault,
                            **live_plugs())
        target_outcome = actuator.act(
            Action(kind="type", text="hello", target="{{secret:bank_password}}"),
            None, None, scope=ALLOWED_SCOPE, planned_context=PLANNED(),
        )
        self.assertEqual(target_outcome.status, "blocked")
        script_outcome = actuator.act(
            Action(kind="script", text="{{secret:bank_password}}"),
            None, None, scope=ALLOWED_SCOPE, planned_context=PLANNED(),
        )
        self.assertEqual(script_outcome.status, "blocked")
        self.assertEqual(executor.calls, [])


class RedactionBoundaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"
        self.vault = make_vault()

    def test_secret_absent_from_prompt_fixture(self):
        prompt = build_plan_prompt(
            f"type {SECRET} into the bank form",
            skills=f"- bank: remember {SECRET}",
            secrets=self.vault,
        )
        self.assertNotIn(SECRET, prompt)
        self.assertIn("[SECRET]", prompt)
        handle_prompt = build_plan_prompt(
            "type {{secret:bank_password}} into the bank form",
            secrets=self.vault,
        )
        self.assertNotIn(SECRET, handle_prompt)
        self.assertIn("{{secret:bank_password}}", handle_prompt)

    def test_secret_absent_from_planner_messages_and_errors(self):
        transport = FakeTransport(["say ok\n"])
        planner = LinePlanner(
            transport, "fake:scripted", f"System prompt {SECRET}",
            secrets=self.vault,
        )
        list(planner.plan(f"use {SECRET} and {{{{secret:bank_password}}}}"))
        wire = json.dumps(transport.messages)
        self.assertNotIn(SECRET, wire)
        self.assertIn("[SECRET]", wire)
        self.assertIn("{{secret:bank_password}}", wire)

        failing = FakeTransport(["say ok\n"], error=RuntimeError(f"echo {SECRET}"))
        planner = LinePlanner(failing, "fake:scripted", "sys", secrets=self.vault)
        with self.assertRaises(PlannerError) as ctx:
            list(planner.plan(f"use {SECRET}"))
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_secret_absent_from_receipts_and_facade_inputs(self):
        receipts = ReceiptLog(self.path)
        planner = FakePlanner()
        decider = FakeDecider()
        executor = FakeExecutor()
        savvy = Savvy(
            SavvyConfig(mode="live"),
            receipts,
            decider=decider,
            planner=planner,
            actuator_executor=executor,
            vault=self.vault,
            identity_gate=OkIdentityGate(),
            readback=live_plugs()["readback"],
        )
        self.assertIn("vault", savvy.component_names())
        savvy.decide(f"use {SECRET} now")
        savvy.plan(f"type {SECRET} then {{{{secret:bank_password}}}}")
        outcome = savvy.act(
            Action(kind="type", text="{{secret:bank_password}}"),
            scope=ALLOWED_SCOPE, planned_context=PLANNED(),
        )
        self.assertEqual(outcome.status, "executed")
        self.assertEqual(executor.calls, [f"input text '{SECRET}'"])
        self.assertNotIn(SECRET, decider.questions[0])
        self.assertNotIn(SECRET, planner.intents[0])
        self.assertIn("{{secret:bank_password}}", planner.intents[0])
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, raw)
        self.assertNotIn(SECRET, savvy.redacted())
        ok, message = verify(self.path)
        self.assertTrue(ok, message)

    def test_receipt_log_rejects_known_secret_value(self):
        log = ReceiptLog(self.path, secrets=self.vault)
        with self.assertRaises(ValueError) as ctx:
            log.append("log", {"note": f"value is {SECRET}"})
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertFalse(self.path.exists())

        bound = ReceiptLog(self.path)
        bound.bind_secrets(self.vault)
        with self.assertRaises(ValueError):
            bound.append("log", {"nested": [{"ok": f"{SECRET}"}]})
        self.assertFalse(self.path.exists())

    def test_secret_absent_from_screenshot_metadata_fixture(self):
        element = Element(
            ref=1, source="dom", role="password",
            name=f"password field {SECRET}",
            bounds=(10, 20, 100, 30), enabled=True, score=1.0,
        )
        observation = Observation(
            frame=b"\x00" * 16, width=4, height=4, changed=[(0, 0)],
            elements=[element], error=f"capture: {SECRET}",
        )
        metadata = observation.metadata(secrets=self.vault)
        wire = json.dumps(metadata)
        self.assertNotIn(SECRET, wire)
        self.assertIn("[SECRET]", wire)
        self.assertEqual(metadata["width"], 4)
        self.assertEqual(len(metadata["frame_sha256"]), 64)
        summary = observation.summary(secrets=self.vault)
        self.assertNotIn(SECRET, summary)
        self.assertIn("[SECRET]", summary)

    def test_log_fixture_and_helpers_redact_serialized_output(self):
        fixture = {
            "level": "info",
            "message": f"typed {SECRET} into bank form",
            "contact": "alice@example.com",
            "nested": [{"note": f"token: {SECRET}"}],
        }
        cleaned = redact_payload(fixture, secrets=self.vault)
        wire = json.dumps(cleaned)
        self.assertNotIn(SECRET, wire)
        self.assertNotIn("alice@example.com", wire)
        self.assertIn("[SECRET]", wire)
        self.assertIn("[EMAIL]", wire)

        self.assertNotIn(SECRET, redact_for_model(f"log {SECRET}", secrets=self.vault))
        self.assertNotIn(
            SECRET, redact_for_receipt(f"receipt {SECRET}", secrets=self.vault)
        )
        self.assertEqual(known_secret_values(self.vault), (SECRET,))
        once = redact_for_model(f"a {SECRET} b", secrets=self.vault)
        self.assertEqual(redact_for_model(once, secrets=self.vault), once)


class CustomVault:
    """Third-party read-only vault plug: resolves one handle with a fixed value."""

    def __init__(self, value=SECRET):
        self._value = value

    def names(self):
        return ("custom",)

    def resolve(self, name, *, scope=None, action=""):
        if name != "custom":
            raise UnknownSecretError(f"unknown secret handle {name!r}")
        if scope is None or scope.domain != "custom.example":
            raise SecretScopeError("secret 'custom' is not allowed for this scope")
        return self._value


class VaultPlugTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "receipts.jsonl"

    def test_vault_interface_plug_registration_and_injection(self):
        registry = PlugRegistry()
        registry.register("vault", "custom", lambda: CustomVault())
        vault = registry.create("vault", "custom")
        self.assertIsInstance(vault, SecretVault)
        self.assertEqual(vault.names(), ("custom",))

        executor = FakeExecutor()
        actuator = Actuator(
            ReceiptLog(self.path), mode=ActuationMode.DRIVE,
            executor=executor, vault=vault, **live_plugs(),
        )
        allowed = actuator.act(
            Action(kind="type", text="{{secret:custom}}"), None, None,
            scope=SecretScope(domain="custom.example"), planned_context=PLANNED(),
        )
        self.assertEqual(allowed.status, "executed")
        self.assertEqual(executor.calls, [f"input text '{SECRET}'"])
        self.assertNotIn(SECRET, self.path.read_text(encoding="utf-8"))

        blocked = actuator.act(
            Action(kind="type", text="{{secret:custom}}"), None, None,
            scope=SecretScope(domain="other.example"), planned_context=PLANNED(),
        )
        self.assertEqual(blocked.status, "blocked")
        self.assertEqual(len(executor.calls), 1)

    def test_default_registry_builtin_vault_plugs(self):
        registry = default_registry()
        memory = registry.create("vault", "memory")
        self.assertIsInstance(memory, InMemoryVault)
        path = Path(self._tmp.name) / "vault.json"
        file_vault = registry.create("vault", "file-encrypted", path, "passphrase",
                                     iterations=1000)
        self.assertIsInstance(file_vault, EncryptedFileVault)


if __name__ == "__main__":
    unittest.main()
