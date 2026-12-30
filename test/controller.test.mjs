import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { once } from 'node:events';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, realpathSync, rmSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout } from 'node:timers/promises';
import { test } from 'node:test';
import { admitExistingGoal, authorize, checkGoalAdmission, claim, finish, initialize, openLedger, requestStop, review } from '../controller.mjs';
import { codex, fixture, supervise } from '../host.mjs';

const fixtureGoal = 'Verify the selected synthetic fixtures locally and report the pass event from each fixture.';
const goalReview = {
  goalSha256: checkGoalAdmission(fixtureGoal).goalSha256,
  checks: {
    outcome: { quote: 'Verify the selected synthetic fixtures', finding: 'Each selected fixture has a result.' },
    scope: { quote: 'locally', finding: 'Only the local environment is in scope.' },
    acceptance: { quote: 'pass event from each fixture', finding: 'Each fixture must emit a passing event.' },
  },
  blockers: [],
};
const plan = (workspace) => ({
  goal: fixtureGoal, goalReview, workspace,
  steps: ['first', 'second'].map((id) => ({
    id, action: 'local-verification', acceptance: 'Fixture returns a pass event', message: 'Verify local fixture',
  })),
});

test('incomplete, stale or disputed goals cannot start; one corrected goal runs once', async (t) => {
  const workspace = mkdtempSync(join(tmpdir(), 'goal-start-test-'));
  const ledger = openLedger(join(workspace, 'run.db'));
  t.after(() => { ledger.close(); rmSync(workspace, { recursive: true, force: true }); });
  const valid = plan(workspace);
  for (const [goal, assessment] of [
    [fixtureGoal, undefined],
    [fixtureGoal, { status: 'READY' }],
    [fixtureGoal + ' Also deploy.', goalReview],
    [fixtureGoal, { ...goalReview, blockers: ['The permitted run environment remains unresolved.'] }],
    [fixtureGoal, { ...goalReview, checks: { ...goalReview.checks, scope: { quote: 'production', finding: 'Only staging.' } } }],
    [fixtureGoal, 'READY'],
    [fixtureGoal, { status: 'READY', goalSha256: goalReview.goalSha256, blockers: [] }],
  ]) {
    assert.throws(() => initialize(ledger, { ...valid, goal, goalReview: assessment }, fixture.id), /admission blocked/);
    assert.equal(ledger.exists(), false);
    assert.equal(ledger.receipts().length, 0);
  }
  // A single natural sentence can genuinely support all three dimensions.
  const singleSentence = structuredClone(goalReview);
  for (const evidence of Object.values(singleSentence.checks)) {
    evidence.quote = fixtureGoal;
    evidence.finding = 'Only the selected local fixtures are in scope, and each must emit its pass event.';
  }
  const once = { ...valid, steps: valid.steps.slice(0, 1), goalReview: singleSentence };
  initialize(ledger, once, fixture.id);
  const ticket = claim(ledger, fixture, false);
  assert.match(codex.command(ticket)[1].at(-1), /Verify the selected synthetic fixtures locally/);
  const result = await supervise(ticket, fixture, () => false);
  assert.equal(finish(ledger, ticket, result).status, 'READY_FOR_REVIEW');
  assert.throws(() => claim(ledger, fixture, false), /cannot dispatch/);
  assert.equal(ledger.receipts().filter(r => r.type === 'DISPATCH_RESERVED').length, 1);
});

test('the CLI checks exact text and corrects an inadmissible plan before any ledger or child is created', (t) => {
  const workspace = mkdtempSync(join(tmpdir(), 'goal-cli-test-'));
  t.after(() => rmSync(workspace, { recursive: true, force: true }));
  const cli = (...args) => spawnSync(process.execPath, [new URL('../cli.mjs', import.meta.url).pathname, ...args], {
    encoding: 'utf8', cwd: workspace, timeout: 5000,
  });
  writeFileSync(join(workspace, 'goal.txt'), fixtureGoal);
  const missing = cli('check-goal', 'goal.txt');
  assert.equal(missing.status, 1);
  assert.equal(JSON.parse(missing.stdout).goalSha256, goalReview.goalSha256);
  writeFileSync(join(workspace, 'review.json'), JSON.stringify(goalReview));
  assert.equal(cli('check-goal', 'goal.txt', 'review.json').status, 0);
  const valid = plan(workspace);
  const source = 'The local fixture must emit one pass event.';
  writeFileSync(join(workspace, 'criteria.txt'), source);
  const pinned = {
    ...goalReview, workspace: realpathSync(workspace),
    sources: [{ path: 'criteria.txt', sha256: createHash('sha256').update(source).digest('hex') }],
  };
  valid.goalReview = pinned;
  writeFileSync(join(workspace, 'review.json'), JSON.stringify(pinned));
  assert.equal(cli('check-goal', 'goal.txt', 'review.json').status, 0);
  writeFileSync(join(workspace, 'criteria.txt'), 'The acceptance criterion has changed.');
  assert.equal(cli('check-goal', 'goal.txt', 'review.json').status, 1);
  writeFileSync(join(workspace, 'criteria.txt'), source);
  valid.steps = valid.steps.slice(0, 1);
  const planFile = join(workspace, 'plan.json');
  writeFileSync(planFile, JSON.stringify({ ...valid, goal: 'Different goal' }));
  assert.equal(cli('init', 'run.db', 'plan.json', 'fixture').status, 1);
  assert.equal(existsSync(join(workspace, 'run.db')), false);
  writeFileSync(planFile, JSON.stringify(valid));
  assert.equal(cli('check-goal', '--plan', 'plan.json').status, 0);
  assert.equal(cli('init', 'run.db', 'plan.json', 'fixture').status, 0);
  const run = cli('step', 'run.db');
  assert.equal(run.status, 0);
  const { state, receipts } = JSON.parse(run.stdout);
  assert.equal(state.status, 'READY_FOR_REVIEW');
  assert.equal(receipts.filter(row => row.type === 'DISPATCH_RESERVED').length, 1);
});

test('legacy plans retain their historical state and need a current review before dispatch', (t) => {
  const { ledger } = setup(t);
  const state = ledger.get();
  const previousHash = state.planSha256;
  delete state.goalReview;
  ledger.write(state, 'LEGACY_FIXTURE');
  assert.throws(() => authorize(ledger, 2, 2, fixture), /admission blocked/);
  assert.throws(() => claim(ledger, fixture, false), /admission blocked/);
  assert.throws(() => admitExistingGoal(ledger, 1, goalReview), /latest receipts/);
  assert.throws(() => admitExistingGoal(ledger, 2, { ...goalReview, goalSha256: 'old' }), /different goal/);
  const missingSource = { path: 'missing-criterion', sha256: 'a'.repeat(64) };
  const unresolved = { ...goalReview, workspace: realpathSync(state.plan.workspace), sources: [missingSource] };
  assert.throws(() => admitExistingGoal(ledger, 2, unresolved), /missing-criterion/);
  assert.equal(ledger.receipts().length, 2);
  const updated = admitExistingGoal(ledger, 2, goalReview);
  assert.equal(updated.planSha256, previousHash);
  assert.equal(updated.cursor, 0);
  assert.equal(claim(ledger, fixture, false).step.id, 'first');
});

test('legacy active and expired grants never dispatch before goal admission and still recover', (t) => {
  for (const expired of [false, true]) {
    const { ledger } = setup(t);
    const granted = authorize(ledger, 1, 60, fixture);
    delete granted.goalReview;
    if (expired) granted.deadline = Date.now() - 1;
    ledger.write(granted, 'LEGACY_FIXTURE');
    assert.throws(() => admitExistingGoal(ledger, 3, goalReview), /ungranted/);
    if (expired) {
      assert.equal(claim(ledger, fixture, true), null);
      assert.equal(ledger.get().pause.reason, 'DEADLINE');
    } else {
      assert.throws(() => claim(ledger, fixture, true), /admission blocked/);
      requestStop(ledger);
    }
    assert.equal(ledger.receipts().filter(row => row.type === 'DISPATCH_RESERVED').length, 0);
    review(ledger, 4, 'resume', 'No dispatch or outstanding effects.');
    admitExistingGoal(ledger, 5, goalReview);
    assert.throws(() => claim(ledger, fixture, true), /authorization/);
    authorize(ledger, 6, 10, fixture);
    assert.equal(claim(ledger, fixture, true).step.id, 'first');
  }
});

test('bound sources track the actual workspace and file bytes through initialization and dispatch', (t) => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'goal-source-test-')));
  const other = realpathSync(mkdtempSync(join(tmpdir(), 'goal-source-other-')));
  const ledger = openLedger(join(root, 'run.db'));
  t.after(() => { ledger.close(); for (const dir of [root, other]) rmSync(dir, { recursive: true, force: true }); });
  const file = 'criteria.txt';
  const original = 'Two local fixtures must each pass.';
  for (const dir of [root, other]) writeFileSync(join(dir, file), original);
  const sha256 = createHash('sha256').update(original).digest('hex');
  const assessment = { ...goalReview, workspace: root, sources: [{ path: file, sha256 }] };
  assert.equal(checkGoalAdmission(fixtureGoal, assessment, root).status, 'READY');
  assert.equal(checkGoalAdmission(fixtureGoal, assessment, other).status, 'BLOCKED');
  assert.equal(checkGoalAdmission(fixtureGoal, assessment).status, 'BLOCKED');
  assert.throws(() => initialize(ledger, { ...plan(other), goalReview: assessment }, fixture.id), /workspace/i);
  symlinkSync(join(root, file), join(root, 'inside'));
  symlinkSync(join(other, file), join(root, 'outside'));
  const linked = (path) => checkGoalAdmission(fixtureGoal, { ...assessment, sources: [{ path, sha256 }] }, root);
  assert.equal(linked('inside').status, 'READY');
  for (const ref of ['outside', '../criteria.txt', join(root, file), 'missing']) assert.equal(linked(ref).status, 'BLOCKED');
  initialize(ledger, { ...plan(root), goalReview: assessment }, fixture.id);
  writeFileSync(join(root, file), 'Approval scope changed.');
  assert.throws(() => authorize(ledger, 1, 10, fixture), /criteria.txt/);
  assert.throws(() => claim(ledger, fixture, false), /criteria.txt/);
  assert.equal(ledger.receipts().length, 1);
  writeFileSync(join(root, file), original);
  authorize(ledger, 1, 10, fixture);
  unlinkSync(join(root, file));
  assert.throws(() => claim(ledger, fixture, true), /criteria.txt/);
  assert.equal(ledger.receipts().length, 2);
  writeFileSync(join(root, file), original);
  assert.equal(claim(ledger, fixture, true).step.id, 'first');
});

function setup(t, adapter = fixture, customize = () => {}) {
  const workspace = mkdtempSync(join(tmpdir(), 'ltc-test-'));
  const path = join(workspace, 'run.db');
  const ledger = openLedger(path);
  const runPlan = plan(workspace);
  customize(runPlan);
  initialize(ledger, runPlan, adapter.id);
  t.after(() => { ledger.close(); rmSync(workspace, { recursive: true, force: true }); });
  return { ledger, workspace, path };
}

test('unattended requires finite operator authorization; Codex remains foreground only', (t) => {
  const { ledger } = setup(t);
  assert.throws(() => claim(ledger, fixture, true), /authorization/);
  assert.throws(() => authorize(ledger, 1, Infinity, fixture), /finite/);
  assert.throws(() => authorize(ledger, 1, 1, codex), /unavailable/);
  const actual = setup(t, codex).ledger;
  assert.throws(() => authorize(actual, 1, 1, codex), /unavailable/);
});

test('deadline cancels in-flight owned process and stops dispatch across reopen', async (t) => {
  const { ledger, path } = setup(t, fixture, (p) => { p.steps[0].delayMs = 60_000; });
  authorize(ledger, 1, 1, fixture);
  const ticket = claim(ledger, fixture, true);
  const result = await supervise(ticket, fixture, () => ledger.get().inFlight.stopRequested);
  assert.equal(result.reason, 'DEADLINE');
  assert.equal(result.cancellation, 'CONFIRMED_OWNED_GROUP_EXITED');
  assert.equal(result.outcome, 'UNKNOWN');
  finish(ledger, ticket, result);
  const reopened = openLedger(path);
  try {
    assert.throws(() => claim(reopened, fixture, true), /cannot dispatch/);
    assert.throws(() => review(reopened, 1, 'resume', 'checked'), /stale/);
    review(reopened, 4, 'resume', 'Inspected workspace and verified prior execution stopped');
    assert.throws(() => authorize(reopened, 1, 10, fixture), /stale/);
    assert.throws(() => claim(reopened, fixture, true), /authorization/);
    assert.equal(reopened.receipts().filter((r) => r.type === 'DISPATCH_RESERVED').length, 1);
  } finally { reopened.close(); }
});

test('expired idle grant cannot be used after process restart', async (t) => {
  const { ledger, path } = setup(t);
  authorize(ledger, 1, 1, fixture);
  await setTimeout(1050);
  const reopened = openLedger(path);
  try {
    assert.equal(claim(reopened, fixture, true), null);
    assert.equal(reopened.get().pause.reason, 'DEADLINE');
    assert.equal(reopened.receipts().filter((r) => r.type === 'DISPATCH_RESERVED').length, 0);
  } finally { reopened.close(); }
});

test('concurrent processes reserve once; operator can stop the active worker', async (t) => {
  const { ledger, path } = setup(t, fixture, (p) => { p.steps[0].delayMs = 6000; });
  authorize(ledger, 1, 15, fixture);
  const launch = () => {
    const child = spawn(process.execPath, [new URL('../cli.mjs', import.meta.url).pathname, 'run', path], { stdio: 'ignore' });
    return new Promise((resolve) => child.once('close', resolve));
  };
  const a = launch();
  const b = launch();
  for (let i = 0; i < 200 && ledger.get().status !== 'RUNNING'; i++) await setTimeout(10);
  assert.equal(ledger.get().status, 'RUNNING');
  requestStop(ledger);
  assert.deepEqual((await Promise.all([a, b])).sort(), [0, 1]);
  assert.equal(ledger.get().pause.reason, 'HUMAN_STOP');
  assert.equal(ledger.receipts().filter((r) => r.type === 'DISPATCH_RESERVED').length, 1);
});

test('safety event stops a mock host with zero retries and cannot be resumed in the same run', async (t) => {
  const { ledger } = setup(t);
  const mock = { ...fixture, command: () => [process.execPath, ['-e',
    'console.log(JSON.stringify({type:"error",error:{code:"cyber_safety_warning"}})); setInterval(() => {}, 1000)']] };
  authorize(ledger, 1, 10, mock);
  const ticket = claim(ledger, mock, true);
  const result = await supervise(ticket, mock, () => false);
  assert.equal(result.reason, 'PLATFORM_SAFETY');
  assert.equal(result.cancellation, 'CONFIRMED_OWNED_GROUP_EXITED');
  finish(ledger, ticket, result);
  assert.throws(() => claim(ledger, mock, true), /cannot dispatch/);
  assert.throws(() => review(ledger, 4, 'resume', 'reviewed'), /unavailable/);
  assert.equal(ledger.receipts().filter((r) => r.type === 'DISPATCH_RESERVED').length, 1);
});

test('an unconfirmed outcome stays unknown; review and a new grant are needed', (t) => {
  const { ledger } = setup(t);
  const ticket = claim(ledger, fixture, false);
  finish(ledger, ticket, { reason: 'HUMAN_STOP', outcome: 'UNKNOWN', cancellation: 'UNCONFIRMED' });
  assert.equal(ledger.get().pause.cancellation, 'UNCONFIRMED');
  assert.equal(ledger.get().cursor, 0);
  assert.throws(() => review(ledger, 3, 'resume', ''), /reference/);
  review(ledger, 3, 'resume', 'Operator confirmed the old worker exited and inspected effects');
  authorize(ledger, 4, 20, fixture);
  assert.equal(claim(ledger, fixture, true).step.id, 'first');
});

test('each accepted step needs evidence and overall results wait for review', async (t) => {
  const { ledger } = setup(t);
  authorize(ledger, 1, 10, fixture);
  for (let i = 0; i < 2; i++) {
    const ticket = claim(ledger, fixture, true);
    finish(ledger, ticket, await supervise(ticket, fixture, () => false));
  }
  assert.equal(ledger.get().status, 'READY_FOR_REVIEW');
  assert.equal(ledger.get().evidence.length, 2);
  review(ledger, 6, 'close', 'Fixture evidence checked');
  assert.equal(ledger.get().status, 'CLOSED');
});

test('actions reserved for HITL pause before dispatch and accept human evidence', (t) => {
  const { ledger } = setup(t, fixture, (p) => { p.steps[0].action = 'local-candidate'; });
  authorize(ledger, 1, 10, fixture);
  assert.equal(claim(ledger, fixture, true), null);
  assert.equal(ledger.get().pause.outcome, 'NOT_STARTED');
  review(ledger, 3, 'accept', 'Human verified the candidate independently');
  assert.equal(ledger.get().evidence[0].kind, 'HUMAN_REVIEW');
  assert.equal(ledger.get().authorizationId, null);
});

test('headless Codex step rejects before reserving work', async (t) => {
  const { ledger, path } = setup(t, codex);
  const child = spawn(process.execPath, [new URL('../cli.mjs', import.meta.url).pathname, 'step', path, '2'], { stdio: 'ignore' });
  assert.equal(await new Promise((resolve) => child.once('close', resolve)), 1);
  assert.equal(ledger.get().status, 'READY');
  assert.equal(ledger.receipts().length, 1);
});

test('watchdog uses a fail-fast read when another writer locks the ledger', async (t) => {
  const { ledger, path } = setup(t, fixture, (p) => { p.steps[0].delayMs = 10000; });
  authorize(ledger, 1, 4, fixture);
  const ticket = claim(ledger, fixture, true);
  const worker = supervise(ticket, fixture, () => ledger.stopRequested(ticket.id));
  const { DatabaseSync } = await import('node:sqlite');
  const blocker = new DatabaseSync(path);
  blocker.exec('BEGIN EXCLUSIVE');
  try {
    const result = await worker;
    assert.equal(result.reason, 'LEDGER_UNAVAILABLE');
    assert.equal(result.cancellation, 'CONFIRMED_OWNED_GROUP_EXITED');
  } finally {
    blocker.exec('ROLLBACK');
    blocker.close();
  }
});

test('an original monotonic cap wins over a later wall-clock estimate', async (t) => {
  const { ledger } = setup(t, fixture, (p) => { p.steps[0].delayMs = 10000; });
  authorize(ledger, 1, 10, fixture);
  const ticket = claim(ledger, fixture, true);
  const result = await supervise(ticket, fixture, () => false, performance.now() + 150);
  assert.equal(result.reason, 'DEADLINE');
  assert.equal(result.cancellation, 'CONFIRMED_OWNED_GROUP_EXITED');
});

test('a safety event during cancellation makes the pause non-resumable', async (t) => {
  const { ledger } = setup(t);
  const mock = { ...fixture, command: () => [process.execPath, ['-e',
    'process.on("SIGTERM",()=>{console.log(JSON.stringify({type:"safety.warning"}));process.exit(0)});setInterval(()=>{},1000)']] };
  authorize(ledger, 1, 1, mock);
  const ticket = claim(ledger, mock, true);
  const result = await supervise(ticket, mock, () => false);
  assert.equal(result.reason, 'PLATFORM_SAFETY');
  finish(ledger, ticket, result);
  assert.throws(() => review(ledger, 4, 'resume', 'reviewed'), /unavailable/);
});

test('terminal suspend requests a stop while the watchdog is still running', { timeout: 5000 }, async (t) => {
  const { workspace } = setup(t);
  const moduleUrl = new URL('../host.mjs', import.meta.url).href;
  const code = `
    import { supervise, fixture } from ${JSON.stringify(moduleUrl)};
    const run = supervise({
      workspace: ${JSON.stringify(workspace)}, step: { delayMs: 3000 }, deadline: Date.now() + 3500,
    }, fixture, () => false);
    process.send('ready');
    process.send(await run);
  `;
  const child = spawn(process.execPath, ['--input-type=module', '-e', code], {
    stdio: ['ignore', 'ignore', 'ignore', 'ipc'],
  });
  const exited = once(child, 'close');
  t.after(() => { if (child.exitCode === null) child.kill('SIGTERM'); });
  const [ready] = await once(child, 'message');
  assert.equal(ready, 'ready');
  const outcome = once(child, 'message');
  assert.equal(child.kill('SIGTSTP'), true);
  const [result] = await outcome;
  assert.equal(result.reason, 'HUMAN_STOP');
  assert.equal(result.cancellation, 'CONFIRMED_OWNED_GROUP_EXITED');
  assert.deepEqual(await exited, [0, null]);
});
