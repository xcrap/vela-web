"""Generate one optional Inertia client. Installing JavaScript packages is explicit."""

import json
from pathlib import Path
import shutil

CLIENTS = {
    "react": {"@inertiajs/react": "3.12.0", "react": "19.3.1", "react-dom": "19.3.1"},
    "vue": {"@inertiajs/vue3": "3.12.0", "vue": "3.5.48", "@vitejs/plugin-vue": "6.1.2"},
    "svelte": {"@inertiajs/svelte": "3.12.0", "svelte": "5.63.0", "@sveltejs/vite-plugin-svelte": "7.4.0"},
}


def install(app, client):
    shutil.copytree(Path(__file__).parent / "frontend" / client, app / "resources")
    shutil.copyfile(Path(__file__).parent / "frontend/live-props.mjs", app / "resources/live-props.mjs")
    package = {"private": True, "type": "module", "scripts": {"build": "vite build",
                   "build:ssr": "vite build && vite build --ssr resources/render.js"},
               "devDependencies": {"vite": "8.4.6", **CLIENTS[client]}}
    (app / "package.json").write_text(json.dumps(package, indent=2) + "\n")
    imports, plugin = {
        "react": ("", ""),
        "vue": ('import vue from "@vitejs/plugin-vue"\n', "vue()"),
        "svelte": ('import { svelte } from "@sveltejs/vite-plugin-svelte"\n', "svelte()"),
    }[client]
    entry = "app.jsx" if client == "react" else "app.js"
    config = '''export default ({ isSsrBuild }) => ({
  publicDir: false,
  plugins: [%s],
  ssr: { noExternal: true },
  build: {
    outDir: isSsrBuild ? "ssr" : "public/assets",
    rolldownOptions: {
      input: isSsrBuild ? "resources/render.js" : "resources/%s",
      output: { entryFileNames: isSsrBuild ? "render.mjs" : "app.js" }
    }
  }
})
'''
    (app / "vite.config.js").write_text(imports + config % (plugin, entry))
    with (app / ".gitignore").open("a") as file:
        file.write("/node_modules/\n/public/assets/\n/ssr/\n")
    print(f"Run npm install and npm run build in {app}, then visit /board")
