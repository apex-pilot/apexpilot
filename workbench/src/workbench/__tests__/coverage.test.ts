/**
 * G-COVER 门禁：36 项能力逐项可定位，且有任务或「不做」声明。
 *
 * 为什么用子进程而不是 import：这是一道**门禁**，要按「CI 里怎么跑」来验。
 * 直接 import 会绕开 exit code 与 --check 分支，测不到真正会红的那条路。
 */
import { execFileSync } from 'node:child_process'
import { describe, it, expect } from 'vitest'

describe('G-COVER 能力清单', () => {
  it('矩阵与 features/ 双向一致，且生成的清单没有漂移', () => {
    let failure = ''
    try {
      execFileSync(process.execPath, ['scripts/coverage.mjs', '--check'], {
        cwd: process.cwd(),
        stdio: 'pipe',
      })
    } catch (error) {
      const stderr = (error as { stderr?: Buffer }).stderr
      failure = stderr ? stderr.toString() : String(error)
    }
    expect(failure, failure).toBe('')
  })
})
