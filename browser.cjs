// Test the shipped client adapters against a disposable loopback notebook.
const assert = require("node:assert/strict")
const { chromium } = require("playwright")
const Pusher = require("pusher-js")
const [base, executable] = process.argv.slice(2)
const url = new URL(base)
assert.equal(url.hostname, "127.0.0.1")

async function board() {
  const browser = await chromium.launch({ executablePath: executable || undefined })
  try {
    const page = await browser.newPage({ viewport: { width: 375, height: 720 } })
    page.setDefaultTimeout(7000)
    const errors = []
    page.on("pageerror", error => errors.push(error.message))
    await page.route("**/*", route => route.request().url().startsWith(base) ? route.continue() : route.abort())
    const response = await page.goto(base + "board")
    assert.equal(response.headers()["x-vela-ssr"], "rendered")
    assert.match(await response.text(), /data-server-rendered/)
    const plain = await browser.newPage({ javaScriptEnabled: false })
    await plain.goto(base + "board?lang=pt")
    await plain.getByRole("heading", { name: "Notas de campo" }).waitFor({ timeout: 5000 })
    await plain.close()
    await page.getByText("Português").click()
    await page.getByRole("heading", { name: "Notas de campo" }).waitFor()
    const title = "Pico & <test>"
    const saved = await page.request.post(base + "api/notes", { data: { title } })
    assert.equal(saved.status(), 201)
    const next = page.waitForResponse(r => r.request().headers()["x-inertia-partial-data"] === "notes")
    await page.getByText("Atualizar notas").click()
    assert.ok((await next).ok())
    await page.getByText(title).first().waitFor()
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false)
    await page.getByText("English").click()
    await page.getByRole("heading", { name: "Field notes" }).waitFor()
    assert.deepEqual(errors, [])
  } finally {
    await browser.close()
  }
}

async function channels() {
  const client = new Pusher("web-test", {
    cluster: "local", wsHost: url.hostname, wsPort: Number(url.port), forceTLS: false,
    enabledTransports: ["ws"], disableStats: true,
  })
  let timer
  try {
    const channel = client.subscribe("notes")
    await new Promise((resolve, reject) => {
      timer = setTimeout(() => reject(new Error("Pusher event timed out")), 7000)
      channel.bind("pusher:subscription_succeeded", async () => {
        try {
          const saved = await fetch(base + "api/notes", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ title: "Subscriber" }),
          })
          assert.equal(saved.status, 201)
        } catch (error) { reject(error) }
      })
      channel.bind("note.created", resolve)
      client.connection.bind("error", reject)
    })
  } finally {
    clearTimeout(timer)
    client.disconnect()
  }
}
board().then(channels).catch(error => { console.error(error); process.exitCode = 1 })
