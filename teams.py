"""Install the optional Teams example into a freshly scaffolded starter."""

import json
from pathlib import Path
import shutil

SOURCE = Path(__file__).parent / "teams"

ROUTES = '''    if request.method == "--routes" { teams.dispatch(request) }
    if router.group(request.path, "/teams") || router.group(request.path, "/api/teams") {
        return teams.dispatch(request)
    }
'''


def install(app):
    app = Path(app)
    main = app / "main.vel"
    dispatch = "fn dispatch(request: web.Request) -> web.Response {\n"
    code = main.read_text()
    if code.count(dispatch) != 1 or "import teams\n" in code:
        raise ValueError("Teams requires a fresh web starter")
    files = sorted(source for source in SOURCE.rglob("*") if source.suffix in (".vel", ".sql", ".html"))
    for source in files:
        dest = app / source.relative_to(SOURCE)
        if dest.exists() or dest.is_symlink():
            raise ValueError(f"Team example file already exists: {dest}")
    browser = app / "tests/browser"
    browser.mkdir(parents=True)
    shutil.copyfile(SOURCE / "browser.json", browser / "teams.json")
    for source in files:
        shutil.copyfile(source, app / source.relative_to(SOURCE))
    main.write_text("import teams\n" + code.replace(dispatch, dispatch + ROUTES, 1))
    for name in ("files", "index"):
        page = app / "views" / f"{name}.html"
        page.write_text(page.read_text().replace("</h1>", '</h1>\n<p><a href="/teams">Your teams</a></p>', 1))
    cases = app / "tests.json"
    tests = json.loads(cases.read_text()) + json.loads((SOURCE / "tests.json").read_text())
    cases.write_text(json.dumps(tests, indent=2, ensure_ascii=False) + "\n")
