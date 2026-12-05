#!/usr/bin/env node
/**
 * 校验 DSH cordis.patch.yml 的语法与结构。
 *
 * 为什么要这个脚本：DSH 的 Loader 特支持 `!!js <expr>` 这个自定义 tag
 * （agent-preset 的 group marker 会原样保留子插件里的 !!js，直到子插件自己加载），
 * 但 js-yaml 不认识这个 tag，直接 parse 会抛
 *   YAMLException: unknown tag !<tag:yaml.org,2002:js>
 * 所以校验时先把 `!!js <剩余行内容>` 替换成等长占位字符串，再交给 js-yaml。
 * 注意：这只是校验手段，**不要**因此把文件里的 !!js 改掉。
 *
 * 用法：
 *   node tools/check_cordis_yaml.js <file.yml> [<file2.yml> ...]
 * 退出码：0 全部通过；1 有失败。
 */
'use strict';

const fs = require('fs');
const path = require('path');

const JS_YAML_CANDIDATES = [
  'C:/Users/28067/.dsh/profiles/desktop/node_modules/js-yaml',
  'js-yaml',
];

function loadYaml() {
  for (const c of JS_YAML_CANDIDATES) {
    try {
      return require(c);
    } catch (_e) {
      /* 继续尝试下一个 */
    }
  }
  console.error('找不到 js-yaml，请确认 profile 目录存在');
  process.exit(2);
}

const yaml = loadYaml();

/** 把 `!!js <expr>` 换成 `"__JS_EXPR__"`，保持行号不变。 */
function stripJsTags(text) {
  return text
    .split(/\r?\n/)
    .map((line) => {
      const m = line.match(/^(\s*(?:disabled|enabled)\s*:\s*)!!js\s+.+$/);
      if (m) return `${m[1]}"__JS_EXPR__"`;
      return line.replace(/!!js\s+/g, '__JS_EXPR__ ');
    })
    .join('\n');
}

function checkFile(file) {
  const abs = path.resolve(file);
  const problems = [];
  const info = [];

  if (!fs.existsSync(abs)) {
    return { abs, ok: false, problems: ['文件不存在'], info };
  }
  const raw = fs.readFileSync(abs, 'utf8');
  const stripped = stripJsTags(raw);

  let doc;
  try {
    doc = yaml.load(stripped);
  } catch (e) {
    return { abs, ok: false, problems: [`YAML 解析失败: ${e.message}`], info };
  }

  if (!Array.isArray(doc)) {
    problems.push('顶层必须是数组（每个元素是一个副插件补丁）');
    return { abs, ok: false, problems, info };
  }

  info.push(`顶层 ${doc.length} 个补丁节点`);

  doc.forEach((node, i) => {
    if (!node || typeof node !== 'object') {
      problems.push(`[${i}] 不是对象`);
      return;
    }
    // 顶层节点有两种形态：
    //   A) id 定向覆盖行：{ id, name?, config?, disabled? }
    //   B) 补丁行：{ insert: [...] } / { override: ... } / { remove: ... }
    const PATCH_KEYS = ['insert', 'override', 'remove'];
    const ROW_KEYS = ['id', 'name', 'config', 'disabled'];
    const keys = Object.keys(node);
    const isPatchRow = keys.some((k) => PATCH_KEYS.includes(k));
    if (isPatchRow) {
      for (const k of keys) {
        if (!PATCH_KEYS.includes(k)) {
          problems.push(`[${i}] 补丁行内出现不适用的键 "${k}"（只允许 insert / override / remove）`);
        }
      }
    } else {
      if (!node.id) problems.push(`[${i}] 既不是补丁行也没有 id`);
      for (const k of keys) {
        if (!ROW_KEYS.includes(k)) {
          problems.push(`[${i}] 覆盖行出现了未知键 "${k}"（只允许 id / name / config / disabled）`);
        }
      }
      const cfgOk = node.config === undefined || (node.config && typeof node.config === 'object');
      if (!cfgOk) problems.push(`[${i}] 覆盖行 ${node.id} 的 config 不是对象`);
    }
    if (node.insert && !Array.isArray(node.insert)) {
      problems.push(`[${i}].insert 必须是数组`);
    }
    for (const row of node.insert || []) {      if (!row || typeof row !== 'object') {
        problems.push(`[${i}].insert 内出现非对象行`);
        continue;
      }
      const { id, name, config, disabled } = row;
      if (!id) problems.push(`[${i}] insert 行缺 id`);
      if (!name) problems.push(`[${i}] insert 行 ${id || '?'} 缺 name`);
      if (name === '@deepseek-ai/dsh-agent-preset') {
        if (!config || typeof config !== 'object') {
          problems.push(`[${i}] 预设 ${id} 缺 config`);
          continue;
        }
        if (!config.id) problems.push(`[${i}] 预设 ${id} 的 config.id 缺失（必填）`);
        else if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(config.id)) {
          problems.push(`[${i}] 预设 ${id} 的 config.id "${config.id}" 须为小写字母数字连字符`);
        }
        if (!Array.isArray(config.plugins)) {
          problems.push(`[${i}] 预设 ${id} 的 config.plugins 缺失或不是数组（必填）`);
        } else {
          const ids = new Set();
          for (const p of config.plugins) {
            if (!p || !p.id || !p.name) {
              problems.push(`[${i}] 预设 ${config.id} 内有插件行缺 id 或 name`);
              continue;
            }
            if (ids.has(p.id)) problems.push(`[${i}] 预设 ${config.id} 内插件 id "${p.id}" 重复`);
            ids.add(p.id);
          }
          info.push(`  预设 ${config.id}: ${config.plugins.length} 个插件, order=${config.order ?? '-'}`);
          const hasPersona = config.plugins.some((p) => p && p.name === '@deepseek-ai/dsh-persona');
          if (!hasPersona) info.push(`  ⚠ 预设 ${config.id} 没有 dsh-persona，角色话术无人承载`);
        }
      }
    }
  });

  return { abs, ok: problems.length === 0, problems, info };
}

const files = process.argv.slice(2);
if (files.length === 0) {
  console.error('用法: node tools/check_cordis_yaml.js <file.yml> [...]');
  process.exit(2);
}

let failed = 0;
for (const f of files) {
  const r = checkFile(f);
  console.log(`${r.ok ? '✓' : '✗'} ${r.abs}`);
  for (const line of r.info) console.log(`    ${line}`);
  for (const p of r.problems) console.log(`    ✗ ${p}`);
  if (!r.ok) failed += 1;
}

console.log(failed === 0 ? '\n全部通过' : `\n${failed} 个文件有问题`);
process.exit(failed === 0 ? 0 : 1);
