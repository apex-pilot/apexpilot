/**
 * 「使用方案」的数据形状。
 *
 * 为什么不用 yaml：每一步都要绑定一个**真实的调用函数**。写成 yaml 就得再维护
 * 一张「字符串 → 函数」的映射表，两边必然漂移；写在这里，函数名打错是编译错误，
 * 而不是等用户点了按钮才发现面板不动。
 *
 * 叙述性文本（场景、取舍、坑）与调用代码放在同一个文件，也是同一个理由：
 * 改了调用顺序，`because` 必须跟着改；拆到两个文件里就没人记得改。
 */

/** 步骤之间传递数据的载体。`out[stepId]` 是那一步的返回值。 */
export interface StepContext {
  out: Record<string, unknown>
}

export interface RecipeStep {
  id: string
  label: string
  /** 这一步在做什么，一句话 */
  what: string
  /**
   * 跳过它会怎样。
   *
   * 这是「步骤可勾选」的全部价值：不是让人自由拼积木，而是让人亲手制造一次
   * 缺步骤的失败——`hits: []`、`injected: 0` 比任何一句「必须先入库」都有说服力。
   */
  because: string
  /** 可选增强（默认不勾）。默认全勾，个别步骤默认关 */
  optional?: boolean
  /** 真实调用。没有 run 的步骤是「只讲不跑」，必须写 blockedBy */
  run?: (ctx: StepContext) => Promise<unknown>
  /** 不能跑的原因（缺哪个端点 / 缺哪段宿主编排）。有 run 就不要写这个 */
  blockedBy?: string
}

export interface Recipe {
  id: string
  /** ①②③ 这样的序号，纯展示 */
  no: string
  title: string
  /** 什么场景该用它 */
  scenario: string
  /** 模块组合链，展示成 chips */
  chain: string[]
  steps: RecipeStep[]
  /** 为什么不是另一种拼法 */
  tradeoff: string
  /** 会踩的坑。至少一条——只写 happy path 的方案等于没写 */
  pitfalls: string[]
  /** 相关能力 id，可点回能力面板。契约测试校验真实存在 */
  features: string[]
  /**
   * 对应的教程章节（相对 `sdk/docs/tutorial/`），如 `13-surfaces.md`。
   *
   * 为什么要有：教程讲「为什么」，方案讲「怎么点通」，两边不互相替代。
   * 页面据此显示「对应教程第 N 节」，缺了这条，用户点完面板不知道该去读哪一章。
   * 契约测试校验文件真实存在，改章节文件名会先在这里报错。
   */
  tutorial?: string
  /**
   * 还涉及哪些章节。一个方案常常横跨多章（叠加层尤其是），只给一个链接会让人
   * 以为「读完这一章就够了」。契约测试同样校验这些文件真实存在。
   */
  tutorials?: string[]
  /**
   * 叠加型：不是并列的又一条路，而是能叠到任意方案之上。
   *
   * 这个 SDK 最容易被误解的一点就是「横切能力是叠加的，不是并列的」——
   * 把它排成和其他方案一样的卡片，等于把误解写进页面。
   */
  overlay?: boolean
}
