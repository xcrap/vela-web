<script setup>
import { Link } from "@inertiajs/vue3"
defineProps(["title", "notes", "refresh", "locale"])
</script>

<template>
  <main>
    <header><i/><b>Vela</b><a href="/">Field notes</a></header>
    <h1>{{ title }}</h1>
    <a v-for="note in notes" :key="note.id" :href="'/notes/' + note.id" class="row">
      <small>#{{ note.id }}</small><span>{{ note.title }}</span><b>↗</b>
    </a>
    <footer>
      <Link :href="'/board?lang=' + locale" :only="['notes']">{{ refresh }}</Link>
      <Link :href="locale === 'pt' ? '/board' : '/board?lang=pt'">{{ locale === 'pt' ? 'English' : 'Português' }}</Link>
    </footer>
  </main>
</template>
