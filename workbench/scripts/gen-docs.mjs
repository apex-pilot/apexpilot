/**
 * 从 `sdk/workbench/features/**\/*.yaml` 生成 SDK 文档（API 参考 + 索引）。
 *
 * 为什么生成而不是手写：同一份「这个功能输入什么、会报什么错」如果写两遍，
 * 一定有第二遍先过期，而且通常是错的那遍被外部集成方读到。manifest 是唯一事实源，
 * 文档只是它的一个视图 —— 改 yaml、重跑本脚本，文档自动跟上。
 *
 * 唯一例外是 `sdk/docs/tutorial/`（手写教程）：它讲的是「顺着做一个项目怎么走通」，
 * 不是能力清单，无法从 manifest 推导。所以这里只清理并重写 `api/` 与根 README。
 *
 * 用法：
 *   node scripts/gen-docs.mjs          # 写入 sdk/docs/
 *   node scripts/gen-docs.mjs --check  # 只检查有没有漂移，不写文件（CI 用）
 */

import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import yaml from 'js-yaml'

export const SDK_ROOT = resolve(fileURLToPath(new URL('.', import.meta.url)), '../..')
export const FEATURES_DIR = join(SDK_ROOT, 'workbench', 'features')
//: SDK 文档与 SDK 代码同仓：`sdk/docs/`。挪了这个目录，docs.contract.test.ts 会立刻红。
export const OUT_DIR = join(SDK_ROOT, 'docs')

const BANNER =
  '<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->'

const STATUS_LABELS = {
  stable: '可用',
  beta: '灰度',
  wip: '开发中',
  planned: '规划中',
}
const STATUS_ORDER = { stable: 0, beta: 1, wip: 2, planned: 3 }

/** 表格单元格里的竖线会直接破坏 markdown 表格结构。 */
function cell(text) {
  return String(text ?? '').replace(/\|/g, '\\|').replace(/\r?\n/g, ' ')
}

/** 递归收集 yaml 文件。 */
function walkYaml(dir) {
  const found = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory()) found.push(...walkYaml(full))
    else if (entry.name.endsWith('.yaml') || entry.name.endsWith('.yml')) found.push(full)
  }
  return found.sort()
}

/** 读入并做最小整理：按状态、再按标识排序。 */
export function loadManifests(dir = FEATURES_DIR) {
  const manifests = walkYaml(dir).map((path) => {
    const data = yaml.load(readFileSync(path, 'utf8'))
    if (!data || typeof data !== 'object' || !data.feature) {
      throw new Error(`${path} 不是合法的 manifest（缺 feature 字段）`)
    }
    return { ...data, source: path.slice(dir.length + 1) }
  })
  manifests.sort(
    (a, b) =>
      (STATUS_ORDER[a.status] ?? 9) - (STATUS_ORDER[b.status] ?? 9) ||
      String(a.feature).localeCompare(String(b.feature)),
  )
  return manifests
}

function fieldTable(fields, emptyText) {
  if (!fields || !fields.length) return emptyText
  const rows = fields.map((field) => {
    const example =
      field.example === undefined || field.example === null
        ? ''
        : `<br>例：\`${cell(JSON.stringify(field.example))}\``
    return `| \`${cell(field.name)}\` | \`${cell(field.type)}\` | ${field.required ? '是' : '否'} | ${cell(field.description)}${example} |`
  })
  return ['| 字段 | 类型 | 必填 | 说明 |', '|---|---|---|---|', ...rows].join('\n')
}

function featureSection(manifest) {
  const lines = []
  // 显式锚点：标题是中文时自动锚点不可预测，索引里的 #slug 会指向空处
  lines.push(`<a id="${slug(manifest.feature)}"></a>`)
  lines.push('')
  lines.push(`### ${manifest.title}`)
  lines.push('')
  lines.push(`- 标识：\`${manifest.feature}\``)
  lines.push(`- 状态：**${STATUS_LABELS[manifest.status] ?? manifest.status}**`)
  lines.push('')
  lines.push(`**是什么。** ${manifest.description.what}`)
  lines.push('')
  lines.push(`**解决什么。** ${manifest.description.why}`)
  lines.push('')
  lines.push(`**不做什么。** ${manifest.description.notDoing}`)
  lines.push('')

  if (manifest.usage?.sdk) {
    lines.push('#### SDK 用法', '', '```python', String(manifest.usage.sdk).trimEnd(), '```', '')
  }
  if (manifest.usage?.http) {
    lines.push('#### HTTP 用法', '', '```bash', String(manifest.usage.http).trimEnd(), '```', '')
  }
  // commands 是面板数据源；usage.http 里通常已经列了同样的命令，避免同一段出现两次
  if (manifest.tester?.commands?.length && !manifest.usage?.http) {
    lines.push('#### 命令', '', '```bash', ...manifest.tester.commands, '```', '')
  }

  lines.push('#### 输入', '', fieldTable(manifest.inputs, '无输入参数。'), '')
  lines.push('#### 输出', '', fieldTable(manifest.outputs, '无输出字段。'), '')
  lines.push('#### 错误', '')
  lines.push('')
  lines.push('| 错误码 | 含义 | 怎么复现 |')
  lines.push('|---|---|---|')
  for (const item of manifest.errors ?? []) {
    lines.push(`| \`${cell(item.code)}\` | ${cell(item.message)} | ${cell(item.trigger)} |`)
  }
  lines.push('')

  if (manifest.related?.length) {
    lines.push(`相关：${manifest.related.map((item) => `\`${item}\``).join('、')}`)
    lines.push('')
  }
  return lines.join('\n')
}

function modulePage(moduleName, items) {
  const counts = items.reduce((acc, item) => {
    acc[item.status] = (acc[item.status] ?? 0) + 1
    return acc
  }, {})
  const summary = Object.entries(STATUS_LABELS)
    .filter(([key]) => counts[key])
    .map(([key, label]) => `${label} ${counts[key]}`)
    .join(' / ')

  const index = items.map(
    (item) => `| [${cell(item.title)}](#${slug(item.feature)}) | ${STATUS_LABELS[item.status] ?? item.status} | ${cell(item.description.what)} |`,
  )

  return [
    BANNER,
    '',
    `# ${moduleName}`,
    '',
    `共 ${items.length} 项：${summary}。`,
    '',
    '| 功能 | 状态 | 一句话 |',
    '|---|---|---|',
    ...index,
    '',
    '---',
    '',
    ...items.map(featureSection),
  ].join('\n')
}

/** 给锚点用：markdown 标题的 id 由标识派生，保持稳定。 */
function slug(feature) {
  return feature.replace(/\./g, '').toLowerCase()
}

function indexPage(manifests) {
  const byModule = groupByModule(manifests)
  const rows = []
  for (const [moduleName, items] of byModule) {
    for (const item of items) {
      rows.push(
        `| [${cell(moduleName)}](${moduleName}.md) | ${cell(item.title)} | ${STATUS_LABELS[item.status] ?? item.status} | ${cell(item.description.what)} |`,
      )
    }
  }
  return [
    BANNER,
    '',
    '# API 参考（总索引）',
    '',
    `共 ${manifests.length} 项能力，覆盖 ${byModule.size} 个模块。按模块查看明细：`,
    '',
    ...[...byModule.keys()].map((name) => `- [${name}](${name}.md)（${byModule.get(name).length} 项）`),
    '',
    '## 全部能力',
    '',
    '| 模块 | 功能 | 状态 | 一句话 |',
    '|---|---|---|---|',
    ...rows,
    '',
  ].join('\n')
}

function rootReadme(manifests) {
  const byModule = groupByModule(manifests)
  const counts = manifests.reduce((acc, item) => {
    acc[item.status] = (acc[item.status] ?? 0) + 1
    return acc
  }, {})
  const usable = (counts.stable ?? 0) + (counts.beta ?? 0)

  const moduleRows = [...byModule].map(([moduleName, items]) => {
    const stable = items.filter((item) => item.status === 'stable').length
    return `| [${moduleName}](api/${moduleName}.md) | ${items.length} | ${stable} |`
  })

  return [
    BANNER,
    '',
    '# ApexPilot Framework SDK 文档',
    '',
    `共 ${manifests.length} 项能力，其中 ${usable} 项可用或灰度。这份文档**由 manifest 生成**，`,
    '不再维护第二份手写清单 —— 想确认某个能力现在什么状态，这里就是准确答案。',
    '',
    '## 先看这里',
    '',
    '- [系统教程](tutorial/README.md) —— 从零做一个多智能体平台，17 章顺序做完',
    '- [API 参考总索引](api/index.md) —— 按模块列出全部能力',
    '',
    '## 能力总览',
    '',
    '| 模块 | 能力数 | 其中可用 |',
    '|---|---|---|',
    ...moduleRows,
    '',
    '## 状态口径',
    '',
    '| 状态 | 含义 | 能不能依赖 |',
    '|---|---|---|',
    '| 可用（`stable`） | 已实现、有测试、实验台可现场验证 | 可以 |',
    '| 灰度（`beta`） | 已实现，接口仍可能调整 | 可以，但留意变更 |',
    '| 开发中（`wip`） | 部分可用，缺关键能力 | 不建议 |',
    '| 规划中（`planned`） | 尚未实现 | 不行 |',
    '',
    '状态不是自称：`workbench` 的契约测试会检查「标了可用的功能是否真有可运行面板」，',
    '只知道写 happy path 的条目过不了那道门。',
    '',
    '## 怎么更新这份文档',
    '',
    '```bash',
    'cd workbench',
    'npm run docs:gen     # 按 features/**/*.yaml 重新生成',
    'npm test             # 含漂移检测：生成物与磁盘不一致会失败',
    '```',
    '',
    '`tutorial/` 下的 17 章是手写的（讲的是上手路径，无法从 manifest 推导），生成器不会覆盖它。',
    '',
    '### 手写文档由测试守门',
    '',
    '生成物靠 `docs:gen` 保证一致，手写部分靠测试保证不自相矛盾。不需要 API key：',
    '',
    '```bash',
    'cd sdk',
    '.venv/bin/python -m pytest tests/test_docs_snippets.py -q       # 35 passed',
    '.venv/bin/python -m pytest tests/test_tutorial_acceptance.py -q # 33 passed',
    '```',
    '',
    '`test_docs_snippets.py` 检查四件事：',
    '',
    '| 检查 | 抓什么 |',
    '|---|---|',
    '| import 可执行 | 文档里每条 `from apexpilot...` 都真导一遍 |',
    '| API 契约 | 文档点名的方法/参数真的存在（防 `SandboxRegistry.get()` 这类） |',
    '| 链接有效 | 每处 `](xxx.md)` 指的文件存在（章节改名后最容易漏） |',
    '| 黑名单 | 曾写错、已修正的 API 用法不许复发 |',
    '',
    '它抓不到「完整片段能不能粘了就跑」——那交给 `test_tutorial_acceptance.py`（按章断言',
    '真实行为）和 `examples/ops_assistant/`（端到端样板）。改完手写文档跑一次；',
    '**改完库代码更要跑**：文档说的和代码做的脱钩时，这两个文件会红。',
    '',
  ].join('\n')
}

function groupByModule(manifests) {
  const buckets = new Map()
  for (const item of manifests) {
    const list = buckets.get(item.module) ?? []
    list.push(item)
    buckets.set(item.module, list)
  }
  return new Map([...buckets.entries()].sort((a, b) => String(a[0]).localeCompare(String(b[0]))))
}

/**
 * 渲染全部文档。返回 `{ 相对路径: 内容 }`，不碰磁盘 —— 测试据此做漂移比对。
 */
export function renderDocs(manifests) {
  const files = { 'README.md': rootReadme(manifests), 'api/index.md': indexPage(manifests) }
  for (const [moduleName, items] of groupByModule(manifests)) {
    files[`api/${moduleName}.md`] = modulePage(moduleName, items)
  }
  return files
}

function writeDocs(files) {
  const apiDir = join(OUT_DIR, 'api')
  if (existsSync(apiDir)) rmSync(apiDir, { recursive: true })
  mkdirSync(apiDir, { recursive: true })
  for (const [relPath, content] of Object.entries(files)) {
    const full = join(OUT_DIR, relPath)
    mkdirSync(join(full, '..'), { recursive: true })
    writeFileSync(full, content, 'utf8')
  }
  return Object.keys(files)
}

function checkDocs(files) {
  const problems = []
  for (const [relPath, content] of Object.entries(files)) {
    const full = join(OUT_DIR, relPath)
    if (!existsSync(full)) {
      problems.push(`缺少 ${relPath}`)
      continue
    }
    if (readFileSync(full, 'utf8') !== content) problems.push(`内容已过期 ${relPath}`)
  }
  const apiDir = join(OUT_DIR, 'api')
  if (existsSync(apiDir)) {
    const expected = new Set(Object.keys(files).filter((key) => key.startsWith('api/')))
    for (const entry of readdirSync(apiDir)) {
      if (!expected.has(`api/${entry}`)) problems.push(`多余文件 api/${entry}（对应 manifest 已删除？）`)
    }
  }
  return problems
}

function main() {
  const manifests = loadManifests()
  const files = renderDocs(manifests)

  if (process.argv.includes('--check')) {
    const problems = checkDocs(files)
    if (problems.length) {
      for (const problem of problems) process.stderr.write(`✗ ${problem}\n`)
      process.stderr.write('文档与 manifest 不一致，跑 `npm run docs:gen` 重新生成。\n')
      return 1
    }
    process.stdout.write(`✓ 文档与 manifest 一致（${Object.keys(files).length} 个文件）\n`)
    return 0
  }

  const written = writeDocs(files)
  process.stdout.write(`已生成 ${written.length} 个文件到 sdk/docs/：\n`)
  for (const relPath of written) process.stdout.write(`  ${relPath}\n`)
  return 0
}

// 只在直接执行时跑 main（被测试 import 时不能有副作用）
if (process.argv[1] && resolve(process.argv[1]) === resolve(fileURLToPath(import.meta.url))) {
  process.exitCode = main()
}
