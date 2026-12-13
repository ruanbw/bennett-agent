#!/usr/bin/env node
/**
 * 用真实浏览器跑一遍真实链路，并把这一遍录下来。
 *
 * 为什么不用「截几张图再拼」：README 上写「模型能自己跑代码」，最容易被怀疑的
 * 就是这句话。录屏里工具卡片展开后能看到 `/home/sandbox/workspace/*.py`、
 * 真实退出码、每一步的耗时——这些是拼不出来的。
 *
 * 三个刻意的选择：
 *
 * 1. **用系统装好的 Chrome**（`channel: 'chrome'`），不下载 Playwright 自带的
 *    Chromium：只为了录一段视频多 150MB 依赖不值。代价是需要本机装了 Chrome。
 * 2. **录的是页面，不是屏幕**：Playwright 的 `recordVideo` 只拍 viewport，
 *    不会被通知弹窗、鼠标轨迹、桌面壁纸污染，也不用申请 macOS 录屏权限。
 * 3. **静音**：录屏没有音轨（也没有人声脚本），README 里的 GIF/MP4 都是无声的；
 *    信息全部由画面承载。
 *
 * 关于分辨率：`recordVideo.size` 只能**缩放** viewport 画面，放大到 1920 也不会长出
 * 细节。所以要真正的 1080p，就得让 viewport 本身就是 1920×1080（默认值，
 * 用 `--width/--height` 可改），DPR 保持 1——DPR 只影响渲染精度，不影响录像尺寸。
 *
 * 坑（踩过）：`channel: 'chrome'` + `headless: true` 时，screencast 只拍到约
 * 810px 高，剩下 90px 被填成灰块——新 headless 的窗口仍带着一层不绘制的工具栏。
 * 所以默认**有头**录制（会弹出一个 Chrome 窗口，看得见它在打字），
 * `--headless` 只在真的没有显示器时才用，且要接受底部灰边。
 *
 * 输出：
 *   <out>/raw.webm        原始录屏（VP8，25fps，无音轨）
 *   <out>/timeline.json   各阶段的时间轴，给 make-video.py 剪掉等待用
 *
 * 用法见同目录 README.md。
 */

import path from 'node:path';
import process from 'node:process';
import { mkdir, writeFile, rename, copyFile } from 'node:fs/promises';

/**
 * 解析 Playwright：优先用本目录 `npm install` 装的那份，其次用环境变量指定的
 * 模块目录（适合「我已经全局装过，不想再装一份」）。
 */
async function loadPlaywright() {
  const candidates = [
    'playwright',
    process.env.PLAYWRIGHT_MODULE_DIR
      ? path.join(process.env.PLAYWRIGHT_MODULE_DIR, 'index.mjs')
      : null,
  ].filter(Boolean);
  for (const candidate of candidates) {
    try {
      return await import(candidate);
    } catch {
      /* 试下一个 */
    }
  }
  throw new Error(
    '找不到 playwright。在 scripts/demo/ 下跑 `npm install`，或设 PLAYWRIGHT_MODULE_DIR ' +
      '指向已装好的 playwright 目录（例如 npx 缓存）。',
  );
}

function parseArgs(argv) {
  const args = {
    baseUrl: 'http://localhost:5173',
    email: process.env.DEMO_EMAIL,
    password: process.env.DEMO_PASSWORD,
    out: 'docs/public/demo',
    prompt:
      '这周一到周五每天的部署次数是 12、9、15、7、11。' +
      '请真的在你那台机器上跑一遍：算出平均值、中位数、标准差，' +
      '并用 5 行等宽文本画一张按天的柱状图：每行是星期缩写、竖线、若干个 # 和次数，' +
      '一个 # 代表 1 次部署，不要额外图例。',
    followUp:
      '刚才那份脚本还在吗？在你的工作区里执行 ls -lh 看一眼，' +
      '再跑 python3 --version，把两条命令的原始输出贴给我。',
    state: '',
    headless: false,
    width: 1920,
    height: 1080,
    typingDelay: 60,
  };
  for (let i = 2; i < argv.length; i += 1) {
    const key = argv[i];
    const value = argv[i + 1];
    const take = () => {
      i += 1;
      return value;
    };
    switch (key) {
      case '--base-url': args.baseUrl = take(); break;
      case '--email': args.email = take(); break;
      case '--password': args.password = take(); break;
      case '--out': args.out = take(); break;
      case '--prompt': args.prompt = take(); break;
      case '--follow-up': args.followUp = take(); break;
      case '--state': args.state = take(); break;
      case '--width': args.width = Number(take()); break;
      case '--height': args.height = Number(take()); break;
      case '--typing-delay': args.typingDelay = Number(take()); break;
      case '--headless': args.headless = true; break;
      case '--help':
        console.log(
          'usage: node record.mjs [--base-url URL] [--email E] [--password P]\n' +
            '                       [--out DIR] [--prompt TEXT] [--follow-up TEXT]\n' +
            '                       [--width 1920] [--height 1080] [--typing-delay 45]\n' +
            '                       [--state FILE] [--headless]',
        );
        process.exit(0);
        break;
      default:
        throw new Error(`未知参数：${key}`);
    }
  }
  args.viewport = { width: args.width, height: args.height };
  return args;
}

const sleep = (page, ms) => page.waitForTimeout(ms);

/**
 * 时间轴：每个 span 是 `[name, 开始时刻]`。取 span 的结束时刻 = 下一个 span 的开始
 * （最后一个用 total）。剪辑脚本据此决定「哪一段加速、哪一段保留 1×」。
 */
function createTimeline() {
  const t0 = Date.now();
  const marks = [{ name: 'blank', at: 0 }];
  return {
    mark(name) {
      marks.push({ name, at: Date.now() - t0 });
    },
    finish() {
      // 结束时刻必须是**脚本动作结束那一刻**，不是写文件那一刻：
      // 关 context 时 Playwright 还要把 webm 从内存里收尾，那几秒会被算进片子里，
      // 剪辑时就会多出一段「画面不动」的尾巴。
      return { startedAt: new Date(t0).toISOString(), marks };
    },
  };
}

/**
 * 等首屏稳定：登录表单和输入框只会出现其中一个。
 *
 * 不能写成「有登录框就登录，否则等输入框」——探测登录态的请求回来之前两者都没有，
 * 那一瞬间的 `count()===0` 会让脚本误以为「已登录」，然后在登录页上等输入框等到超时。
 */
async function waitForFirstScreen(page) {
  await page.waitForFunction(
    () =>
      document.querySelector('textarea[aria-label="输入消息"]') !== null ||
      document.querySelector('form input') !== null,
    undefined,
    { timeout: 30_000 },
  );
}

async function login(page, args) {
  await page.getByLabel('邮箱').fill(args.email);
  await page.getByLabel('密码', { exact: true }).fill(args.password);
  await page.getByRole('button', { name: '登录' }).click();
  await page.getByLabel('输入消息').waitFor({ state: 'visible', timeout: 30_000 });
}

/** 等助手这一轮结束：停止按钮消失 + 正文连续 3 秒没再变长。 */
async function waitForTurnEnd(page, { timeoutMs = 300_000 } = {}) {
  const started = Date.now();
  const composer = page.getByLabel('输入消息');
  let lastText = '';
  let stableSince = Date.now();
  while (Date.now() - started < timeoutMs) {
    await page.waitForTimeout(500);
    const stopVisible = (await page.getByLabel('停止生成').count()) > 0;
    const text = await page.evaluate(() => document.body.innerText);
    if (text !== lastText) {
      lastText = text;
      stableSince = Date.now();
    }
    if (!stopVisible && Date.now() - stableSince > 3000) {
      await composer.waitFor({ state: 'visible' });
      return;
    }
  }
  throw new Error('等这一轮结束超时');
}

/**
 * 过程组（「思考 + 工具调用」折叠块）计数。按钮 aria-label 形如
 * `展开过程：执行了命令` / `收起过程：…`。
 *
 * 不能匹配「我的电脑」：右上角的沙箱状态指示器 aria-label 也带这三个字，
 * 它从页面加载起就存在，会把「工具还没跑」误判成「已经在沙箱里操作」。
 */
async function countTraceGroups(page) {
  return page.evaluate(
    () =>
      [...document.querySelectorAll('button[aria-label]')].filter(
        (button) =>
          button.getClientRects().length > 0 &&
          /^(展开过程|收起过程)：/.test(button.getAttribute('aria-label') || ''),
      ).length,
  );
}

async function waitForTraceGroup(page, { minCount = 1, timeoutMs = 90_000 } = {}) {
  await page.waitForFunction(
    (need) =>
      [...document.querySelectorAll('button[aria-label]')].filter(
        (button) =>
          button.getClientRects().length > 0 &&
          /^(展开过程|收起过程)：/.test(button.getAttribute('aria-label') || ''),
      ).length >= need,
    minCount,
    { timeout: timeoutMs },
  );
}

async function isTurnRunning(page) {
  return (await page.getByLabel('停止生成').count()) > 0;
}

/**
 * 处理审批卡：勾「批准一次」→ 提交决定 → 如有高风险二次确认再点「确认执行」。
 *
 * safe_write 工具（sandbox_exec / sandbox_write_file）不看会话权限，必须逐次批准；
 * 不处理的话脚本会把审批卡误当成「这一轮结束了」，后面的过程组也点不开。
 */
async function hasApprovalCard(page) {
  const card = page.getByText('需要你批准才能继续').first();
  return (await card.count()) > 0 && (await card.isVisible());
}

async function approvePending(page) {
  const approveButtons = page.getByRole('button', { name: '批准一次' });
  const count = await approveButtons.count();
  for (let i = 0; i < count; i += 1) {
    await approveButtons.nth(i).click();
  }
  await page.getByRole('button', { name: '提交决定' }).click();
  const confirm = page.getByRole('button', { name: '确认执行' });
  if ((await confirm.count()) > 0) {
    await confirm.click();
  }
}

/** 等审批卡并批准；没有审批就等这一轮自己结束。返回是否出现过审批卡。 */
async function driveThroughApproval(
  page,
  timeline,
  {
    timeoutMs = 180_000,
    approvalMark = 'approval',
    approvedMark = 'approved',
    toolMark = 'tool',
  } = {},
) {
  const deadline = Date.now() + timeoutMs;
  let sawApproval = false;
  let toolMarked = false;
  while (Date.now() < deadline) {
    if (await hasApprovalCard(page)) {
      timeline.mark(approvalMark);
      await sleep(page, 1800);
      await approvePending(page);
      sawApproval = true;
      timeline.mark(approvedMark);
      if (!toolMarked) {
        timeline.mark(toolMark);
        toolMarked = true;
      }
      await sleep(page, 900);
      continue;
    }
    if (!(await isTurnRunning(page))) {
      // 审批卡是「本轮结束」之后才渲染的：停止按钮消失和卡片出现之间有 1~2s 空档，
      // 最多再等 6s；立刻返回会把审批卡留在页面上，后续过程组也点不开。
      for (let i = 0; i < 12; i += 1) {
        await sleep(page, 500);
        if (await hasApprovalCard(page)) break;
      }
      if (await hasApprovalCard(page)) continue;
      return sawApproval;
    }
    await sleep(page, 500);
  }
  throw new Error('等审批卡或这一轮结束超时');
}

/** 当前页面上「我的电脑」过程组有几个——第二轮要等**新增**的那一个，不是旧的。 */
/**
 * 点开上下文占用弹层：这一屏交代「每轮都有 token 预算、超了会压缩」，
 * 而入口只是输入框下方一个几像素的百分比。
 */
async function showContextUsage(page) {
  const trigger = page.locator('button[aria-label^="上下文用量"]').first();
  if ((await trigger.count()) === 0) return false;
  await trigger.click();
  await page.waitForTimeout(600);
  return true;
}

/**
 * 打开「我的电脑」面板：展开会让轮询从 120s 切到 20s，并立刻补一次请求，
 * 右上角状态才会从「还没有启动」变成「已就绪」——否则录屏里会出现
 * 「明明已经跑完代码，状态还写着没启动」的矛盾画面。
 */
async function showSandboxPanel(page) {
  const trigger = page.locator('button[aria-label*="查看我的电脑"]').first();
  if ((await trigger.count()) === 0) return false;
  await trigger.click();
  await page.waitForTimeout(2600);
  return true;
}

/**
 * 打开模型选择器停一下：这一屏要交代的是「模型可以换、思考等级可以调」，
 * 而入口只有一个几像素高的下拉箭头，不点开就看不见。
 */
async function showModelPicker(page) {
  // 触发器的 aria-label 形如 `Deepseek-V4.1-Flash，low`（模型名 + 思考等级）。
  const trigger = page
    .locator('button[aria-label*="，low"], button[aria-label*="，high"], button[aria-label*="，medium"]')
    .first();
  if ((await trigger.count()) === 0) return false;
  await trigger.click();
  await page.waitForTimeout(700);
  return true;
}

/** 点开过程组（`展开过程：…`），把脚本路径、退出码、每步耗时露出来。 */
async function expandTrace(page) {
  const toggle = page.getByRole('button', { name: /^展开过程/ }).last();
  if ((await toggle.count()) === 0) return false;
  await toggle.click();
  await page.getByRole('button', { name: /^收起过程/ }).last().waitFor({ state: 'visible' });
  return true;
}

async function sendPrompt(page, text, { typingDelay }) {
  const composer = page.getByLabel('输入消息');
  await composer.waitFor({ state: 'visible' });
  await composer.click();
  await composer.pressSequentially(text, { delay: typingDelay });
  return composer;
}

async function main() {
  const args = parseArgs(process.argv);
  if (!args.email || !args.password) {
    throw new Error('缺少账号：用 --email/--password 或环境变量 DEMO_EMAIL/DEMO_PASSWORD');
  }
  const outDir = path.resolve(args.out);
  await mkdir(outDir, { recursive: true });

  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ channel: 'chrome', headless: args.headless });
  const context = await browser.newContext({
    viewport: args.viewport,
    deviceScaleFactor: 1,
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    // 时间轴从 context 创建开始量：录屏的第一帧也差不多在这一刻
    recordVideo: { dir: path.join(outDir, '.raw'), size: args.viewport },
    ...(args.state ? { storageState: args.state } : {}),
  });

  const timeline = createTimeline();
  const page = await context.newPage();
  page.setDefaultTimeout(60_000);

  try {
    await page.goto(args.baseUrl, { waitUntil: 'domcontentloaded' });
    await waitForFirstScreen(page);
    if (await page.getByLabel('邮箱').count()) {
      await login(page, args);
    }
    await page.getByLabel('输入消息').waitFor({ state: 'visible' });
    // 就绪之后的停留才开始「属于演示」：之前那段是加载与登录，剪辑时整段剪掉
    timeline.mark('ready');

    // 空态建议条会自己淡入，再等一拍让首帧稳定
    await sleep(page, 3000);
    timeline.mark('models');
    await showModelPicker(page);
    await sleep(page, 3600);
    await page.keyboard.press('Escape');
    await sleep(page, 900);

    timeline.mark('typing');

    let composer = await sendPrompt(page, args.prompt, args);
    const traceBefore = await countTraceGroups(page);
    await sleep(page, 900);
    timeline.mark('submitted');
    await composer.press('Enter');

    // safe_write 工具会先弹审批卡：把「停下来问你」这一段也录进去
    const sawApproval = await driveThroughApproval(page, timeline);
    if (!sawApproval) {
      // 没有审批：等过程组出现再开始「执行」这一段
      await waitForTraceGroup(page, { minCount: traceBefore + 1, timeoutMs: 60_000 }).catch(() => {});
      timeline.mark('tool');
    }
    await sleep(page, 900);

    await waitForTurnEnd(page);
    timeline.mark('answered');
    await sleep(page, 1800);

    // 先打开「我的电脑」面板触发一次状态刷新，再拍过程组；否则右上角会一直停在
    // 「还没有启动」（收起态轮询是 120s，一轮演示根本等不到）。
    timeline.mark('sandbox');
    await showSandboxPanel(page);
    await sleep(page, 1200);
    await page.keyboard.press('Escape');
    await sleep(page, 700);

    // 展开过程组：这是「真的跑了」最硬的证据（脚本路径、退出码、每步耗时）
    await expandTrace(page);
    await sleep(page, 1200);
    timeline.mark('expanded');
    await sleep(page, 2800);

    // 上下文预算：点开那个百分比，看得到这一轮用了多少、窗口多大、压缩阈值在哪
    timeline.mark('usage');
    await showContextUsage(page);
    await sleep(page, 3600);
    await page.keyboard.press('Escape');
    await sleep(page, 800);

    // 第二轮：让画面交代「工作区是多轮持久的」，同时把片子拉到 1 分钟以上
    timeline.mark('typing2');
    composer = await sendPrompt(page, args.followUp, args);
    await sleep(page, 900);
    timeline.mark('submitted2');
    const before = await countTraceGroups(page);
    await composer.press('Enter');

    // 第二轮同样可能再要一次审批（safe_write 不看会话权限）；处理好再判断有没有新过程组。
    const hadApproval2 = await driveThroughApproval(page, timeline, {
      approvalMark: 'approval2',
      approvedMark: 'approved2',
      toolMark: 'tool2',
    });
    if (!hadApproval2) {
      // 没有审批：按**新增**的过程组判断这一轮有没有调工具。
      // `tool2` 是有画面变化的阶段（可以慢），`wait2` 是同屏不动的长思考（必须加速）。
      const after = await countTraceGroups(page);
      timeline.mark(after > before ? 'tool2' : 'wait2');
    }

    await waitForTurnEnd(page);
    timeline.mark('answered2');
    await sleep(page, 4800);
    timeline.mark('end');
  } finally {
    const video = page.video();
    await context.close(); // 关 context 才会把 webm 落盘
    await browser.close();

    if (video) {
      const raw = await video.path();
      await rename(raw, path.join(outDir, 'raw.webm')).catch(async () => {
        await copyFile(raw, path.join(outDir, 'raw.webm'));
      });
    }
    const result = timeline.finish();
    await writeFile(
      path.join(outDir, 'timeline.json'),
      `${JSON.stringify(
        { ...result, viewport: args.viewport, prompt: args.prompt, followUp: args.followUp },
        null,
        2,
      )}\n`,
      'utf8',
    );
    console.log(`录制完成 → ${outDir}/raw.webm`);
    for (const mark of result.marks) console.log(`  ${(mark.at / 1000).toFixed(1)}s ${mark.name}`);
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
