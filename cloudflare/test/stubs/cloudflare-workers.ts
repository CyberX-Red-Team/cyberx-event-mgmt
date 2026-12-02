// Minimal stand-in for the "cloudflare:workers" runtime module in Node tests.
export class DurableObject<Env = unknown> {
  constructor(public ctx: DurableObjectState, public env: Env) {}
}
export class WorkerEntrypoint<Env = unknown> {
  constructor(public ctx: ExecutionContext, public env: Env) {}
}
