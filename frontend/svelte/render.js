import { readFileSync } from "node:fs"
import { render } from "svelte/server"
import application from "./app.js"

const renderPage = await application
const page = JSON.parse(readFileSync(0, "utf8"))
const result = await renderPage(page, render)
process.stdout.write(result.body)
