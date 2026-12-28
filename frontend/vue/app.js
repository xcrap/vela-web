import { createInertiaApp } from "@inertiajs/vue3"
import Board from "./Board.vue"

export default createInertiaApp({ resolve: name => ({ Board })[name] })
