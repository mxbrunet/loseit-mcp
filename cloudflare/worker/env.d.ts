/**
 * Secrets are set with `wrangler secret put` and deliberately never appear in
 * wrangler.jsonc, so `wrangler types` cannot see them. Declaring them here
 * merges with the generated `Cloudflare.Env`, which is what the `env` import
 * from "cloudflare:workers" resolves to.
 */
declare namespace Cloudflare {
  interface Env {
    /** Seals and opens /u/<sealed>/mcp credential URLs. */
    LOSEIT_URL_SECRET: string;
    /** Required as x-enroll-secret on POST /enroll. */
    LOSEIT_ENROLL_SECRET: string;
    /**
     * Bearer token for the /_store/ session store. Together with
     * LOSEIT_CACHE_SECRET it turns durable sessions on; absent (wrangler dev)
     * the store is off, so the code checks for it at runtime despite the type.
     */
    LOSEIT_STORE_SECRET: string;
    /** Keys and seals stored sessions. Pinned, so entries survive restarts. */
    LOSEIT_CACHE_SECRET: string;
  }
}
