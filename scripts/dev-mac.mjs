#!/usr/bin/env node
/**
 * macOS Apple Silicon (16GB) native 5-service launcher.
 * Invoked automatically by `scripts/dev.mjs` when `process.platform === 'darwin'`.
 *
 * Services:
 *  - 8080: llama-server (Metal GPU) serving HaS_4.0_0.6B GGUF
 *  - 8082: Apple Vision OCR (Neural Engine / Metal GPU) by default, or PaddleOCR CPU (.venv-ocr) via MAC_OCR_BACKEND=paddle
 *  - 8090: Mac Visual Features (.venv-vision, YOLOWorld on MPS + OpenCV QR/red-seal)
 *  - 8000: FastAPI Backend (.venv)
 *  - 3000: Vite Frontend
 */
import { spawn, spawnSync } from 'node:child_process';
import { createWriteStream, existsSync, mkdirSync, readFileSync } from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const backendDir = path.join(repoRoot, 'backend');
const frontendDir = path.join(repoRoot, 'frontend');
const logsDir = path.join(repoRoot, 'logs');
mkdirSync(logsDir, { recursive: true });

function parseEnv(filePath) {
  if (!existsSync(filePath)) return {};
  const values = {};
  for (const raw of readFileSync(filePath, 'utf8').split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const match = line.match(/^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/);
    if (!match) continue;
    let value = match[2].trim();
    if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) {
      value = value.slice(1, -1);
    }
    values[match[1]] = value;
  }
  return values;
}

const fileEnv = {
  ...parseEnv(path.join(backendDir, '.env')),
  ...parseEnv(path.join(repoRoot, '.env')),
};

// Values this launcher also prints (log lines, startup errors) are read per key
// with the same precedence as `env` below (.env over the shell), never through
// `env`, which carries the whole process environment to the child services.
const launcherSetting = (name) => fileEnv[name] ?? process.env[name];
const hasMacQuantize = fileEnv.HAS_MAC_QUANTIZE || 'Q8_0';
const locateAnythingPort = fileEnv.LOCATE_ANYTHING_PORT || '8090';

const env = {
  ...process.env,
  ...fileEnv,
  PYTHONUNBUFFERED: '1',
  NO_PROXY: fileEnv.NO_PROXY || '127.0.0.1,localhost',
  no_proxy: fileEnv.NO_PROXY || '127.0.0.1,localhost',
  PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK: fileEnv.PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK || 'True',
  OCR_ALLOW_CPU: fileEnv.OCR_ALLOW_CPU || '1',
  OCR_REQUIRE_GPU: fileEnv.OCR_REQUIRE_GPU || 'false',
  OCR_VL_ENABLED: fileEnv.OCR_VL_ENABLED || '0',
  OCR_STRUCTURE_ENABLED: fileEnv.OCR_STRUCTURE_ENABLED || '1',
  OCR_STRUCTURE_PRIMARY: fileEnv.OCR_STRUCTURE_PRIMARY || '1',
  OCR_STRUCTURE_WARMUP: fileEnv.OCR_STRUCTURE_WARMUP || '1',
  OCR_BASE_URL: fileEnv.OCR_BASE_URL || 'http://127.0.0.1:8082',
  HAS_TEXT_RUNTIME: fileEnv.HAS_TEXT_RUNTIME || 'llamacpp',
  HAS_LLAMACPP_BASE_URL: fileEnv.HAS_LLAMACPP_BASE_URL || 'http://127.0.0.1:8080/v1',
  HAS_TEXT_VLLM_BASE_URL: fileEnv.HAS_TEXT_VLLM_BASE_URL || 'http://127.0.0.1:8080/v1',
  HAS_TEXT_MODEL_NAME: fileEnv.HAS_TEXT_MODEL_NAME || 'HaS_Text_0209_0.6B',
  HAS_TEXT_DEVICE: fileEnv.HAS_TEXT_DEVICE || 'metal',
  HAS_TEXT_GPU_PROVIDER: fileEnv.HAS_TEXT_GPU_PROVIDER || 'metal',
  HAS_TEXT_N_GPU_LAYERS: fileEnv.HAS_TEXT_N_GPU_LAYERS || '-1',
  LOCATE_ANYTHING_ENABLED: fileEnv.LOCATE_ANYTHING_ENABLED || '1',
  LOCATE_ANYTHING_PORT: locateAnythingPort,
  LOCATE_ANYTHING_DEVICE: fileEnv.LOCATE_ANYTHING_DEVICE || 'mps',
  VISUAL_FEATURES_BASE_URL: fileEnv.VISUAL_FEATURES_BASE_URL || 'http://127.0.0.1:8090',
  VISUAL_FEATURES_MODEL_NAME: fileEnv.VISUAL_FEATURES_MODEL_NAME || 'YOLOWorld-MPS-Visual',
  JOB_CONCURRENCY: fileEnv.JOB_CONCURRENCY || '2',
  BATCH_RECOGNITION_PAGE_CONCURRENCY: fileEnv.BATCH_RECOGNITION_PAGE_CONCURRENCY || '6',
  HAS_NER_MAX_PARALLEL_REQUESTS: fileEnv.HAS_NER_MAX_PARALLEL_REQUESTS || '4',
  HAS_NER_GLOBAL_MAX_INFLIGHT: fileEnv.HAS_NER_GLOBAL_MAX_INFLIGHT || '4',
  VISUAL_FEATURES_CONCURRENCY: fileEnv.VISUAL_FEATURES_CONCURRENCY || '2',
  VISUAL_DETECT_BATCH_CATEGORIES: fileEnv.VISUAL_DETECT_BATCH_CATEGORIES || 'true',
  VISUAL_EDGE_SEAL_REFINE: fileEnv.VISUAL_EDGE_SEAL_REFINE || 'false',
  VISUAL_TILE_RETRY: fileEnv.VISUAL_TILE_RETRY || 'true',
  VISUAL_TILE_RETRY_EXCLUDE_SLUGS: fileEnv.VISUAL_TILE_RETRY_EXCLUDE_SLUGS ?? 'official_seal',
  HAS_VISION_SMART_RESIDUAL_GATE: fileEnv.HAS_VISION_SMART_RESIDUAL_GATE || 'false',
  HAS_VISION_PARALLEL_BRIDGE_NER: fileEnv.HAS_VISION_PARALLEL_BRIDGE_NER || 'true',
  VISION_DUAL_PIPELINE_PARALLEL: fileEnv.VISION_DUAL_PIPELINE_PARALLEL || 'true',
  SERIALIZE_SHARED_GPU_MODELS: fileEnv.SERIALIZE_SHARED_GPU_MODELS || 'true',
  MAC_OCR_BACKEND: fileEnv.MAC_OCR_BACKEND || 'apple_vision',
  MAC_OCR_CONCURRENCY: fileEnv.MAC_OCR_CONCURRENCY || '2',
  MAC_VISUAL_HALF: fileEnv.MAC_VISUAL_HALF || '1',
  HAS_LLAMA_PARALLEL_SLOTS: fileEnv.HAS_LLAMA_PARALLEL_SLOTS || '4',
  HAS_MAC_QUANTIZE: hasMacQuantize,
};

const backendPython = path.resolve(repoRoot, launcherSetting('MAC_BACKEND_VENV') || '.venv', 'bin', 'python');
const ocrPython = path.resolve(repoRoot, launcherSetting('MAC_OCR_VENV') || '.venv-ocr', 'bin', 'python');
const visionPython = path.resolve(repoRoot, launcherSetting('MAC_VISION_VENV') || '.venv-vision', 'bin', 'python');
const locatePort = Number(locateAnythingPort);

function resolveBackendPath(rawPath, fallbackRelative) {
  const value = (rawPath || fallbackRelative).trim();
  if (path.isAbsolute(value)) return value;
  const fromBackend = path.resolve(backendDir, value);
  if (existsSync(fromBackend)) return fromBackend;
  return path.resolve(repoRoot, value);
}

function findLlamaBin(binaryName) {
  for (const candidate of [`/opt/homebrew/bin/${binaryName}`, `/usr/local/bin/${binaryName}`]) {
    if (existsSync(candidate)) return candidate;
  }
  const which = spawnSync('which', [binaryName], { encoding: 'utf8' });
  const resolved = (which.stdout || '').trim();
  return resolved || '';
}

function findLlamaServer() {
  if (env.LLAMA_SERVER_BIN && existsSync(env.LLAMA_SERVER_BIN)) return env.LLAMA_SERVER_BIN;
  const resolved = findLlamaBin('llama-server');
  if (resolved) return resolved;
  throw new Error('llama-server not found. Install with: brew install llama.cpp');
}

function detectPerformanceCores() {
  const res = spawnSync('sysctl', ['-n', 'hw.perflevel0.physicalcpu'], { encoding: 'utf8' });
  const parsed = Number.parseInt((res.stdout || '').trim(), 10);
  if (Number.isFinite(parsed) && parsed >= 2 && parsed <= 32) return parsed;
  const fallback = spawnSync('sysctl', ['-n', 'hw.ncpu'], { encoding: 'utf8' });
  const total = Number.parseInt((fallback.stdout || '').trim(), 10);
  return Number.isFinite(total) && total >= 2 ? Math.max(2, total - 2) : 6;
}

function resolveQuantizedHasModel(sourceModel) {
  const targetQuant = String(hasMacQuantize).trim().toUpperCase();
  if (!targetQuant || ['OFF', 'NONE', '0', 'FALSE', 'F16', 'BF16'].includes(targetQuant)) {
    return sourceModel;
  }
  const baseName = path.basename(sourceModel).toLowerCase();
  // Skip if user already pointed HAS_MODEL_PATH at a quantized GGUF
  if (/(?:^|[._-])(q[2-8]_[01k]|iq[1-4])/i.test(baseName)) {
    return sourceModel;
  }
  const quantPath = sourceModel.replace(/\.gguf$/i, `.${targetQuant}.gguf`);
  if (existsSync(quantPath)) {
    console.log(`[dev-mac] using quantized HaS model: ${path.basename(quantPath)}`);
    return quantPath;
  }
  const quantBin = findLlamaBin('llama-quantize');
  if (!quantBin) {
    console.warn(`[dev-mac] llama-quantize not found; using original ${path.basename(sourceModel)}`);
    return sourceModel;
  }
  console.log(`[dev-mac] auto-quantizing ${path.basename(sourceModel)} -> ${path.basename(quantPath)} (${targetQuant}) ...`);
  const res = spawnSync(quantBin, [sourceModel, quantPath, targetQuant], { stdio: 'pipe', encoding: 'utf8' });
  if (res.status === 0 && existsSync(quantPath)) {
    console.log(`[dev-mac] quantization complete: ${path.basename(quantPath)}`);
    return quantPath;
  }
  console.warn(`[dev-mac] llama-quantize failed (code=${res.status}); falling back to ${path.basename(sourceModel)}`);
  return sourceModel;
}

const children = [];

function pipe(name, stream, out) {
  let buffer = '';
  stream.on('data', (chunk) => {
    buffer += chunk.toString();
    const lines = buffer.split(/\r?\n/);
    buffer = lines.pop() || '';
    for (const line of lines) {
      const text = `[${name}] ${line}\n`;
      process.stdout.write(text);
      out.write(text);
    }
  });
}

function spawnLogged(name, command, args, options = {}) {
  const out = createWriteStream(path.join(logsDir, `${name}.log`), { flags: 'a' });
  out.write(`\n\n===== ${new Date().toISOString()} ${command} ${args.join(' ')} =====\n`);
  const child = spawn(command, args, {
    cwd: options.cwd || repoRoot,
    env: options.env || { ...env, PYTHONPATH: backendDir },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  children.push(child);
  child.exited = new Promise((resolve) => {
    child.on('exit', (code, signal) => resolve({ code, signal }));
    child.on('error', () => resolve({ code: null, signal: null }));
  });
  pipe(name, child.stdout, out);
  pipe(name, child.stderr, out);
  child.on('exit', (code, signal) => {
    const msg = `[dev-mac] ${name} exited code=${code ?? ''} signal=${signal ?? ''}\n`;
    process.stdout.write(msg);
    out.write(msg);
  });
  console.log(`[dev-mac] started ${name} pid=${child.pid}`);
  return child;
}

function probePort(host, port) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host, port, timeout: 1000 });
    socket.on('connect', () => {
      socket.destroy();
      resolve(true);
    });
    socket.on('timeout', () => {
      socket.destroy();
      resolve(false);
    });
    socket.on('error', () => resolve(false));
  });
}

async function ensurePortFree(port, label) {
  if (await probePort('127.0.0.1', port)) {
    throw new Error(`Port ${port} (${label}) is already in use. Run "npm run stop" first.`);
  }
}

async function waitPort(port, label, timeoutMs = 120000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    if (await probePort('127.0.0.1', port)) return;
    await new Promise((r) => setTimeout(r, 1000));
  }
  throw new Error(`${label} did not open port ${port} before timeout`);
}

async function waitJson(url, predicate, label, timeoutMs = 240000, child = null) {
  let last = '';
  const poll = async () => {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      try {
        const resp = await fetch(url, { signal: AbortSignal.timeout(5000) });
        if (resp.ok) {
          const body = await resp.json();
          if (!predicate || predicate(body)) return body;
          last = JSON.stringify(body).slice(0, 240);
        } else {
          last = `${resp.status} ${resp.statusText}`;
        }
      } catch (e) {
        last = e?.message || 'request failed';
      }
      await new Promise((r) => setTimeout(r, 1500));
    }
    throw new Error(`${label} not ready before timeout; last response: ${last || 'none'}`);
  };
  if (!child?.exited) return poll();
  const crashed = child.exited.then(({ code, signal }) => {
    throw new Error(`${label} exited (code=${code ?? ''} signal=${signal ?? ''}); inspect logs/${label}.log`);
  });
  crashed.catch(() => {});
  return Promise.race([poll(), crashed]);
}

function checkPrereqs() {
  for (const [label, binPath, hint] of [
    ['backend venv', backendPython, 'uv venv --python 3.11 .venv && uv pip install --python .venv/bin/python -r backend/requirements-ci.txt'],
    ['OCR venv', ocrPython, 'uv venv --python 3.11 .venv-ocr && uv pip install --python .venv-ocr/bin/python -r backend/requirements-mac-ocr.txt'],
    ['Vision venv', visionPython, 'uv venv --python 3.11 .venv-vision && uv pip install --python .venv-vision/bin/python -r backend/requirements-mac-vision.txt'],
  ]) {
    if (!existsSync(binPath)) {
      throw new Error(`Missing ${label} (${binPath}). Create it with:\n  ${hint}`);
    }
  }
  const hasModel = resolveBackendPath(launcherSetting('HAS_MODEL_PATH'), 'models/has/has_4.0_0.6B.gguf');
  if (!existsSync(hasModel)) {
    throw new Error(`Missing HaS GGUF model at ${hasModel}. Download xuanwulab/HaS_4.0_0.6B_GGUF (has_4.0_0.6B.gguf).`);
  }
  return { hasModel };
}

async function main() {
  const { hasModel } = checkPrereqs();
  const llamaBin = findLlamaServer();

  // 1. HaS Text NER (8080, Metal GPU with 4-slot continuous batching & P-core pinning)
  await ensurePortFree(8080, 'has-llama-server');
  const activeHasModel = resolveQuantizedHasModel(hasModel);
  const pCores = Number.parseInt(env.HAS_LLAMA_THREADS || '', 10) || detectPerformanceCores();
  const parallelSlots = Math.max(1, Math.min(8, Number.parseInt(env.HAS_LLAMA_PARALLEL_SLOTS || '4', 10) || 4));
  const kvType = String(env.HAS_LLAMA_KV_CACHE_TYPE || 'q8_0').trim() || 'q8_0';
  const hasChild = spawnLogged('has-llama-server', llamaBin, [
    '-m', activeHasModel,
    '--host', '127.0.0.1',
    '--port', '8080',
    '-ngl', String(env.HAS_TEXT_N_GPU_LAYERS || '-1'),
    '-c', String(env.HAS_LLAMA_CTX_SIZE || '8192'),
    '-np', String(parallelSlots),
    '-cb',
    '-fa', 'on',
    '-ctk', kvType,
    '-ctv', kvType,
    '-t', String(pCores),
    '-tb', String(pCores),
    '--alias', env.HAS_TEXT_MODEL_NAME || 'HaS_Text_0209_0.6B',
    '--reasoning', 'off',
  ]);
  await waitJson('http://127.0.0.1:8080/v1/models', (b) => Array.isArray(b.data), 'has-llama-server', 180000, hasChild);

  // 2. Visual Features (8090, YOLOWorld MPS)
  if (env.LOCATE_ANYTHING_ENABLED !== '0') {
    await ensurePortFree(locatePort, 'mac-visual');
    const visualModel = resolveBackendPath(env.MAC_VISUAL_MODEL_PATH, 'models/vision/yolov8s-worldv2.pt');
    const visualModelArg = existsSync(visualModel) ? visualModel : (env.MAC_VISUAL_MODEL_PATH || 'yolov8s-worldv2.pt');
    const visualChild = spawnLogged(
      'mac-visual',
      visionPython,
      [
        'scripts/mac_visual_server.py',
        '--model', visualModelArg,
        '--device', env.MAC_VISUAL_DEVICE || 'mps',
        '--host', '127.0.0.1',
        '--port', String(locatePort),
      ],
      { cwd: backendDir },
    );
    await waitJson(`http://127.0.0.1:${locatePort}/health`, (b) => b.ready === true, 'mac-visual', 240000, visualChild);
  }

  // 3. OCR Service (8082): Apple Vision (Neural Engine / Metal) by default, PaddleOCR CPU fallback
  await ensurePortFree(8082, 'ocr-server');
  const requestedOcrBackend = String(env.MAC_OCR_BACKEND || 'apple_vision').trim().toLowerCase();
  let ocrScript = 'scripts/ocr_server.py';
  if (requestedOcrBackend !== 'paddle') {
    const probe = spawnSync(ocrPython, ['-c', 'import Vision, Quartz'], { stdio: 'ignore' });
    if (probe.status === 0) {
      ocrScript = 'scripts/mac_ocr_server.py';
    } else {
      console.warn('[dev-mac] pyobjc Vision unavailable in .venv-ocr; falling back to scripts/ocr_server.py (CPU)');
    }
  }
  console.log(`[dev-mac] starting OCR service via ${ocrScript}`);
  const ocrChild = spawnLogged('ocr-server', ocrPython, [ocrScript], { cwd: backendDir });
  await waitJson('http://127.0.0.1:8082/health', (b) => b.ready === true, 'ocr-server', 300000, ocrChild);

  // 4. FastAPI Backend (8000)
  await ensurePortFree(8000, 'backend');
  const backendChild = spawnLogged(
    'backend',
    backendPython,
    ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8000'],
    { cwd: backendDir },
  );
  await waitJson('http://127.0.0.1:8000/health/services', (b) => b.all_online === true, 'backend', 180000, backendChild);

  // 5. Best-effort warmup
  if (env.MAC_SKIP_WARMUP !== '1') {
    console.log('[dev-mac] running warmup (best-effort)');
    const warmup = spawnLogged('warmup', backendPython, ['scripts/warmup_models.py'], { cwd: backendDir });
    await warmup.exited;
  }

  // 6. Vite Frontend (3000)
  await ensurePortFree(3000, 'frontend');
  spawnLogged(
    'frontend',
    'npm',
    ['run', 'dev', '--', '--host', '127.0.0.1', '--port', '3000', '--strictPort'],
    { cwd: frontendDir, env: { ...process.env, NO_PROXY: '127.0.0.1,localhost' } },
  );
  await waitPort(3000, 'frontend', 120000);

  console.log('[dev-mac] all 5 services online: http://localhost:3000');
  await new Promise(() => {});
}

function shutdown(code = 0) {
  for (const child of children.reverse()) {
    if (!child.pid || child.killed) continue;
    try {
      child.kill('SIGTERM');
    } catch {}
  }
  process.exit(code);
}

process.on('SIGINT', () => shutdown(0));
process.on('SIGTERM', () => shutdown(0));

main().catch((err) => {
  console.error(`[dev-mac] startup failed: ${err?.message || err}`);
  shutdown(1);
});
