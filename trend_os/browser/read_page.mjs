// Opens one public page in a plain headless browser and prints what any logged-out visitor sees.
// No stealth, no spoofed fingerprint or user agent, no proxy, no cookies, no login. It reads and clicks nothing.
import { createRequire } from "node:module";

const require = createRequire(process.env.PLAYWRIGHT_DIR + "/");
const { chromium } = require("playwright");

const url = process.argv[2];
if (!/^https:\/\/[^\s]+$/.test(url || "")) {
  console.error("needs one https url");
  process.exit(2);
}

const SETTLE_MS = 4000;
const NAV_TIMEOUT_MS = 40000;
const MAX_TEXT = 12000;
const MAX_LINKS = 200;

const browser = await chromium.launch({ headless: true });
try {
  const context = await browser.newContext();
  const page = await context.newPage();
  const response = await page.goto(url, { waitUntil: "domcontentloaded", timeout: NAV_TIMEOUT_MS });
  await page.waitForTimeout(SETTLE_MS);
  const seen = await page.evaluate(([maxText, maxLinks]) => {
    const meta = {};
    for (const el of document.querySelectorAll('meta[property^="og:"], meta[name="description"]')) {
      meta[el.getAttribute("property") || el.getAttribute("name")] = el.getAttribute("content") || "";
    }
    const jsonLd = [...document.querySelectorAll('script[type="application/ld+json"]')].map((s) => s.textContent);
    const links = [...new Set([...document.querySelectorAll("a[href]")].map((a) => a.href))].slice(0, maxLinks);
    return { title: document.title, meta, jsonLd, links, text: (document.body?.innerText || "").slice(0, maxText) };
  }, [MAX_TEXT, MAX_LINKS]);
  console.log(JSON.stringify({ status: response ? response.status() : 0, final_url: page.url(), ...seen }));
} finally {
  await browser.close();
}
