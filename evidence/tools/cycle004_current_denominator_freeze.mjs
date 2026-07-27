#!/usr/bin/env node

import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { spawnSync } from 'node:child_process';

const SCANNER_NAMES = [
  'audit_renderer_controls.mjs',
  'audit_backend_endpoint_tables.py',
  'audit_renderer_visualizations.mjs',
  'audit_hidden_runtime_capabilities.py',
  'join_ui_dataflow_audit.py',
  'build_control_gc_crosswalk.mjs',
  'control_inventory_identity.mjs',
  'static_scan_input_receipt.mjs',
];

export function resolveInputPath(value, cwd = process.cwd()) {
  if (!value) throw new Error('path argument is required');
  return path.resolve(cwd, value);
}

export function validateSnapshotId(value) {
  if (!value || !/^[A-Za-z0-9._:+-]+$/.test(value)) {
    throw new Error('snapshot-id contains unsupported characters');
  }
  return value;
}

function sha256(value) {
  return crypto.createHash('sha256').update(value).digest('hex');
}

function run(command, args, cwd, extraEnv = {}) {
  const result = spawnSync(command, args, {
    cwd,
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
    env: {
      ...process.env,
      PYTHONDONTWRITEBYTECODE: '1',
      ...extraEnv,
    },
  });
  if (result.status !== 0) {
    const detail = String(result.stderr || result.stdout || '').slice(0, 2400);
    throw new Error(`${command} failed (${result.status}): ${detail}`);
  }
  return result.stdout;
}

function gitReceipt(appRoot, scope) {
  const head = run('git', ['rev-parse', 'HEAD'], appRoot).trim();
  const status = run('git', ['status', '--porcelain=v1', '-z', '--', ...scope], appRoot);
  const diff = run('git', ['diff', '--binary', 'HEAD', '--', ...scope], appRoot);
  return {
    head,
    scoped_status_sha256: sha256(status),
    scoped_dirty_patch_sha256: sha256(diff),
    scoped_status_entry_count: status.split('\0').filter(Boolean).length,
  };
}

function scannerReceipt(scannerDir) {
  const files = SCANNER_NAMES.map((name) => {
    const absolute = path.join(scannerDir, name);
    if (!fs.existsSync(absolute)) throw new Error(`scanner is missing: ${absolute}`);
    return { name, sha256: sha256(fs.readFileSync(absolute)) };
  });
  return {
    files,
    sha256: sha256(files.map((item) => `${item.name}\0${item.sha256}`).join('\n')),
  };
}

function outputReceipt(directory, name) {
  const bytes = fs.readFileSync(path.join(directory, name));
  return { path: name, bytes: bytes.length, sha256: sha256(bytes) };
}

function readJson(directory, name) {
  return JSON.parse(fs.readFileSync(path.join(directory, name), 'utf8'));
}

export async function freezeCurrentDenominator({
  appRoot: appRootArg,
  scannerDir: scannerDirArg,
  outputDir: outputDirArg,
  snapshotId: snapshotIdArg,
}) {
  const appRoot = resolveInputPath(appRootArg);
  const scannerDir = resolveInputPath(scannerDirArg);
  const outputDir = resolveInputPath(outputDirArg);
  const snapshotId = validateSnapshotId(snapshotIdArg);
  if (!fs.existsSync(path.join(appRoot, 'src', 'renderer'))) {
    throw new Error('application renderer source tree is missing');
  }
  if (fs.existsSync(outputDir)) throw new Error(`output directory already exists: ${outputDir}`);

  const supportUrl = pathToFileURL(path.join(scannerDir, 'static_scan_input_receipt.mjs')).href;
  const {
    staticScanGitScope,
    staticScanSourceReceipt,
    typescriptDependencyReceipt,
  } = await import(supportUrl);

  const before = {
    source: staticScanSourceReceipt(appRoot),
    typescript: typescriptDependencyReceipt(appRoot),
    scanners: scannerReceipt(scannerDir),
  };
  before.git = gitReceipt(appRoot, staticScanGitScope(appRoot));

  const temporaryDir = fs.mkdtempSync(path.join(os.tmpdir(), 'yiyu-current-denominator-'));
  const startedAt = new Date().toISOString();
  let moved = false;
  try {
    run(process.execPath, [
      path.join(scannerDir, 'audit_renderer_controls.mjs'),
      appRoot,
      temporaryDir,
    ], scannerDir);
    run('python3', [
      path.join(scannerDir, 'audit_backend_endpoint_tables.py'),
      appRoot,
      temporaryDir,
    ], scannerDir);
    run(process.execPath, [
      path.join(scannerDir, 'audit_renderer_visualizations.mjs'),
      appRoot,
      temporaryDir,
    ], scannerDir);
    run('python3', [
      path.join(scannerDir, 'audit_hidden_runtime_capabilities.py'),
      appRoot,
      temporaryDir,
    ], scannerDir);
    run('python3', [
      path.join(scannerDir, 'join_ui_dataflow_audit.py'),
      temporaryDir,
    ], scannerDir);
    run(process.execPath, [
      path.join(scannerDir, 'build_control_gc_crosswalk.mjs'),
      path.dirname(scannerDir),
      path.join(temporaryDir, 'ui_control_dataflow_current.csv'),
      path.join(temporaryDir, '全功能入口到GC黄金链承接账本-current.csv'),
    ], scannerDir);

    const after = {
      source: staticScanSourceReceipt(appRoot),
      typescript: typescriptDependencyReceipt(appRoot),
      scanners: scannerReceipt(scannerDir),
    };
    after.git = gitReceipt(appRoot, staticScanGitScope(appRoot));
    if (JSON.stringify(before) !== JSON.stringify(after)) {
      throw new Error('source, dependencies, scanners, or scoped Git state changed during scan');
    }

    const ui = readJson(temporaryDir, 'renderer_controls_20260718.summary.json');
    const backend = readJson(temporaryDir, 'backend_endpoint_tables_20260718.summary.json');
    const visual = readJson(temporaryDir, 'renderer_visualization_candidates_20260718.summary.json');
    const hidden = readJson(temporaryDir, 'hidden_runtime_capabilities_current.summary.json');
    const joined = readJson(temporaryDir, 'ui_control_dataflow_current.summary.json');
    const outputNames = [
      'renderer_controls_20260718.csv',
      'renderer_controls_20260718.summary.json',
      'control_inventory_static_v1.csv',
      'control_inventory_static_v1.summary.json',
      'backend_endpoint_tables_20260718.csv',
      'backend_endpoint_tables_20260718.summary.json',
      'renderer_visualization_candidates_20260718.csv',
      'renderer_visualization_candidates_20260718.summary.json',
      'hidden_runtime_capabilities_current.csv',
      'hidden_runtime_capabilities_current.summary.json',
      'ui_control_dataflow_current.csv',
      'ui_control_dataflow_current.summary.json',
      '全功能入口到GC黄金链承接账本-current.csv',
    ];
    const receipt = {
      contract_version: 'YIYU-CYCLE004-CURRENT-DENOMINATOR-FREEZE-v1.0.0',
      snapshot_id: snapshotId,
      status: 'STATIC_DENOMINATOR_FROZEN_RUNTIME_NOT_PROVEN',
      evidence_ceiling: 'E1_STATIC_DISCOVERY_ONLY',
      started_at: startedAt,
      completed_at: new Date().toISOString(),
      app_root: appRoot,
      scanner_dir: scannerDir,
      source: before.source,
      dependencies: before.typescript,
      git: before.git,
      scanners: before.scanners,
      denominators: {
        renderer_controls: ui.controls,
        backend_endpoints: backend.endpoints,
        visualization_candidates: visual.candidates,
        hidden_runtime_evidence_rows: hidden.total_evidence_rows,
        joined_controls: joined.all_interaction_nodes,
      },
      outputs: outputNames.map((name) => outputReceipt(temporaryDir, name)),
      gates: {
        source_stable_during_scan: true,
        dependencies_stable_during_scan: true,
        scanners_stable_during_scan: true,
        scoped_git_state_stable_during_scan: true,
        joined_control_count_matches_renderer_count: joined.all_interaction_nodes === ui.controls,
        runtime_evaluated: false,
      },
      verdict: 'PARTIAL_NO_GO',
    };
    if (!receipt.gates.joined_control_count_matches_renderer_count) {
      throw new Error('joined control count does not match renderer control count');
    }
    fs.writeFileSync(
      path.join(temporaryDir, 'denominator-freeze-receipt.json'),
      `${JSON.stringify(receipt, null, 2)}\n`,
      'utf8',
    );
    fs.renameSync(temporaryDir, outputDir);
    moved = true;
    return receipt;
  } finally {
    if (!moved) fs.rmSync(temporaryDir, { recursive: true, force: true });
  }
}

async function main() {
  const [appRoot, scannerDir, outputDir, snapshotId] = process.argv.slice(2);
  if (!appRoot || !scannerDir || !outputDir || !snapshotId) {
    throw new Error(
      'usage: cycle004_current_denominator_freeze.mjs <app-root> <scanner-dir> <output-dir> <snapshot-id>',
    );
  }
  const receipt = await freezeCurrentDenominator({ appRoot, scannerDir, outputDir, snapshotId });
  process.stdout.write(`${JSON.stringify(receipt.denominators, null, 2)}\n`);
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  main().catch((error) => {
    process.stderr.write(`${error instanceof Error ? error.stack : String(error)}\n`);
    process.exitCode = 1;
  });
}
