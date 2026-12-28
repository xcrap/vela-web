import { readFileSync } from "node:fs"
import { renderToString } from "react-dom/server"
import application from "./app.jsx"

const renderPage = await application
const page = JSON.parse(readFileSync(0, "utf8"))
const result = await renderPage(page, renderToString)
process.stdout.write(result.body)
