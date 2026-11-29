// Worker entry module. It must export ONLY the default handler (and Durable
// Object classes): workerd treats every named export of the main module as an
// entrypoint and refuses to start if one is a constant or helper. Logic and
// test-visible helpers live in ./handler.
import { handle, type Env } from "./handler";

export default {
  fetch: (request, env) => handle(request, env),
} satisfies ExportedHandler<Env>;
