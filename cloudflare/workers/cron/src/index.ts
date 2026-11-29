// Worker entry module. It must export ONLY the default handler (and Durable
// Object classes): workerd treats every named export of the main module as an
// entrypoint and refuses to start if one is a constant or helper. Logic and
// test-visible helpers live in ./handler.
import { log } from "../../../packages/shared/src";
import { runDue, type Env } from "./handler";

export { JobLock } from "./lock";

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(runDue(new Date(controller.scheduledTime), env).then((r) => {
      if (Object.keys(r).length) log("info", "cron tick", { at: new Date(controller.scheduledTime).toISOString(), results: r });
    }));
  },
} satisfies ExportedHandler<Env>;
