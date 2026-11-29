// Minimal stand-in for the "cloudflare:workers" runtime module in Node tests.
export class DurableObject<Env = unknown> {
  constructor(public ctx: DurableObjectState, public env: Env) {}
}
