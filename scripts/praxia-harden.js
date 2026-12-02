#!/usr/bin/env node

/**
 * Hook de post-build para Praxia Security Hub & BLA
 * Protege los bundles compilados del frontend contra ingenier\u00eda inversa,
 * scraping y extracci\u00f3n de l\u00f3gica propietaria.
 */

import fs from 'node:fs';
import path from 'node:path';
import { execSync } from 'node:child_process';

function stripSourceMaps(dir) {
  if (!fs.existsSync(dir)) return;
  const entries = fs.readdirSync(dir, { withFileTypes: true });
  for (const entry of entries) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      stripSourceMaps(fullPath);
    } else if (entry.name.endsWith('.map')) {
      try {
        fs.unlinkSync(fullPath);
      } catch {
        // Ignorar error al borrar mapa
      }
    } else if (entry.name.endsWith('.js')) {
      try {
        let fileContent = fs.readFileSync(fullPath, 'utf8');
        if (fileContent.includes('sourceMappingURL=')) {
          fileContent = fileContent.replace(/\/\/[#@]\s*sourceMappingURL=\S+/g, '');
          fs.writeFileSync(fullPath, fileContent, 'utf8');
        }
      } catch {
        // Ignorar error de lectura/escritura
      }
    }
  }
}

// Detecci\u00f3n autom\u00e1tica de directorio de build
const CANDIDATES = ['.next/static', 'dist/assets', 'dist', 'build/static', 'build'];
let targetRel = CANDIDATES.find(c => fs.existsSync(path.resolve(process.cwd(), c)));
if (!targetRel) {
  console.log('[praxia-harden] No se encontr\u00f3 directorio est\u00e1tico compilado (.next/static, dist, build). Saltando.');
  process.exit(0);
}

const TARGET_DIR = path.resolve(process.cwd(), targetRel);
console.log(`[praxia-harden] Iniciando hardening BLA Anti-Reverse Engineering en ${targetRel}...`);

const tempProtectedDir = path.resolve(process.cwd(), `${targetRel}-protected`);

try {
  if (fs.existsSync(tempProtectedDir)) {
    fs.rmSync(tempProtectedDir, { recursive: true, force: true });
  }

  execSync(`npx bla-agents protect "${TARGET_DIR}" -o "${tempProtectedDir}"`, {
    stdio: 'inherit',
    env: { ...process.env }
  });

  stripSourceMaps(tempProtectedDir);

  fs.rmSync(TARGET_DIR, { recursive: true, force: true });
  fs.renameSync(tempProtectedDir, TARGET_DIR);

  console.log('[praxia-harden] \u2705 Hardening BLA completado con \u00e9xito.');
} catch (err) {
  console.warn('[praxia-harden] \u26a0\ufe0f Advertencia durante el hardening BLA:', err.message);
  if (fs.existsSync(tempProtectedDir)) {
    try {
      fs.rmSync(tempProtectedDir, { recursive: true, force: true });
    } catch {
      // Ignorar limpieza fallida
    }
  }
}
