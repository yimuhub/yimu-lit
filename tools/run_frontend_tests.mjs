// CI / npm test 的前端回归总入口：跑 tests/*.mjs，避免旧版 .js 手工脚本混入门禁。
import { spawnSync } from 'node:child_process';
import { readdirSync } from 'node:fs';
import { join } from 'node:path';

const root = process.cwd();
const files = readdirSync(join(root, 'tests'))
  .filter((name) => name.endsWith('.mjs'))
  .sort();

if (!files.length) {
  console.error('未找到 tests/*.mjs 前端回归脚本');
  process.exit(1);
}

for (const file of files) {
  console.log(`▶ ${file}`);
  const result = spawnSync(process.execPath, [join('tests', file)], {
    stdio: 'inherit',
    cwd: root,
  });
  if (result.status !== 0) {
    console.error(`✖ ${file} 失败（exit ${result.status}）`);
    process.exit(result.status || 1);
  }
}

console.log(`✅ ${files.length} 个前端回归脚本全部通过`);
