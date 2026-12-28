<script>
  import { Link } from "@inertiajs/svelte"
  let { title, notes, locale, refresh } = $props()
</script>

<main>
  <header><i></i><b>Vela</b><a href="/">Field notes</a></header>
  <h1>{title}</h1>
  {#each notes as note (note.id)}
    <a href={"/notes/" + note.id} class="row">
      <small>#{note.id}</small><span>{note.title}</span><b>↗</b>
    </a>
  {/each}
  <footer>
    <Link href={"/board?lang=" + locale} only={["notes"]}>{refresh}</Link>
    <Link href={locale === "pt" ? "/board" : "/board?lang=pt"}>{locale === "pt" ? "English" : "Português"}</Link>
  </footer>
</main>
