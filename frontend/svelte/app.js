import { createInertiaApp } from "@inertiajs/svelte"
import * as Board from "./Board.svelte"

export default createInertiaApp({ resolve: name => ({ Board })[name] })
