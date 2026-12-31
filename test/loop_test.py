"""Run the eight portable Loop reducer cases in a temporary workspace."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOP = HERE.parent / "loop"
sys.path.insert(0, str(LOOP))
from criteria import loop_criteria, loop_digest
sys.path.pop(0)


def check(value, message):
    if not value:
        raise AssertionError(message)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def exercise(root):
    def step(name, state, event=None, failure=None):
        source = write(root / (name + ".input.json"), state)
        output = root / (name + ".output.json")
        report = root / (name + ".receipt.json")
        args = [sys.executable, "-IBS", LOOP / "controller.py", "-Root", root,
                "-ControllerPath", source, "-OutputPath", output, "-ReportPath", report]
        if event is not None:
            args += ["-EventPath", write(root / (name + ".event.json"), event)]
        result = subprocess.run(args, capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
        check(result.returncode == int(bool(failure)), (name, result.stderr, result.stdout))
        decision = json.loads(report.read_bytes())
        if failure:
            check(decision["status"] == "BLOCK" and failure in " ".join(decision["errors"]), decision)
            check(not output.exists(), name)
            return
        check(decision["status"] == "PASS" and not result.stderr, decision)
        saved = json.loads(output.read_bytes())
        check(decision["controllerPath"] == str(source) and decision["loopId"] == saved["loopId"]
              and decision["terminalStatus"] == saved["terminal"]["status"], name)
        if event is not None:
            check(decision["eventPath"] == str(args[-1]) and decision["eventId"] == event["eventId"]
                  and saved["loopId"] == event["loopId"] and saved["progressLedger"]
                  and all(saved["progressLedger"][-1][key] == event[key]
                          for key in ("eventId", "iteration", "actionSummary")), name)
        else:
            check(decision["eventPath"] is None and decision["eventId"] == "", name)
        return saved

    write(root / "governance/workflow-transitions.json", {"stages": ["Build"]})
    state = json.loads((HERE / "base-state.json").read_bytes())
    state["targetCriteriaSha256"] = loop_digest(loop_criteria(state["targetCriteria"]))
    initial = step("init", state)
    check(initial["terminal"]["status"] == "RUNNING", "initial status")
    state["targetCriteria"][0]["description"] = "Different criterion"
    step("changed", state, failure="targetCriteria hash mismatch")
    update = dict(criterionId="check-one", status="PASS", evidenceRefs=[], validatorResultRef=None)
    event = dict(schemaVersion=1, control="CONTINUE", eventVersion="1.0.0", eventId="step1",
                 loopId="demo-loop", iteration=1, actionSummary="Check local fixture",
                 recordedAt="2026-01-01T00:01:00Z", tokenDelta=1, elapsedMinutes=1,
                 progressFingerprint="a" * 64, criterionUpdates=[update])
    step("missing-evidence", initial, event, "PASS requires evidence")
    update.update(evidenceRefs=["E-local-evidence"], validatorResultRef="local-result")
    # In-process checks complement the eight original isolated CLI cases.
    sys.path.insert(0, str(LOOP))
    try:
        from controller import loop_review
    finally:
        sys.path.pop(0)
    blank = dict(initial, evidenceVerificationMode="TRUSTED", evidenceIndexRef="")
    errors = loop_review(root, blank, event)
    check(errors == ["TRUSTED loop requires evidenceIndexRef or EvidenceIndexPath",
                     "criterion[check-one] evidence is not indexed: E-local-evidence",
                     "criterion[check-one] validator result is not indexed: local-result"], errors)
    passed = step("passed", initial, event)
    check(passed["terminal"]["status"] == "TARGET_MET", "terminal status")
    check(passed["targetVerification"]["status"] == "ADVISORY_UNTRUSTED", "verification status")
    check(passed["targetCriteriaSha256"] == initial["targetCriteriaSha256"], "criteria hash")
    event.update(criterionUpdates=[], tokenDelta=100)
    progress = step("compact", initial, event)
    check(progress["nextAction"] == "WRITE_COMPACTION_HANDOFF", "compaction")
    event.update(eventId="step2", iteration=2, elapsedMinutes=2, recordedAt="2026-01-01T00:02:00Z")
    step("no-handoff", progress, event, "compaction handoff is required")
    event.update(compactionHandoffRef="handoff.md", tokenDelta=1)
    stalled = step("stall", progress, event)
    check(stalled["terminal"]["status"] == "DOOM_LOOP", "stall")
    target = write(root / "outside-link-target.json", {"schemaVersion": 1})
    (root / "link.json").symlink_to(target)
    linked = dict(initial, evidenceVerificationMode="TRUSTED", evidenceIndexRef="link.json")
    step("linked-evidence-index", linked, failure="evidence index contains a link")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="long-task-loop-") as folder:
        exercise(Path(folder).resolve())
    print("PORTABLE_LOOP=PASS cases=8")
