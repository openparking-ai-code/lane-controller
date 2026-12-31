#!/usr/bin/env node
/**
 * No real email address in git metadata. Ever. And, on a commit made from
 * TRAILERS_REFUSED_FROM on, no Co-Authored-By or session-link trailer.
 *
 * "Nothing but code and how-to" includes commit metadata, which is easy to
 * forget precisely because it never appears in a file. This repository's
 * history was rewritten once already to remove a personal address that got in
 * that way; this guard exists because the thing that failed the first time was
 * somebody remembering.
 *
 * Usage:
 *   check-commit-emails.js <range>       check a commit range
 *   check-commit-emails.js --all         check every ref
 *   check-commit-emails.js --self-test   prove the check can actually fail
 */
import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

/**
 * Addresses allowed to appear.
 *
 * Deliberately an allow-list of shapes, not a deny-list of known-bad addresses.
 * A deny-list only ever catches the leak you have already had.
 */
const ALLOWED = [
  /^\d+\+[A-Za-z0-9-]+@users\.noreply\.github\.com$/, // GitHub per-account masked address
  /^[A-Za-z0-9-]+@users\.noreply\.github\.com$/, // older GitHub masked form
  /^noreply@github\.com$/, // GitHub's own web-UI commits and merges
];

/**
 * Before this instant (committer date), a commit could carry a service's no-reply address as its
 * author, committer or co-author. Pushed history is never rewritten, so those commits keep it. A
 * commit made from this instant on may carry only the shapes above.
 */
const EARLIER_RULE_UNTIL = Date.parse('2026-12-31T00:00:00Z');
const SERVICE_NOREPLY = /^noreply@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$/;

const isAllowed = (email, committed) =>
  ALLOWED.some((re) => re.test(email)) ||
  (Date.parse(committed) < EARLIER_RULE_UNTIL && SERVICE_NOREPLY.test(email));
const git = (args, cwd) => execFileSync('git', args, { cwd, encoding: 'utf8' });

const UNIT = '\x1f';
const RECORD = '\x1e';

function inspect(range, cwd) {
  const args = ['log', `--format=%H${UNIT}%ae${UNIT}%ce${UNIT}%cI${UNIT}%s`];
  args.push(range || '--all');
  const out = git(args, cwd).trim();
  if (!out) return [];

  const problems = [];
  for (const line of out.split('\n')) {
    const [sha, authorEmail, committerEmail, committed, subject] = line.split(UNIT);
    for (const [role, email] of [
      ['author', authorEmail],
      ['committer', committerEmail],
    ]) {
      if (!isAllowed(email, committed)) problems.push({ sha, role, email, subject });
    }
  }
  return problems;
}

/** Co-authored-by trailers carry addresses too, and those get pasted in by hand. */
function inspectTrailers(range, cwd) {
  const args = ['log', `--format=%H${UNIT}%cI${UNIT}%B${RECORD}`];
  args.push(range || '--all');
  const problems = [];
  for (const chunk of git(args, cwd).split(RECORD)) {
    const [sha, committed, body] = chunk.split(UNIT);
    if (!sha || !body) continue;
    for (const match of body.matchAll(/^\s*co-authored-by:.*<([^>]+)>/gim)) {
      if (!isAllowed(match[1], committed)) {
        problems.push({ sha: sha.trim(), role: 'co-author trailer', email: match[1], subject: '' });
      }
    }
  }
  return problems;
}

/**
 * Commits made (committer date) from this instant on may carry no
 * Co-Authored-By and no session-link trailer (any `<name>-Session:` key).
 * Older commits keep theirs: pushed history is never rewritten, so the rule
 * starts here.
 */
const TRAILERS_REFUSED_FROM = Date.parse('2026-12-01T00:00:00Z');
const REFUSED_TRAILER = /^\s*(co-authored-by|[\w-]+-session)\s*:/gim;

function inspectRefusedTrailers(range, cwd) {
  const args = ['log', `--format=%H${UNIT}%cI${UNIT}%s${UNIT}%B${RECORD}`];
  args.push(range || '--all');
  const problems = [];
  for (const chunk of git(args, cwd).split(RECORD)) {
    const [sha, committed, subject, body] = chunk.split(UNIT);
    if (!sha || !body) continue;
    if (!(Date.parse(committed) >= TRAILERS_REFUSED_FROM)) continue;
    for (const match of body.matchAll(REFUSED_TRAILER)) {
      problems.push({ sha: sha.trim(), role: `${match[1].toLowerCase()} trailer`, subject });
    }
  }
  return problems;
}

function reportTrailers(problems) {
  if (problems.length === 0) return true;
  console.error('\nA REFUSED TRAILER ON A NEW COMMIT\n');
  for (const p of problems) {
    console.error(`  ${p.sha.slice(0, 10)}  ${p.role.padEnd(24)} ${p.subject}`);
  }
  console.error(
    '\nCommits from ' + new Date(TRAILERS_REFUSED_FROM).toISOString() +
      ' on carry no Co-Authored-By and no session-link trailer.\n' +
      'Amend the commit message before pushing it.\n',
  );
  return false;
}

function report(problems) {
  if (problems.length === 0) return true;
  console.error('\nUNMASKED EMAIL ADDRESS IN GIT METADATA\n');
  for (const p of problems) {
    console.error(`  ${p.sha.slice(0, 10)}  ${p.role.padEnd(18)} ${p.email}`);
    if (p.subject) console.error(`              ${p.subject}`);
  }
  console.error(
    '\nSet your commit identity to the masked address before committing:\n' +
      '\n  git config user.email "<id>+<login>@users.noreply.github.com"\n' +
      '\nand turn on Settings -> Emails -> "Keep my email address private" on\n' +
      "GitHub, or its web UI stamps your real address onto every squash merge.\n",
  );
  return false;
}

// ---------------------------------------------------------------------------
// The control. A guard nobody has watched fail is not known to work.
// ---------------------------------------------------------------------------
function selfTest() {
  const dir = mkdtempSync(path.join(tmpdir(), 'email-guard-'));
  try {
    git(['init', '-q', '-b', 'main'], dir);
    git(['config', 'user.name', 'Control'], dir);

    git(['config', 'user.email', '1234+control@users.noreply.github.com'], dir);
    git(['commit', '-q', '--allow-empty', '-m', 'masked'], dir);
    if (inspect(null, dir).length !== 0) {
      console.error('SELF-TEST FAILED: a properly masked commit was rejected');
      return false;
    }

    git(['config', 'user.email', 'someone@example.com'], dir);
    git(['commit', '-q', '--allow-empty', '-m', 'planted real address'], dir);
    if (inspect(null, dir).length === 0) {
      console.error('SELF-TEST FAILED: a commit with a real address was NOT caught');
      return false;
    }

    git(['config', 'user.email', '1234+control@users.noreply.github.com'], dir);
    git(
      ['commit', '-q', '--allow-empty', '-m', 'x\n\nCo-authored-by: A <real.person@example.org>'],
      dir,
    );
    if (inspectTrailers(null, dir).length === 0) {
      console.error('SELF-TEST FAILED: a real address in a co-author trailer was NOT caught');
      return false;
    }

    // The trailer rule: the cutoff is by committer date.
    const at = (iso) => ({ ...process.env, GIT_COMMITTER_DATE: iso, GIT_AUTHOR_DATE: iso });
    const commitAt = (iso, message) =>
      execFileSync('git', ['commit', '-q', '--allow-empty', '-m', message], {
        cwd: dir,
        env: at(iso),
      });
    const head = () => git(['rev-parse', 'HEAD'], dir).trim();
    commitAt('2026-11-28T12:00:00Z', 'old\n\nCo-Authored-By: A <a@example.com>');
    if (inspectRefusedTrailers(head() + '^!', dir).length !== 0) {
      console.error('SELF-TEST FAILED: a trailer on a commit before the cutoff was refused');
      return false;
    }
    commitAt('2026-12-22T12:00:00Z', 'plain');
    if (inspectRefusedTrailers(head() + '^!', dir).length !== 0) {
      console.error('SELF-TEST FAILED: a new commit with no trailer was refused');
      return false;
    }
    for (const trailer of [
      'Co-Authored-By: A <a@example.com>',
      'Build-Session: https://example.invalid/s',
      'build-session: https://example.invalid/s',
    ]) {
      commitAt('2026-12-22T12:00:00Z', `new\n\n${trailer}`);
      if (inspectRefusedTrailers(head() + '^!', dir).length === 0) {
        console.error(`SELF-TEST FAILED: a new commit with "${trailer}" was NOT caught`);
        return false;
      }
    }


    // The earlier rule, by committer date: a service's no-reply address, and only before the cutoff.
    const commitBy = (iso, email, message) =>
      execFileSync('git', ['-c', `user.email=${email}`, 'commit', '-q', '--allow-empty', '-m', message], {
        cwd: dir,
        env: { ...process.env, GIT_COMMITTER_DATE: iso, GIT_AUTHOR_DATE: iso },
      });
    const last = () => `${git(['rev-parse', 'HEAD'], dir).trim()}^!`;
    const before = '2026-12-20T12:00:00Z';
    const after = '2027-01-02T12:00:00Z';
    const masked = '1234+control@users.noreply.github.com';
    commitBy(before, 'noreply@example.com', 'old');
    if (inspect(last(), dir).length !== 0) {
      console.error('SELF-TEST FAILED: a no-reply author before the cutoff was refused');
      return false;
    }
    commitBy(after, 'noreply@example.com', 'new');
    if (inspect(last(), dir).length === 0) {
      console.error('SELF-TEST FAILED: a no-reply author after the cutoff was NOT caught');
      return false;
    }
    commitBy(before, masked, 'old\n\nCo-authored-by: A <noreply@example.com>');
    if (inspectTrailers(last(), dir).length !== 0) {
      console.error('SELF-TEST FAILED: a no-reply co-author before the cutoff was refused');
      return false;
    }
    commitBy(after, masked, 'new\n\nCo-authored-by: A <noreply@example.com>');
    if (inspectTrailers(last(), dir).length === 0) {
      console.error('SELF-TEST FAILED: a no-reply co-author after the cutoff was NOT caught');
      return false;
    }
    commitBy(before, masked, 'old\n\nCo-authored-by: A <real.person@example.org>');
    if (inspectTrailers(last(), dir).length === 0) {
      console.error('SELF-TEST FAILED: a real co-author before the cutoff was NOT caught');
      return false;
    }

    console.log('self-test OK — masked passes; a real address in author metadata fails;');
    console.log('               a real address in a co-author trailer fails;');
    console.log('               a Co-Authored-By or session-link trailer on a new commit fails;');
    console.log('               a no-reply address passes only on a commit before the cutoff.');
    return true;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

// ---------------------------------------------------------------------------

const arg = process.argv[2];
if (arg === '--self-test') process.exit(selfTest() ? 0 : 1);

const range = arg && arg !== '--all' ? arg : null;
const cwd = process.cwd();
const problems = [...inspect(range, cwd), ...inspectTrailers(range, cwd)];
const trailers = inspectRefusedTrailers(range, cwd);
const clean = report(problems);
if (!reportTrailers(trailers) || !clean) process.exit(1);
console.log(`commit metadata clean${range ? ` for ${range}` : ' across all refs'}.`);
