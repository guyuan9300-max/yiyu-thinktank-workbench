import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const gitBin = process.env.GIT_BIN || (fs.existsSync('/usr/bin/git') ? '/usr/bin/git' : 'git');

function git(cwd, args) {
  return execFileSync(gitBin, args, {
    cwd,
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'pipe'],
  });
}

function writeFile(filePath, content) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, content, 'utf8');
}

function setupRepo(seedPath, remotePath) {
  fs.mkdirSync(seedPath, { recursive: true });
  fs.mkdirSync(remotePath, { recursive: true });
  git(seedPath, ['init', '-b', 'main']);
  git(seedPath, ['config', 'user.email', 'seed@example.com']);
  git(seedPath, ['config', 'user.name', 'Seed']);
  writeFile(path.join(seedPath, 'package.json'), '{"name":"yiyu-thinktank-workbench"}\n');
  writeFile(path.join(seedPath, 'src.txt'), 'one\ntwo\nthree\n');
  git(seedPath, ['add', '.']);
  git(seedPath, ['commit', '-m', 'initial']);
  git(remotePath, ['init', '--bare', '-b', 'main']);
  git(seedPath, ['remote', 'add', 'origin', remotePath]);
  git(seedPath, ['push', '-u', 'origin', 'main']);
}

function cloneRepo(remotePath, targetPath, name) {
  git(path.dirname(targetPath), ['clone', remotePath, targetPath]);
  git(targetPath, ['config', 'user.email', `${name}@example.com`]);
  git(targetPath, ['config', 'user.name', name]);
}

function shellQuote(value) {
  return `'${String(value).replaceAll("'", "'\\''")}'`;
}

async function testPushSafelyToMain(mod) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-collab-main-push-'));
  const remotePath = path.join(root, 'remote.git');
  setupRepo(path.join(root, 'seed'), remotePath);
  const localPath = path.join(root, 'local');
  const peerPath = path.join(root, 'peer');
  cloneRepo(remotePath, localPath, 'Local');
  cloneRepo(remotePath, peerPath, 'Peer');

  writeFile(path.join(localPath, 'src.txt'), 'one\ntwo local\nthree\n');
  const preview = await mod.previewPushToMain({ repoPath: localPath, suggestedCandidates: [], appDbPath: null });
  if (!preview.suggestedCollabBranchName?.startsWith('collab/local/')) {
    throw new Error(`expected suggested collab branch, got ${preview.suggestedCollabBranchName}`);
  }
  const result = await mod.pushSafelyToMain({ repoPath: localPath, message: 'sync: local feature' }, [], null);
  if (result.mergeStatus !== 'pushed') {
    throw new Error(`push did not update main safely: ${JSON.stringify(result)}`);
  }

  git(peerPath, ['fetch', 'origin']);
  const mainText = git(peerPath, ['show', 'origin/main:src.txt']);
  if (!mainText.includes('two local')) {
    throw new Error(`main did not include local change:\n${mainText}`);
  }
}

async function testPushSafelyRebasesRemoteMain(mod) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-collab-main-rebase-'));
  const remotePath = path.join(root, 'remote.git');
  setupRepo(path.join(root, 'seed'), remotePath);
  const localPath = path.join(root, 'local');
  const peerPath = path.join(root, 'peer');
  cloneRepo(remotePath, localPath, 'Local');
  cloneRepo(remotePath, peerPath, 'Peer');

  writeFile(path.join(peerPath, 'remote.txt'), 'remote\n');
  git(peerPath, ['add', '.']);
  git(peerPath, ['commit', '-m', 'remote feature']);
  git(peerPath, ['push']);

  writeFile(path.join(localPath, 'local.txt'), 'local\n');
  const result = await mod.pushSafelyToMain({ repoPath: localPath, message: 'sync: local feature' }, [], null);
  if (result.mergeStatus !== 'pushed') {
    throw new Error(`push with remote changes failed: ${JSON.stringify(result)}`);
  }

  git(peerPath, ['fetch', 'origin']);
  const remoteText = git(peerPath, ['show', 'origin/main:remote.txt']);
  const localText = git(peerPath, ['show', 'origin/main:local.txt']);
  if (!remoteText.includes('remote') || !localText.includes('local')) {
    throw new Error('safe push did not preserve both remote and local changes');
  }
}

async function testPushSafelyFromFeatureBranch(mod) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-collab-feature-main-push-'));
  const remotePath = path.join(root, 'remote.git');
  setupRepo(path.join(root, 'seed'), remotePath);
  const localPath = path.join(root, 'local');
  const peerPath = path.join(root, 'peer');
  cloneRepo(remotePath, localPath, 'Local');
  cloneRepo(remotePath, peerPath, 'Peer');
  git(localPath, ['checkout', '-b', 'codex/local-feature']);

  writeFile(path.join(localPath, 'feature.txt'), 'feature branch content\n');
  const preview = await mod.previewPushToMain({ repoPath: localPath, suggestedCandidates: [], appDbPath: null });
  if (preview.executionBlockReason || preview.status.remoteTarget !== 'origin/main') {
    throw new Error(`feature branch should resolve the remote main target: ${JSON.stringify(preview)}`);
  }
  const result = await mod.pushSafelyToMain(
    { repoPath: localPath, message: 'sync: feature branch to main' },
    [],
    null,
  );
  if (result.mergeStatus !== 'pushed') {
    throw new Error(`feature branch push did not safely update main: ${JSON.stringify(result)}`);
  }
  git(peerPath, ['fetch', 'origin']);
  const featureText = git(peerPath, ['show', 'origin/main:feature.txt']);
  if (!featureText.includes('feature branch content')) {
    throw new Error('feature branch content was not pushed to remote main');
  }
}

async function testInstalledSourceRepoIsPreferred(mod) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-collab-preferred-repo-'));
  const remotePath = path.join(root, 'remote.git');
  setupRepo(path.join(root, 'seed'), remotePath);
  const stalePath = path.join(root, 'stale');
  const installedSourcePath = path.join(root, 'installed-source');
  cloneRepo(remotePath, stalePath, 'Stale');
  cloneRepo(remotePath, installedSourcePath, 'InstalledSource');

  const status = await mod.getCollabRepoStatus({
    repoPath: stalePath,
    suggestedCandidates: [installedSourcePath],
    preferredRepoPath: installedSourcePath,
    appDbPath: null,
  });
  const expectedPath = fs.realpathSync(installedSourcePath);
  if (
    fs.realpathSync(status.preferredRepoPath) !== expectedPath
    || fs.realpathSync(status.suggestedRepoPath) !== expectedPath
  ) {
    throw new Error(`installed source repo was not preferred: ${JSON.stringify(status)}`);
  }
}

async function testPushSafelyStopsOnRealRebaseConflict(mod) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-collab-main-conflict-'));
  const remotePath = path.join(root, 'remote.git');
  setupRepo(path.join(root, 'seed'), remotePath);
  const localPath = path.join(root, 'local');
  const peerPath = path.join(root, 'peer');
  cloneRepo(remotePath, localPath, 'Local');
  cloneRepo(remotePath, peerPath, 'Peer');

  writeFile(path.join(peerPath, 'src.txt'), 'one\nremote version\nthree\n');
  git(peerPath, ['commit', '-am', 'peer: edit same line']);
  git(peerPath, ['push']);
  writeFile(path.join(localPath, 'src.txt'), 'one\nlocal version\nthree\n');

  let conflictReported = false;
  try {
    await mod.pushSafelyToMain({ repoPath: localPath, message: 'local: conflicting edit' }, [], null);
  } catch (error) {
    conflictReported = /conflict|could not apply/i.test(String(error));
  }
  if (!conflictReported) {
    throw new Error('real rebase conflict should stop safe main push with a clear error');
  }
  if (fs.existsSync(path.join(localPath, '.git', 'rebase-merge'))) {
    throw new Error('failed safe push left repository inside an active rebase');
  }
  const remoteText = git(peerPath, ['show', 'origin/main:src.txt']);
  if (!remoteText.includes('remote version') || remoteText.includes('local version')) {
    throw new Error('real conflict must not alter remote main');
  }
  const localText = fs.readFileSync(path.join(localPath, 'src.txt'), 'utf8');
  if (!localText.includes('local version')) {
    throw new Error('real conflict must preserve the local committed change after abort');
  }
}

async function testPushSafelyRetriesWhenRemoteAdvancesDuringPush(mod) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-collab-main-race-'));
  const remotePath = path.join(root, 'remote.git');
  setupRepo(path.join(root, 'seed'), remotePath);
  const localPath = path.join(root, 'local');
  const peerPath = path.join(root, 'peer');
  const markerPath = path.join(root, 'peer-advanced-once');
  cloneRepo(remotePath, localPath, 'Local');
  cloneRepo(remotePath, peerPath, 'Peer');

  writeFile(path.join(localPath, 'local-race.txt'), 'local survives race\n');
  const hookPath = path.join(localPath, '.git', 'hooks', 'pre-push');
  writeFile(hookPath, `#!/bin/sh
set -eu
if [ ! -f ${shellQuote(markerPath)} ]; then
  touch ${shellQuote(markerPath)}
  printf 'peer wins first push\\n' > ${shellQuote(path.join(peerPath, 'peer-race.txt'))}
  git -C ${shellQuote(peerPath)} add peer-race.txt
  git -C ${shellQuote(peerPath)} commit -m 'peer: advance main during push'
  git -C ${shellQuote(peerPath)} push origin main
fi
`);
  fs.chmodSync(hookPath, 0o755);

  const result = await mod.pushSafelyToMain({ repoPath: localPath, message: 'sync: survive concurrent main update' }, [], null);
  if (result.mergeStatus !== 'pushed') {
    throw new Error(`push did not recover from concurrent main update: ${JSON.stringify(result)}`);
  }

  git(peerPath, ['fetch', 'origin']);
  const localText = git(peerPath, ['show', 'origin/main:local-race.txt']);
  const peerText = git(peerPath, ['show', 'origin/main:peer-race.txt']);
  if (!localText.includes('local survives race') || !peerText.includes('peer wins first push')) {
    throw new Error('safe push race retry did not preserve both local and concurrent remote commits');
  }
}

async function testPushSafelyDoesNotRetryUnrelatedRejection(mod) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-collab-main-rejected-'));
  const remotePath = path.join(root, 'remote.git');
  setupRepo(path.join(root, 'seed'), remotePath);
  const localPath = path.join(root, 'local');
  const attemptsPath = path.join(root, 'push-attempts');
  cloneRepo(remotePath, localPath, 'Local');

  writeFile(path.join(localPath, 'local-rejected.txt'), 'must remain local\n');
  const hookPath = path.join(localPath, '.git', 'hooks', 'pre-push');
  writeFile(hookPath, `#!/bin/sh
printf 'attempt\\n' >> ${shellQuote(attemptsPath)}
echo 'policy hook rejected this push' >&2
exit 1
`);
  fs.chmodSync(hookPath, 0o755);

  let rejected = false;
  try {
    await mod.pushSafelyToMain({ repoPath: localPath, message: 'sync: rejected by policy hook' }, [], null);
  } catch (error) {
    rejected = String(error).includes('policy hook rejected this push');
  }
  if (!rejected) {
    throw new Error('unrelated push rejection should be reported without retry');
  }
  const attempts = fs.readFileSync(attemptsPath, 'utf8').trim().split(/\r?\n/).filter(Boolean);
  if (attempts.length !== 1) {
    throw new Error(`unrelated rejection should run once, got ${attempts.length} attempts`);
  }
}

async function testFastForwardMainAndBlocksDirty(mod) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-collab-ff-'));
  const remotePath = path.join(root, 'remote.git');
  setupRepo(path.join(root, 'seed'), remotePath);
  const localPath = path.join(root, 'local');
  const peerPath = path.join(root, 'peer');
  cloneRepo(remotePath, localPath, 'Local');
  cloneRepo(remotePath, peerPath, 'Peer');

  writeFile(path.join(peerPath, 'src.txt'), 'one\ntwo remote\nthree\n');
  git(peerPath, ['commit', '-am', 'remote feature']);
  git(peerPath, ['push']);

  const preview = await mod.previewPullFromMain({ repoPath: localPath, suggestedCandidates: [], appDbPath: null });
  if (!preview.canFastForwardMain) {
    throw new Error(`expected fast-forward to be available: ${preview.directReceiveBlockReason}`);
  }
  const result = await mod.fastForwardMain({ repoPath: localPath }, [], null);
  if (result.mergeStatus !== 'mainFastForwarded') {
    throw new Error(`fast-forward failed: ${JSON.stringify(result)}`);
  }
  const localText = fs.readFileSync(path.join(localPath, 'src.txt'), 'utf8');
  if (!localText.includes('two remote')) {
    throw new Error(`fast-forward did not update local file:\n${localText}`);
  }

  writeFile(path.join(localPath, 'local-only.txt'), 'dirty\n');
  writeFile(path.join(peerPath, 'extra.txt'), 'remote extra\n');
  git(peerPath, ['add', '.']);
  git(peerPath, ['commit', '-m', 'remote extra']);
  git(peerPath, ['push']);
  const dirtyPreview = await mod.previewPullFromMain({ repoPath: localPath, suggestedCandidates: [], appDbPath: null });
  if (dirtyPreview.canFastForwardMain || !dirtyPreview.directReceiveBlockReason?.includes('未提交改动')) {
    throw new Error(`dirty local worktree should block direct receive: ${JSON.stringify(dirtyPreview)}`);
  }
}

async function testPullPreviewListsCollabBranches(mod) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-collab-list-'));
  const remotePath = path.join(root, 'remote.git');
  setupRepo(path.join(root, 'seed'), remotePath);
  const localPath = path.join(root, 'local');
  const peerPath = path.join(root, 'peer');
  cloneRepo(remotePath, localPath, 'Local');
  cloneRepo(remotePath, peerPath, 'Peer');

  writeFile(path.join(localPath, 'src.txt'), 'one\ncollab branch\nthree\n');
  const published = await mod.publishCollabBranch({ repoPath: localPath, message: 'sync: collab branch' }, [], null);
  const preview = await mod.previewPullFromMain({ repoPath: peerPath, suggestedCandidates: [], appDbPath: null });
  const found = preview.remoteBranches?.some((branch) => branch.branchName === published.collabBranchName);
  if (!found) {
    throw new Error(`pull preview did not list collab branch ${published.collabBranchName}`);
  }
}

const mod = await import(pathToFileURL(path.resolve('build/main/collabGit.js')).href);
await testPushSafelyToMain(mod);
await testPushSafelyRebasesRemoteMain(mod);
await testPushSafelyFromFeatureBranch(mod);
await testInstalledSourceRepoIsPreferred(mod);
await testPushSafelyStopsOnRealRebaseConflict(mod);
await testPushSafelyRetriesWhenRemoteAdvancesDuringPush(mod);
await testPushSafelyDoesNotRetryUnrelatedRejection(mod);
await testFastForwardMainAndBlocksDirty(mod);
await testPullPreviewListsCollabBranches(mod);
console.log('[collab-merge] safe main push, collab branch preview, and main fast-forward ok');
