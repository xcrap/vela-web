import React from "react"
import { createInertiaApp, Link } from "@inertiajs/react"

function Board({ title, notes, locale, refresh }) {
  return <main>
    <header><i/><b>Vela</b><a href="/">Field notes</a></header>
    <h1>{title}</h1>
    {notes.map(note => <a key={note.id} href={"/notes/" + note.id} className="row">
      <small>#{note.id}</small><span>{note.title}</span><b>↗</b>
    </a>)}
    <footer>
      <Link href={"/board?lang=" + locale} only={["notes"]}>{refresh}</Link>
      <Link href={locale === "pt" ? "/board" : "/board?lang=pt"}>{locale === "pt" ? "English" : "Português"}</Link>
    </footer>
  </main>
}

export default createInertiaApp({ resolve: name => ({ Board })[name] })
