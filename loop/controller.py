"""Apply a single Loop 1.2 event locally. No host, network or scheduler access."""
import datetime as dt
import hashlib
import os
import re
import sys
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from criteria import loop_criteria, loop_digest
from loop_io import (audit_read, document, evidence_read, governance_json, insist,
                     ledger_encode, loop_save, parity_path)
sys.path.pop(0)


def single_value_parser():
    import argparse
    class Unique(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            if self.dest in seen:
                parser.error("duplicate argument " + option_string)
            seen.add(self.dest)
            setattr(namespace, self.dest, values)

    seen = set()
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.register("action", None, Unique)
    return parser


class Checks:
    def __init__(self):
        self.errors = []

    def check(self, passed, message):
        if not passed:
            self.errors.append(message)
        return bool(passed)

    def text(self, obj, field, scope):
        if not self.check(isinstance(obj, dict) and field in obj, f"{scope}.{field} is required"):
            return ""
        value = obj[field]
        if not self.check(isinstance(value, str) and value.strip(), f"{scope}.{field} must be non-empty"):
            return ""
        return value

    def stamp(self, value, path):
        try:
            return approval_time(value)
        except (TypeError, ValueError, OverflowError):
            self.errors.append(path + " must be a valid date-time")
            return ""


def approval_time(text):
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,7}))?(Z|[+-]\d\d:[0-5]\d)", text)
    insist(match, "invalid timestamp")
    instant = dt.datetime.fromisoformat(match[1] + match[3].replace("Z", "+00:00"))
    insist(abs(instant.utcoffset()) <= dt.timedelta(hours=14), "invalid offset")
    return instant.astimezone(dt.timezone.utc).replace(tzinfo=None).isoformat() + "." + (
        match[2] or "").ljust(7, "0") + "+00:00"


def boundary_sort(text):
    # Preserve the legacy evidence ordering for punctuation.
    return text.casefold().translate(str.maketrans("_-./", "\x01\x02\x03\x04"))


def loop_evidence(root, state, v):
    evidence, validators = {}, {}
    check = v.check
    mode = state.get("evidenceVerificationMode", "ADVISORY_UNTRUSTED")
    check(mode in ("TRUSTED", "ADVISORY_UNTRUSTED"), "evidenceVerificationMode is invalid: " + mode)
    check(state.get("usageVerificationMode") in ("ADVISORY_UNTRUSTED", "HOST_RECEIPT_VERIFIED"),
          "usageVerificationMode must be ADVISORY_UNTRUSTED or HOST_RECEIPT_VERIFIED")
    check(state.get("usageVerificationMode") != "HOST_RECEIPT_VERIFIED",
          "HOST_RECEIPT_VERIFIED is unavailable until a host receipt adapter is registered")
    if mode == "TRUSTED":
        ref = state.get("evidenceIndexRef")
        if not isinstance(ref, str) or not ref.strip():
            check(False, "TRUSTED loop requires evidenceIndexRef or EvidenceIndexPath")
            return evidence, validators
        try:
            raw = evidence_read(root, state["evidenceIndexRef"], "evidence index")
        except (ValueError, OSError) as exc:
            check(False, "evidence index cannot be loaded: " + str(exc))
            return evidence, validators
        index = governance_json(raw)
        check(type(index["schemaVersion"]) is int and index["schemaVersion"] == 1, "evidence index schemaVersion must be 1")
        check(hashlib.sha256(raw).hexdigest() == state["evidenceIndexSha256"], "evidence index hash drift detected")
        for field in ("loopId", "projectId"):
            check(index[field] == state[field], f"evidence index {field} does not match controller")
        for group, records, key, label in (("evidence", evidence, "evidenceId", "evidence index"),
                                           ("validatorResults", validators, "validatorResultRef", "validator result")):
            seen = set()
            for row in index[group]:
                identity = row[key]
                check(identity.casefold() not in seen, f"duplicate {label} id: {identity}")
                seen.add(identity.casefold())
                try:
                    data = evidence_read(root, row["sourceRef"], "evidence source" if group == "evidence" else "validator result source")
                except (ValueError, OSError) as exc:
                    check(False, str(exc) + ": " + identity)
                    continue
                check(hashlib.sha256(data).hexdigest() == row["sha256"],
                      ("evidence" if group == "evidence" else label) + " hash mismatch: " + identity)
                records[identity] = row["sha256"] if group == "evidence" else data
    return evidence, validators


def check_loop_criterion(state, criterion, evidence, validators, check, update=False):
    identity, refs = criterion["criterionId"], criterion["evidenceRefs"]
    label, ref = f"criterion[{identity}]", criterion.get("validatorResultRef")
    field = label.replace("criterion[", "criterionUpdate[") if update else label
    check(criterion["status"] in ("PENDING", "PASS", "FAIL"), field + ".status is invalid")
    seen = set()
    for item in refs:
        check(re.fullmatch("E-[a-zA-Z0-9._-]+", item), field + " has invalid evidence: " + item)
        check(item not in seen, label + " has duplicate evidence: " + item)
        seen.add(item)
    if criterion["status"] != "PASS":
        return
    check(refs and ref and ref.strip(), field + " PASS requires evidence and validatorResultRef")
    if state.get("evidenceVerificationMode") != "TRUSTED":
        return
    for item in refs:
        check(item in evidence, label + " evidence is not indexed: " + item)
    if not check(ref in validators, label + " validator result is not indexed: " + (ref or "")):
        return
    result = governance_json(validators[ref])
    check(type(result["schemaVersion"]) is int and result["schemaVersion"] == 1 and result["validatorResultRef"] == ref,
          "validator result identity/schema mismatch: " + ref)
    for field in ("validatorVersion", "validatorSourceRef", "loopId", "projectId", "checkedAt", "inputEvidenceSha256", "provenance"):
        check(field in result, f"validator result field missing: {ref}.{field}")
    check(all(result[k] == state[k] for k in ("loopId", "projectId")), "validator result loop/project binding mismatch: " + ref)
    approval_time(result["checkedAt"])
    check(result["provenance"]["kind"] in ("AUTOMATED", "HUMAN_REVIEW"), "validator result provenance is invalid: " + ref)
    # The legacy validator orders evidence the same way as the progress ledger.
    items = [dict(evidenceId=k, sha256=evidence[k])
             for k in sorted(refs, key=boundary_sort) if k in evidence]
    check(result["inputEvidenceSha256"] == loop_digest(items), "validator result input evidence hash mismatch: " + ref)
    check(result["status"] == "PASS", label + " validator result is not PASS: " + ref)
    check(result["validatorRef"] == criterion["validatorRef"], label + " validator identity mismatch: " + ref)
    for item in refs:
        check(item in result["evidenceRefs"], label + " validator result does not bind evidence: " + item)


def loop_validate_state(root, docs, state, v, source=False):
    validate_time = approval_time if source else loop_time
    check = v.check
    evidence, validators = loop_evidence(root, state, v)
    check(type(state["schemaVersion"]) is int and state["schemaVersion"] == 1, "schemaVersion must be 1")
    check(state["controllerVersion"] == "1.2.0", "controllerVersion must be 1.2.0; migrate legacy state with loop/migrate.py")
    for field in ("loopId", "projectId", "objective", "workflowStage"):
        v.text(state, field, "controller")
    check(state["workflowStage"] in docs["workflowTransitions"]["stages"],
          "workflowStage is not registered: " + state["workflowStage"])
    criteria = state["targetCriteria"]
    check(criteria, "targetCriteria must contain at least one criterion")
    seen = set()
    for row in criteria:
        key = v.text(row, "criterionId", "criterion")
        check(key.casefold() not in seen, "duplicate criterionId: " + key)
        seen.add(key.casefold())
        check_loop_criterion(state, row, evidence, validators, check)
    try:
        check(loop_digest(loop_criteria(criteria)) == state["targetCriteriaSha256"], "targetCriteria hash mismatch")
    except ValueError as exc:
        check(False, "targetCriteria canonicalization failed: " + str(exc))
    check("evidenceIndexSha256" in state, "evidenceIndexSha256 is required")
    limits, usage, ledger = state["budgets"], state["usage"], state["progressLedger"]

    def integer(record, name, scope, minimum=0):
        value = record[name]
        insist(type(value) is int, f"{scope}.{name} must be an integer")
        check(value >= minimum, f"{scope}.{name} must be at least {minimum}")
        return value

    bounds = dict(iterations="maxIterations", elapsedMinutes="maxElapsedMinutes", tokensUsed="maxTokens",
                  consecutiveNoProgress="maxNoProgressIterations", repeatedFingerprintCount="maxRepeatedFingerprint")
    for used, maximum in bounds.items():
        integer(limits, maximum, "budgets", 2 if used == "repeatedFingerprintCount" else 1)
        integer(usage, used, "usage")
    interval = integer(limits, "compactionIntervalTokens", "budgets", 1)
    check(interval <= limits["maxTokens"], "compactionIntervalTokens cannot exceed maxTokens")
    for field in ("startedAt", "updatedAt"):
        validate_time(usage[field])
    check(usage["iterations"] == len(ledger), "usage.iterations must equal progressLedger length")
    ids, previous, tokens, elapsed, idle, repeated = set(), None, 0, 0, 0, 0
    for position, event in enumerate(ledger, 1):
        key = v.text(event, "eventId", "progressLedger")
        scope = f"progressLedger[{key}]"
        check(key not in ids, "duplicate progress ledger eventId: " + key)
        ids.add(key)
        check(integer(event, "iteration", scope, 1) == position, "non-contiguous progress ledger iteration: " + key)
        tokens += integer(event, "tokenDelta", scope)
        current = integer(event, "elapsedMinutes", scope)
        check(current >= elapsed, scope + ".elapsedMinutes moves backward")
        elapsed = current
        v.text(event, "actionSummary", scope)
        validate_time(event["recordedAt"])
        check({"changedCriteria", "evidenceRefs", "compactionHandoffRef"} <= event.keys(),
              scope + " lacks changedCriteria, evidenceRefs, or compactionHandoffRef")
        check(type(event["progressMade"]) is bool, scope + ".progressMade must be boolean")
        fingerprint = event["progressFingerprint"]
        check(re.fullmatch("[a-f0-9]{64}", fingerprint), scope + ".progressFingerprint is invalid")
        idle = 0 if event["progressMade"] else idle + 1
        repeated = repeated + 1 if previous == fingerprint else 1
        previous = fingerprint
    check(tokens == usage["tokensUsed"], "usage.tokensUsed must equal progressLedger token total")
    check(not ledger or elapsed == usage["elapsedMinutes"], "usage.elapsedMinutes must equal the latest ledger elapsedMinutes")
    check(idle == usage["consecutiveNoProgress"], "usage.consecutiveNoProgress does not replay from progressLedger")
    check(repeated == usage["repeatedFingerprintCount"], "usage.repeatedFingerprintCount does not replay from progressLedger")
    if not check("compaction" in state, "compaction is required"):
        check(state["terminal"]["reason"], "terminal reason is required after loop termination")
        return evidence, validators
    compact, terminal = state["compaction"], state["terminal"]
    handoff = integer(compact, "lastHandoffTokens", "compaction")
    check(handoff <= usage["tokensUsed"], "compaction.lastHandoffTokens cannot exceed usage.tokensUsed")
    check("lastHandoffRef" in compact, "compaction.lastHandoffRef is required")
    check({"reason", "decidedAt", "qvaDecisionRef"} <= terminal.keys(), "terminal reason, decidedAt and qvaDecisionRef are required")
    if terminal["status"] == "RUNNING":
        check(terminal["decidedAt"] is None, "RUNNING terminal.decidedAt must be null")
        check(all(usage[k] < limits[bounds[k]] for k in ("iterations", "elapsedMinutes", "tokensUsed")),
              "RUNNING state has already exhausted a budget")
        check(idle < limits["maxNoProgressIterations"] and repeated < limits["maxRepeatedFingerprint"],
              "RUNNING state has already reached a doom-loop threshold")
        due = usage["tokensUsed"] - handoff >= interval
        check(compact["required"] is due, "compaction.required does not match token distance from the last handoff")
        action = "WRITE_COMPACTION_HANDOFF" if due else "RUN_ITERATION"
        check(state["nextAction"] == action, "RUNNING nextAction must be " + action)
        check(any(row["status"] != "PASS" for row in criteria), "RUNNING state cannot have every target criterion PASS")
    else:
        status = terminal["status"]
        check(status in LOOP_ACTION, "terminal.status is invalid")
        check(terminal["decidedAt"] is not None, "terminal.decidedAt is required after loop termination")
        check((terminal["reason"] or "").strip(), "terminal reason is required after loop termination")
        if status == "TARGET_MET":
            check(all(row["status"] == "PASS" for row in criteria) and state["nextAction"] == LOOP_ACTION[status],
                  "TARGET_MET requires all criteria PASS and nextAction REQUEST_QVA_DECISION")
        elif status in LOOP_ACTION:
            check(state["nextAction"] == LOOP_ACTION[status], f"{status} nextAction must be {LOOP_ACTION[status]}")
    return evidence, validators


LOOP_ACTION = {"BUDGET_EXHAUSTED": "ESCALATE_TO_OWNER", "DOOM_LOOP": "ESCALATE_TO_OWNER",
               "BLOCKED": "RESOLVE_BLOCKER", "ESCALATED": "WAIT_FOR_OWNER", "CANCELLED": "NONE",
               "TARGET_MET": "REQUEST_QVA_DECISION"}


def loop_time(value):
    # Legacy events serialized DateTime through the invariant-culture string cast.
    if re.fullmatch(r"\d\d/\d\d/\d{4} \d\d:\d\d:\d\d", value):
        dt.datetime.strptime(value, "%m/%d/%Y %H:%M:%S")
        return value
    approval_time(value)
    stamp = dt.datetime.fromisoformat(value[:19])
    if value[-1] != "Z":
        stamp = stamp.replace(tzinfo=dt.datetime.fromisoformat(value[:19] + value[-6:]).tzinfo).astimezone()
    return stamp.strftime("%m/%d/%Y %H:%M:%S")


def loop_validate_event(state, event, evidence, validators, v):
    check = v.check
    usage = state["usage"]
    check(type(event["schemaVersion"]) is int and event["schemaVersion"] == 1, "event.schemaVersion must be 1")
    check(event["eventVersion"] == "1.0.0", "event.eventVersion must be 1.0.0")
    for key in ("eventId", "loopId", "actionSummary", "progressFingerprint", "recordedAt", "control"):
        v.text(event, key, "event")
    check(event["loopId"] == state["loopId"], "event.loopId does not match controller.loopId")
    for key, minimum in (("iteration", 1), ("tokenDelta", 0), ("elapsedMinutes", 0)):
        insist(type(event[key]) is int, f"event.{key} must be an integer")
        check(event[key] >= minimum, f"event.{key} must be at least {minimum}")
    check(event["iteration"] == usage["iterations"] + 1, f"event.iteration must be {usage['iterations'] + 1}")
    check(event["eventId"] not in {row["eventId"] for row in state["progressLedger"]},
          "eventId already exists in progress ledger: " + event["eventId"])
    check(re.fullmatch("[a-f0-9]{64}", event["progressFingerprint"]), "event.progressFingerprint must be a lowercase SHA-256")
    check(event["elapsedMinutes"] >= usage["elapsedMinutes"], "event.elapsedMinutes cannot move backward")
    loop_time(event["recordedAt"])
    control = event["control"]
    check(control in ("CONTINUE", "BLOCK", "ESCALATE", "CANCEL"), "event.control is invalid")
    check(control == "CONTINUE" or (event.get("controlReason") or "").strip(), "non-CONTINUE event requires controlReason")
    status = state["terminal"]["status"]
    check(status == "RUNNING", "cannot append an event to terminal loop state: " + status)
    if state.get("compaction", {}).get("required") and control == "CONTINUE":
        check((event.get("compactionHandoffRef") or "").strip(), "compaction handoff is required before the next normal iteration")
    targets = {row["criterionId"]: row for row in state["targetCriteria"]}
    seen = set()
    insist(isinstance(event.get("criterionUpdates"), list), "event.criterionUpdates is required")
    for update in event["criterionUpdates"]:
        key = v.text(update, "criterionId", "criterionUpdate")
        check(key not in seen, "duplicate criterion update: " + key)
        seen.add(key)
        if not check(key in targets, "criterion update references unknown target: " + key):
            continue
        check_loop_criterion(state, dict(update, validatorRef=targets[key]["validatorRef"]), evidence, validators, check,
                             update=True)


def loop_apply(state, event):
    targets = {row["criterionId"]: row for row in state["targetCriteria"]}
    changed, refs, progress = [], set(), False
    for update in event["criterionUpdates"]:
        key = update["criterionId"]
        target = targets[key]
        old = target["evidenceRefs"]
        merged = sorted(set(old).union(update["evidenceRefs"]), key=boundary_sort)
        ref = update.get("validatorResultRef") or None
        new_ref = ref != target["validatorResultRef"]
        status = update["status"]
        if new_ref or status != target["status"] or len(merged) > len(old):
            changed.append(key)
        if (status == "PASS" and target["status"] != "PASS") or len(merged) > len(old) or (ref and new_ref):
            progress = True
        target.update(status=status, evidenceRefs=merged, validatorResultRef=ref)
        refs.update(update["evidenceRefs"])
    ledger, usage, compact, bounds = (state[k] for k in ("progressLedger", "usage", "compaction", "budgets"))
    tokens = usage["tokensUsed"] + event["tokenDelta"]
    handoff = event.get("compactionHandoffRef")
    if (handoff or "").strip():
        progress |= handoff != compact["lastHandoffRef"]
        compact.update(lastHandoffRef=handoff, lastHandoffTokens=tokens)
    else:
        handoff = None
    stamp = loop_time(event["recordedAt"])
    fp = event["progressFingerprint"]
    repeated = usage["repeatedFingerprintCount"] + 1 if ledger and ledger[-1]["progressFingerprint"] == fp else 1
    idle = 0 if progress else usage["consecutiveNoProgress"] + 1
    usage.update(repeatedFingerprintCount=repeated, consecutiveNoProgress=idle, iterations=event["iteration"],
                 elapsedMinutes=event["elapsedMinutes"], tokensUsed=tokens, updatedAt=stamp)
    ledger.append(dict(iteration=event["iteration"], eventId=event["eventId"], actionSummary=event["actionSummary"],
                       changedCriteria=changed, evidenceRefs=sorted(refs, key=boundary_sort), progressMade=progress,
                       progressFingerprint=fp, tokenDelta=event["tokenDelta"], elapsedMinutes=event["elapsedMinutes"],
                       recordedAt=stamp, compactionHandoffRef=handoff))
    compact["required"] = tokens - compact["lastHandoffTokens"] >= bounds["compactionIntervalTokens"]
    if event["control"] != "CONTINUE":
        status = {"BLOCK": "BLOCKED", "ESCALATE": "ESCALATED", "CANCEL": "CANCELLED"}[event["control"]]
        reason = event["controlReason"]
    elif all(v["status"] == "PASS" for v in targets.values()):
        status = "TARGET_MET"
        reason = "All fixed target criteria passed; workflow transition still requires Governance Q/V/A."
        if "targetVerification" in state:
            note = ("Evidence and validator-result hashes are checked; caller-supplied usage has no host receipt and remains advisory."
                    if state.get("evidenceVerificationMode") == "TRUSTED" else "Evidence was not trusted by the loop runner.")
            state["targetVerification"].update(status="ADVISORY_UNTRUSTED", reason=note)
    elif idle >= bounds["maxNoProgressIterations"] or repeated >= bounds["maxRepeatedFingerprint"]:
        status, reason = "DOOM_LOOP", "No-progress or repeated-fingerprint budget reached."
    elif (usage["iterations"] >= bounds["maxIterations"] or usage["elapsedMinutes"] >= bounds["maxElapsedMinutes"]
          or tokens >= bounds["maxTokens"]):
        status = "BUDGET_EXHAUSTED"
        reason = "Iteration, elapsed-time, or token budget reached before all target criteria passed."
    else:
        state["nextAction"] = "WRITE_COMPACTION_HANDOFF" if compact["required"] else "RUN_ITERATION"
        return
    state["terminal"].update(status=status, reason=reason, decidedAt=stamp)
    state["nextAction"] = LOOP_ACTION[status]


def loop_review(root, state, event=None):
    v = Checks()
    try:
        transitions = document(root / "governance/workflow-transitions.json")
        evidence, validators = loop_validate_state(root, {"workflowTransitions": transitions}, state, v)
        if event is not None:
            loop_validate_event(state, event, evidence, validators, v)
    except (ValueError, TypeError, OSError, AttributeError, KeyError, OverflowError) as exc:
        v.errors.append(str(exc))
    return v.errors


def loop_convert(root, path, snapshot, output, report, recovery=None):
    """Serialize creation of the state/report pair, without a persistent lock file."""
    import fcntl
    with ExitStack() as locks:
        if snapshot is not None:
            insist(snapshot not in (output, report), "migration destination must differ from initial snapshot")
        if recovery is not None:
            insist(re.fullmatch("[0-9a-f]{64}", recovery), "invalid migration recovery digest")
            insist(output.is_file(), "migration recovery needs the saved output")
        seen = set()
        for parent in sorted({output.parent, report.parent}):
            parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(parity_path(parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            locks.callback(os.close, fd)
            st = os.fstat(fd)
            identity = st.st_dev, st.st_ino
            if identity not in seen:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.add(identity)
            insist(os.path.samestat(st, parent.stat()), "migration output directory changed")
        for dest in (report, output):
            parity_path(dest)
            if dest == output and recovery is not None:
                insist(hashlib.sha256(audit_read(dest)).hexdigest() == recovery, "migration recovery digest mismatch")
            else:
                insist(not dest.exists(), "migration destination already exists: " + str(dest))
        loop_convert_locked(root, path, snapshot, output, report, recovery)


def loop_convert_locked(root, path, snapshot, output, report, recovery):
    raw = audit_read(path)
    result = dict(schemaVersion=1, operation="WORKFLOW_LOOP_MIGRATION", fromVersion="1.1.1", toVersion="1.2.0",
                  generatedAt=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f0Z"), status="BLOCK",
                  controllerPath=str(path), controllerSha256=hashlib.sha256(raw).hexdigest(),
                  initialControllerPath=None, initialControllerSha256=None, outputPath=str(output),
                  outputSha256=None, preservedProgress=False, errors=[])
    try:
        state = governance_json(raw)
        insist(state["schemaVersion"] == 1 and state["controllerVersion"] == "1.1.1",
               "migration supports schema 1 controller 1.1.1 only")
        if state["usage"]["iterations"] > 0 or state["progressLedger"]:
            insist(snapshot, "progressed legacy state requires its original initialization snapshot")
        snapshot = snapshot or path
        original = audit_read(snapshot)
        initial = governance_json(original)
        insist(initial["schemaVersion"] == 1 and initial["controllerVersion"] == "1.1.1",
               "initial snapshot must be schema 1 controller 1.1.1")
        for key in ("iterations", "elapsedMinutes", "tokensUsed", "consecutiveNoProgress", "repeatedFingerprintCount"):
            insist(type(initial["usage"][key]) is int, f"initial usage.{key} must be integer zero")
            insist(initial["usage"][key] == 0, f"initial usage.{key} must be zero")
        insist(initial["progressLedger"] == [] and initial["terminal"]["status"] == "RUNNING",
               "initial snapshot must be unstarted and RUNNING")
        for row in initial["targetCriteria"]:
            insist(row["status"] == "PENDING" and row["evidenceRefs"] == [] and row["validatorResultRef"] is None,
                   "initial target criteria must be PENDING without progress evidence")
        insist(loop_digest(initial["targetCriteria"]) == initial["targetCriteriaSha256"],
               "initial legacy targetCriteria hash mismatch")
        result.update(initialControllerPath=str(snapshot), initialControllerSha256=hashlib.sha256(original).hexdigest())
        for key in ("loopId", "projectId", "workflowStage", "objective", "evidenceIndexRef", "evidenceIndexSha256",
                    "targetCriteriaSha256"):
            insist(state[key] == initial[key], "legacy state identity/baseline mismatch: " + key)
        fixed = loop_criteria(state["targetCriteria"])
        insist(fixed == loop_criteria(initial["targetCriteria"]), "legacy state fixed target definition drift")
        for key in ("maxIterations", "maxElapsedMinutes", "maxTokens", "maxNoProgressIterations",
                    "maxRepeatedFingerprint", "compactionIntervalTokens"):
            insist(state["budgets"][key] == initial["budgets"][key], "legacy state budget differs from initialization: " + key)
        state.update(controllerVersion="1.2.0", targetCriteriaSha256=loop_digest(fixed))
        errors = loop_review(root, state)
        insist(not errors, "migrated state validation failed: " + "; ".join(errors))
        insist(audit_read(path) == raw and audit_read(snapshot) == original, "Loop initialization changed")
        if recovery is None:
            saved = loop_save(output, state)
        else:
            saved = hashlib.sha256(ledger_encode(state)).hexdigest()
            insist(saved == recovery and audit_read(output) == ledger_encode(state),
                   "migration recovery does not reproduce saved output")
        result.update(outputSha256=saved, preservedProgress=True, status="PASS")
    except (ValueError, TypeError, OSError, AttributeError, KeyError, OverflowError) as exc:
        # A competing writer or an interrupted commit owns the existing output.
        # Never use its report slot for a losing request or failed recovery.
        if recovery is not None or output.exists():
            raise
        result["errors"].append(str(exc))
        loop_save(report, result)
        raise
    insist(audit_read(output) == ledger_encode(state), "migration result changed before report")
    loop_save(report, result)
    print("WORKFLOW_LOOP_MIGRATION=PASS; version=1.2.0; progress=preserved")


def loop_cli(command, argv):
    parser = single_value_parser()
    parser.add_argument("-Root", "--root", required=True)
    parser.add_argument("-ControllerPath", "--controller", required=True)
    parser.add_argument("-OutputPath", "--output", required=True)
    convert = command == "loop-convert"
    parser.add_argument("-ReportPath", "--report", required=convert)
    if convert:
        parser.add_argument("-InitialControllerPath", "--initial")
        parser.add_argument("--recover-output-sha256", dest="recovery",
                            help="Recompute the migration and reconstruct only a missing report for this saved state.")
    else:
        parser.add_argument("-EventPath", "--event")
        parser.add_argument("-EvidenceIndexPath", "--index")
    args, extra = parser.parse_known_args(argv)
    if extra:
        # Keep the legacy CLI diagnostic without printing the supplied value.
        name = extra[0][1:]
        if extra[0].startswith("-") and name.isascii() and name.isidentifier():
            source = "Convert-WorkflowLoopState.ps1" if convert else "Invoke-WorkflowLoopController.ps1"
            raise ValueError(f"{source}: A parameter cannot be found that matches parameter name '{name}'.")
        parser.error("unrecognized arguments: " + " ".join(extra))
    root, path, output = map(parity_path, (args.root, args.controller, args.output))
    report = parity_path(args.report) if args.report else None
    destinations = [p for p in (output, report) if p]
    for dest in destinations:
        if (convert and not (dest == output and args.recovery is not None)):
            insist(not dest.exists(), ("migration" if convert else "loop") + " destination already exists: " + str(dest))
        insist(dest != path and (convert or not args.event or dest != parity_path(args.event)), "Loop output overlaps input")
    insist(len({str(p).casefold() for p in destinations}) == len(destinations),
           "migration output and report must differ" if convert else "loop outputs must differ")
    if convert:
        return loop_convert(root, path, parity_path(args.initial) if args.initial else None, output, report, args.recovery)
    raw = audit_read(path)
    event, state, errors = None, {}, []
    try:
        state = governance_json(raw)
        insist(isinstance(state, dict), "controller must be an object")
        if args.event:
            event_path = parity_path(args.event)
            event_raw = audit_read(event_path)
            event = governance_json(event_raw)
            insist(isinstance(event, dict), "event must be an object")
        current = dict(state, evidenceIndexRef=args.index) if args.index else state
        errors = loop_review(root, current, event)
        if not errors and event is not None:
            loop_apply(state, event)
            errors = loop_review(root, dict(state, evidenceIndexRef=args.index) if args.index else state)
        insist(audit_read(path) == raw, "Loop controller changed during validation")
        if args.event:
            insist(audit_read(event_path) == event_raw, "Loop event changed during validation")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        errors.append(str(exc))
    if not isinstance(state, dict):
        state = {}
    identity = state.get("loopId", "")
    event_id = event.get("eventId", "") if isinstance(event, dict) else ""
    terminal = state.get("terminal", {})
    status = terminal.get("status", "") if isinstance(terminal, dict) else ""
    verification = "ADVISORY_UNTRUSTED" if not errors and event is not None and status == "TARGET_MET" else "UNTRUSTED"
    if not errors and output.exists():
        insist(audit_read(output) == ledger_encode(state), "Loop result conflicts with existing state")
    if report:
        record = dict(schemaVersion=1, contract="workflow-loop-controller/1.2.0",
                  generatedAt=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f0Z"),
                  controllerPath=str(path), eventPath=args.event or None, loopId=identity, eventId=event_id,
                  status="BLOCK" if errors else "PASS", terminalStatus=status,
                  evidenceVerificationMode=state.get("evidenceVerificationMode", "ADVISORY_UNTRUSTED"),
                  targetVerificationStatus=verification, errors=errors)
        if report.exists():
            prior = document(report)
            approval_time(prior["generatedAt"])
            insist(audit_read(report) == ledger_encode(dict(record, generatedAt=prior["generatedAt"])),
                   "Loop result conflicts with existing report")
        else:
            loop_save(report, record)
    if errors:
        print(f"WORKFLOW_LOOP status=BLOCK loop={identity} event={event_id} errors={len(errors)}")
        raise ValueError(f"WORKFLOW_LOOP_BLOCK errors={len(errors)}")
    if not output.exists():
        loop_save(output, state)
    insist(audit_read(output) == ledger_encode(state), "Loop state changed during replay")
    print(f"WORKFLOW_LOOP status=PASS loop={identity} event={event_id} terminal={status} next={state['nextAction']}")


def main(command):
    try:
        loop_cli(command, sys.argv[1:])
    except (ValueError, KeyError, TypeError, RuntimeError, OSError, OverflowError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main("loop-step")
