// Test the compiled app via its disposable loopback listener. The fixture
// supplies declarative actions, never JavaScript, file paths or full URLs.
const assert = require("node:assert/strict")
const fs = require("node:fs")
const [base, executable] = process.argv.slice(2)
const origin = new URL(base)
assert.equal(origin.hostname, "127.0.0.1")
const hits = []

function local(path) {
  assert.equal(typeof path, "string", "expected a local path")
  assert(/^\/(?!\/)/.test(path) && !/[\\\x00-\x1f]/.test(path), "expected a local path")
  const url = new URL(path, origin)
  assert.equal(url.origin, origin.origin, "expected a local path")
  return url.href
}

async function step(page, item) {
  const valid = ["visit", "click", "fill", "value", "status", "path", "visible", "contains"]
  const keys = Object.keys(item)
  assert(keys.length && keys.every(k => valid.includes(k)), "unknown or empty browser check")
  assert(keys.filter(k => ["visit", "click", "fill"].includes(k)).length <= 1, "one action per step")
  assert.equal(keys.includes("fill"), keys.includes("value"), "fill needs a value")
  assert(!keys.includes("status") || keys.includes("visit"), "status needs a visit")
  if ("visit" in item) {
    const reply = await page.goto(local(item.visit))
    assert.equal(reply.status(), item.status ?? 200)
  }
  if ("fill" in item) await page.locator(item.fill).fill(item.value)
  if ("click" in item) await page.locator(item.click).click()
  if ("path" in item) await page.waitForURL(url => url.href === local(item.path))
  if ("visible" in item) await page.locator(item.visible).waitFor({ state: "visible" })
  if ("contains" in item) await page.getByText(item.contains).first().waitFor({ state: "visible" })
}

async function run() {
  let chromium
  try {
    const paths = [process.cwd(), __dirname]
    chromium = require(require.resolve("playwright", { paths })).chromium
  } catch {
    throw new Error("--browser needs Playwright installed in the app or NODE_PATH")
  }
  const steps = JSON.parse(fs.readFileSync(0, "utf8"))
  const browser = await chromium.launch({ executablePath: executable || undefined })
  try {
    const context = await browser.newContext({ viewport: { width: 375, height: 720 }, serviceWorkers: "block" })
    context.setDefaultTimeout(7000)
    await context.route("**/*", route => new URL(route.request().url()).origin === origin.origin
      ? route.continue() : route.abort())
    await context.routeWebSocket("**/*", socket => socket.close())
    context.on("response", reply => {
      const match = reply.headers()["x-vela-test-route"]
      if (match) hits.push(match)
    })
    const page = await context.newPage()
    const errors = []
    page.on("pageerror", e => errors.push(e.message))
    for (const [i, item] of steps.entries()) {
      try {
        await step(page, item)
      } catch (e) {
        throw new Error("step " + (i + 1) + ": " + e.message)
      }
    }
    assert.deepEqual(errors, [], "uncaught page error")
    await context.close()
    process.stdout.write(JSON.stringify(hits))
  } finally {
    await browser.close()
  }
}

run().catch(error => { console.error(error.message); process.exitCode = 1 })
