// Exercise the generated reference and the running inspector at two widths.
const {chromium} = require("playwright")
const assert = require("node:assert/strict")
const [origin, reference, executablePath] = process.argv.slice(2)

async function run() {
  const browser = await chromium.launch({executablePath: executablePath || undefined})
  try {
    for (const width of [360, 1280]) {
      const page = await browser.newPage({viewport: {width, height: 800}})
      const errors = []
      page.on("pageerror", e => errors.push(e.message))
      page.setDefaultTimeout(5000)
      await page.goto(reference)
      await page.getByRole("searchbox").fill("/api/books")
      await page.getByRole("combobox").selectOption("PATCH")
      assert.equal(await page.getByRole("status").textContent(), "1 operation")
      await page.locator("details:visible summary").click()
      assert.match(await page.locator("details[open] pre").textContent(), /books_update/)
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      await page.goto(origin + "/welcome/Visitor")
      assert.equal(await page.locator("h1").textContent(), "Welcome, Visitor")
      await page.goto(origin + "/__vela")
      await page.getByText("GET /welcome/{name}").first().waitFor()
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      assert(!(await page.locator("body").textContent()).includes("Visitor"))
      assert.deepEqual(errors, [])
      await page.close()
    }
  } finally { await browser.close() }
}
run().catch(error => { console.error(error); process.exitCode = 1 })
