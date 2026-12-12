#!/usr/bin/env node
// report.py が書いた HTML を Chromium で開き、全面のスクリーンショットと
// 用語ポップオーバーを 1 つ開いた状態のスクリーンショットを撮る。
//
//   node scripts/screenshot.mjs <report.html> <出力先ディレクトリ>
//
// Playwright が無い環境では exit 3 で終わる (証拠は HTML 本体と grep で代える)。
// 外部リソースを読まない HTML なので、file:// で開いても本番と同じ見え方になる。
import { mkdirSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { createRequire } from "node:module";

const [, , htmlPath, outDir] = process.argv;
if (!htmlPath || !outDir) {
  console.error("usage: node screenshot.mjs <report.html> <outDir>");
  process.exit(2);
}

let chromium;
try {
  // グローバル導入の playwright も解決できるよう、作業ディレクトリ基準で require する
  ({ chromium } = createRequire(resolve(process.cwd(), "noop.js"))("playwright"));
} catch {
  console.error("playwright が無い: スクリーンショットは撮らない");
  process.exit(3);
}

mkdirSync(outDir, { recursive: true });
const browser = await chromium.launch(
  process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {},
);
const page = await browser.newPage({ viewport: { width: 1100, height: 900 } });
const errors = [];
page.on("pageerror", (e) => errors.push(String(e)));
page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
await page.goto(pathToFileURL(resolve(htmlPath)).href);
await page.screenshot({ path: `${outDir}/report-full.png`, fullPage: true });

// 用語ポップオーバー (ADR-0024) を利用者と同じくボタンのクリックで開く
const term = page.locator("button.term").first();
let popover = "none";
if ((await term.count()) > 0) {
  const target = await term.getAttribute("popovertarget");
  await term.click();
  const open = await page.locator(`#${target}`).evaluate((el) => el.matches(":popover-open"));
  popover = `${target} open=${open}`;
  await page.screenshot({ path: `${outDir}/report-popover.png` });
}
const summary = {
  title: await page.title(),
  hero: (await page.locator(".hero .lead").first().textContent())?.trim(),
  popover,
  errors,
};
writeFileSync(`${outDir}/report-dom.json`, JSON.stringify(summary, null, 2));
console.log(JSON.stringify(summary));
await browser.close();
