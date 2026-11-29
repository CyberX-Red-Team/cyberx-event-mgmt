// Typecheck-only declaration for "cloudflare:workers" (the real module exists only in workerd).
export declare class DurableObject<Env = unknown> {
  ctx: DurableObjectState;
  env: Env;
  constructor(ctx: DurableObjectState, env: Env);
}
