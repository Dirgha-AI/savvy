/**
 * Builds a clean, submission-only Overleaf / arXiv upload bundle in dist/arxiv-bundle/
 * (plus dist/arxiv-bundle.tar.gz when `tar` is available).
 *
 * Includes ONLY main.tex, arXiv's 00README.XXX manifest, a concise BUILD-AND-SUBMIT.txt,
 * and SHA256SUMS.txt — never audit notes, benchmark images, or runtime data.
 */
import crypto from 'node:crypto';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const ROOT = path.resolve(__dirname, '..');

function sha256(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex');
}

function buildBundle() {
  const srcTex = path.join(ROOT, 'paper', 'main.tex');
  if (!fs.existsSync(srcTex)) {
    throw new Error(`Missing ${srcTex}`);
  }

  // Verify paper metrics and static LaTeX checks first (fails closed).
  execFileSync(process.execPath, [path.join(ROOT, 'scripts', 'build_paper.mjs')], {
    cwd: ROOT,
    stdio: 'pipe',
  });

  const bundleDir = path.join(ROOT, 'dist', 'arxiv-bundle');
  fs.rmSync(bundleDir, { recursive: true, force: true });
  fs.mkdirSync(bundleDir, { recursive: true });

  // 1. main.tex + figures
  fs.copyFileSync(srcTex, path.join(bundleDir, 'main.tex'));
  const srcFigs = path.join(ROOT, 'paper', 'figures');
  const dstFigs = path.join(bundleDir, 'figures');
  fs.mkdirSync(dstFigs, { recursive: true });
  const figFiles = fs.readdirSync(srcFigs).filter((f) => /\.(png|pdf|jpg)$/i.test(f)).sort();
  for (const f of figFiles) fs.copyFileSync(path.join(srcFigs, f), path.join(dstFigs, f));

  // 2. arXiv 00README.XXX manifest declaring top-level TeX file
  const readmeManifest = `main.tex toplevel\n`;
  fs.writeFileSync(path.join(bundleDir, '00README.XXX'), readmeManifest, 'utf8');

  // 3. Concise non-LaTeX instructions (ignored by arXiv TeX build if placed safely, or omit from upload if desired)
  const submitNote = [
    'Savvy Paper P1 — Clean Overleaf / arXiv Bundle',
    '==============================================',
    'Compile main.tex with pdfLaTeX (TeX Live 2023+ recommended).',
    'Primary category: cs.AI (or cs.SE) | Cross-list: cs.HC',
    'Check Tables 1-4, Figures 1-5, and all 36 bibliography entries in the compiled PDF.',
    'See paper/ARXIV-CHECKLIST.md in the repository for the full submission checklist.',
    '',
  ].join('\n');
  fs.writeFileSync(path.join(bundleDir, 'BUILD-AND-SUBMIT.txt'), submitNote, 'utf8');

  // 4. SHA-256 checksums for bundled submission files
  const files = ['main.tex', '00README.XXX', 'BUILD-AND-SUBMIT.txt',
    ...figFiles.map((f) => `figures/${f}`)];
  const checksumLines = files.map((name) => {
    const digest = sha256(fs.readFileSync(path.join(bundleDir, name)));
    return `${digest}  ${name}`;
  });
  fs.writeFileSync(path.join(bundleDir, 'SHA256SUMS.txt'), `${checksumLines.join('\n')}\n`, 'utf8');

  // 5. Create dist/arxiv-bundle.tar.gz containing ONLY main.tex and 00README.XXX (arXiv-clean!)
  const archivePath = path.join(ROOT, 'dist', 'arxiv-bundle.tar.gz');
  let archiveCreated = false;
  try {
    execFileSync('tar', ['-czf', archivePath, '-C', bundleDir, 'main.tex', '00README.XXX', 'figures'], {
      stdio: 'pipe',
    });
    archiveCreated = true;
  } catch {
    archiveCreated = false;
  }

  console.log(
    JSON.stringify(
      {
        ok: true,
        bundleDir: 'dist/arxiv-bundle',
        files: [...files, 'SHA256SUMS.txt'],
        archive: archiveCreated ? 'dist/arxiv-bundle.tar.gz' : null,
        archiveContains: archiveCreated ? ['main.tex', '00README.XXX', 'figures'] : [],
        archiveSha256: archiveCreated ? sha256(fs.readFileSync(archivePath)) : null,
      },
      null,
      2,
    ),
  );
}

buildBundle();
