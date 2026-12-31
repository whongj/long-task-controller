"""Exercise the public migration command using disposable 1.1.1 states."""
import hashlib
import json
import os
import runpy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
LOOP = HERE.parent / "loop"


def write(path, data):
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fixture_hash(rows):
    # Independent compact encoding for these ASCII fixtures.
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def interrupt_migration():
    """Run in a child only. Exit after a real, durable state write, before the report."""
    sys.path.insert(0, str(LOOP))
    import controller

    save = controller.loop_save

    def save_then_exit(path, value):
        digest = save(path, value)
        if path == output:
            os._exit(73)
        return digest

    sys.argv = sys.argv[2:]
    output = Path(sys.argv[sys.argv.index("-OutputPath") + 1])
    controller.loop_save = save_then_exit
    runpy.run_path(sys.argv[0], run_name="__main__")


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "governance").mkdir()
        write(self.root / "governance/workflow-transitions.json", {"stages": ["Build"]})
        self.initial = self.root / "initial.json"
        self.source = self.root / "legacy.json"
        self.output = self.root / "converted.json"
        self.report = self.root / "report.json"
        state = json.loads((HERE / "base-state.json").read_bytes())
        state["controllerVersion"] = "1.1.1"
        state["targetCriteriaSha256"] = fixture_hash(state["targetCriteria"])
        write(self.initial, state)

        # A progressed loop with a failed check, real usage and a pending handoff.
        stamp = "2026-01-01T00:01:00Z"
        state["usage"].update(iterations=1, elapsedMinutes=1, tokensUsed=100,
                              repeatedFingerprintCount=1, updatedAt=stamp)
        state["targetCriteria"][0].update(status="FAIL", evidenceRefs=["E-first"])
        state["progressLedger"].append(dict(
            iteration=1, eventId="first", actionSummary="Run the first check",
            changedCriteria=["check-one"], evidenceRefs=["E-first"], progressMade=True,
            progressFingerprint="a" * 64, tokenDelta=100, elapsedMinutes=1,
            recordedAt=stamp, compactionHandoffRef=None))
        state["compaction"]["required"] = True
        state["nextAction"] = "WRITE_COMPACTION_HANDOFF"
        write(self.source, state)

    def cli(self, *args, code=0, interrupt=False):
        child = [Path(__file__).resolve(), "--interrupt"] if interrupt else []
        result = subprocess.run([sys.executable, "-IBS", *child, *args],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                cwd=self.root, timeout=20)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result

    def migrate(self, *, snapshot=True, recover=None, code=0, interrupt=False):
        args = [LOOP / "migrate.py", "-Root", self.root, "-ControllerPath", self.source,
                "-OutputPath", self.output, "-ReportPath", self.report]
        if snapshot:
            args.extend(["-InitialControllerPath", self.initial])
        if recover is not None:
            args.extend(["--recover-output-sha256", recover])
        before = (self.source.read_bytes(), self.initial.read_bytes())
        result = self.cli(*args, code=code, interrupt=interrupt)
        self.assertEqual(before, (self.source.read_bytes(), self.initial.read_bytes()))
        return result

    def check_conversion(self, initial):
        report = json.loads(self.report.read_bytes())
        self.assertEqual(report["status"], "PASS")
        self.assertTrue(report["preservedProgress"])
        self.assertEqual(report["errors"], [])
        self.assertEqual((report["fromVersion"], report["toVersion"]), ("1.1.1", "1.2.0"))
        for key, path in (("controller", self.source), ("initialController", initial),
                          ("output", self.output)):
            self.assertEqual(report[key + "Path"], str(path))
            self.assertEqual(report[key + "Sha256"], sha(path))
        expected = json.loads(self.source.read_bytes())
        fixed = [{k: row[k] for k in ("criterionId", "description", "validatorRef")}
                 for row in expected["targetCriteria"]]
        expected.update(controllerVersion="1.2.0", targetCriteriaSha256=fixture_hash(fixed))
        self.assertEqual(json.loads(self.output.read_bytes()), expected)

    def check_blocked(self, error, **options):
        self.migrate(code=1, **options)
        self.assertFalse(self.output.exists())
        report = json.loads(self.report.read_bytes())
        self.assertEqual(report["status"], "BLOCK")
        self.assertFalse(report["preservedProgress"])
        self.assertIn(error, " ".join(report["errors"]))

    def test_unstarted_state_is_its_own_snapshot(self):
        self.source.write_bytes(self.initial.read_bytes())
        self.migrate(snapshot=False)
        self.check_conversion(self.source)

    def test_progress_survives_and_accepts_the_next_event(self):
        self.migrate()
        self.check_conversion(self.initial)
        event = self.root / "event.json"
        next_state = self.root / "next.json"
        write(event, dict(schemaVersion=1, eventVersion="1.0.0", eventId="second",
                          loopId="demo-loop", iteration=2, control="CONTINUE",
                          recordedAt="2026-01-01T00:02:00Z", elapsedMinutes=2, tokenDelta=5,
                          actionSummary="Recheck", progressFingerprint="b" * 64,
                          compactionHandoffRef="handoff.md", criterionUpdates=[
                              dict(criterionId="check-one", status="PASS",
                                   evidenceRefs=["E-second"], validatorResultRef="check-result")]))
        self.cli(LOOP / "controller.py", "-Root", self.root, "-ControllerPath", self.output,
                 "-EventPath", event, "-OutputPath", next_state)
        state = json.loads(next_state.read_bytes())
        self.assertEqual([e["eventId"] for e in state["progressLedger"]], ["first", "second"])
        self.assertEqual(state["usage"]["tokensUsed"], 105)
        self.assertEqual(state["targetCriteria"][0]["evidenceRefs"], ["E-first", "E-second"])
        self.assertEqual(state["terminal"]["status"], "TARGET_MET")
        self.assertEqual(state["targetVerification"]["status"], "ADVISORY_UNTRUSTED")

    def trusted_progress(self, *, wrong_order=False):
        # The legacy binding sorts IDs without regard to case. Keep its order
        # explicit here rather than using the implementation's sorting helper.
        records = []
        for key in ("E-a", "E-B"):
            file = self.root / (key + ".json")
            write(file, {"result": key})
            records.append(dict(evidenceId=key, sha256=sha(file)))
        refs = ["E-B", "E-a"]
        stamp = "2026-01-01T00:01:00Z"
        result = self.root / "result.json"
        write(result, dict(
            schemaVersion=1, validatorResultRef="result", validatorRef="local-verifier",
            validatorVersion="1", validatorSourceRef="fixture", status="PASS",
            evidenceRefs=refs, loopId="demo-loop", projectId="demo", checkedAt=stamp,
            inputEvidenceSha256=fixture_hash(records[::-1] if wrong_order else records),
            provenance=dict(kind="AUTOMATED", actor="fixture", recordedAt=stamp)))
        index = self.root / "index.json"
        write(index, dict(
            schemaVersion=1, indexId="example", loopId="demo-loop", projectId="demo",
            evidence=[dict(row, sourceRef=row["evidenceId"] + ".json") for row in records],
            validatorResults=[dict(validatorResultRef="result", sourceRef=result.name,
                                   sha256=sha(result))]))

        initial = json.loads(self.initial.read_bytes())
        current = json.loads(self.source.read_bytes())
        for state in (initial, current):
            state.update(evidenceVerificationMode="TRUSTED", evidenceIndexRef=index.name,
                         evidenceIndexSha256=sha(index))
            state["targetCriteria"].append(dict(state["targetCriteria"][0], criterionId="check-two",
                                                status="PENDING", evidenceRefs=[]))
        current["targetCriteriaSha256"] = initial["targetCriteriaSha256"] = fixture_hash(
            initial["targetCriteria"])
        current["targetCriteria"][0].update(status="PASS", evidenceRefs=refs,
                                            validatorResultRef="result")
        current["progressLedger"][0]["evidenceRefs"] = refs
        write(self.initial, initial)
        write(self.source, current)

    def test_trusted_mixed_case_evidence_survives_migration_and_validation(self):
        self.trusted_progress()
        self.migrate()
        self.check_conversion(self.initial)
        checked = self.root / "checked.json"
        self.cli(LOOP / "controller.py", "-Root", self.root, "-ControllerPath", self.output,
                 "-OutputPath", checked)
        self.assertEqual(checked.read_bytes(), self.output.read_bytes())

    def test_rejects_an_incorrect_evidence_binding(self):
        self.trusted_progress(wrong_order=True)
        self.check_blocked("validator result input evidence hash mismatch")

    def test_progress_requires_original_snapshot(self):
        self.check_blocked("original initialization snapshot", snapshot=False)

    def test_rejects_a_modified_initial_snapshot(self):
        snapshot = json.loads(self.initial.read_bytes())
        snapshot["targetCriteria"][0]["description"] += " (edited)"
        write(self.initial, snapshot)
        self.check_blocked("initial legacy targetCriteria hash mismatch")

    def test_rejects_drift_and_invalid_progress(self):
        original = self.source.read_bytes()
        for field, error in (("projectId", "identity/baseline mismatch"),
                             ("description", "fixed target definition drift"),
                             ("maxTokens", "budget differs"),
                             ("tokensUsed", "progressLedger token total"),
                             ("controllerVersion", "1.1.1 only")):
            with self.subTest(field=field):
                self.report = self.root / (field + ".report.json")
                self.source = self.root / (field + ".legacy.json")
                state = json.loads(original)
                if field == "description":
                    state["targetCriteria"][0][field] += " (changed)"
                elif field == "maxTokens":
                    state["budgets"][field] += 1
                elif field == "tokensUsed":
                    state["usage"][field] += 1
                else:
                    state[field] = "other"
                write(self.source, state)
                self.check_blocked(error)

    def test_interrupt_then_recover_only_the_report(self):
        self.migrate(interrupt=True, code=73)
        self.assertFalse(self.report.exists())
        saved = self.output.read_bytes()
        stat = self.output.stat()
        digest = sha(self.output)
        for recovery, error in ((None, "already exists"), ("0" * 64, "digest mismatch")):
            failure = self.migrate(code=1, recover=recovery)
            self.assertIn(error, failure.stderr)
            self.assertFalse(self.report.exists())
        self.migrate(recover=digest)
        self.check_conversion(self.initial)
        report = self.report.read_bytes()
        self.assertIn("already exists", self.migrate(code=1, recover=digest).stderr)
        self.assertEqual(self.report.read_bytes(), report)
        self.assertEqual(self.output.read_bytes(), saved)
        self.assertEqual(self.output.stat().st_ino, stat.st_ino)
        self.assertEqual(self.output.stat().st_mtime_ns, stat.st_mtime_ns)

    def test_existing_report_blocks_a_new_conversion(self):
        prior = b'{"status":"PASS","from":"other run"}'
        self.report.write_bytes(prior)
        failure = self.migrate(code=1)
        self.assertIn("already exists", failure.stderr)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.report.read_bytes(), prior)

    def test_recovery_requires_saved_output(self):
        failure = self.migrate(recover="0" * 64, code=1)
        self.assertIn("needs the saved output", failure.stderr)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.report.exists())

    def test_matching_digest_alone_cannot_authorize_different_bytes(self):
        self.migrate(interrupt=True, code=73)
        changed = self.output.read_bytes() + b" "
        self.output.write_bytes(changed)
        failure = self.migrate(recover=sha(self.output), code=1)
        self.assertIn("does not reproduce", failure.stderr)
        self.assertFalse(self.report.exists())
        self.assertEqual(self.output.read_bytes(), changed)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--interrupt"]:
        interrupt_migration()
    else:
        unittest.main()
