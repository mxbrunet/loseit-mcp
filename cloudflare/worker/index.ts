/**
 * Cloudflare Worker fronting the loseit-mcp container.
 *
 * The container runs the unmodified production image: uvicorn serving the
 * multi-tenant streamable-HTTP app on port 8000. This Worker has three jobs:
 * start that container, rewrite the three headers the app expects from a
 * reverse proxy, and pass everything else through untouched — plus one small
 * service of its own, the durable session store under `/_store/`, which keeps
 * the container's Lose It session tokens alive across its sleeps.
 */
import { Container } from "@cloudflare/containers";
import { env } from "cloudflare:workers";

/** Path prefix the container's session store client talks to. */
const STORE_PREFIX = "/_store/";

/** Cache keys are the app's HMAC-SHA256 hex digests; nothing else is a key. */
const STORE_KEY = /^[0-9a-f]{64}$/;

/** Storage keys are namespaced so they can never collide with anything else
 *  the Durable Object keeps. */
const STORE_NS = "session:";

/** A sealed session is a few hundred bytes. Anything larger is not ours. */
const STORE_MAX_VALUE_BYTES = 16 * 1024;

/** Mirrors the app's own cap, so a flood of distinct credentials cannot grow
 *  the Durable Object's storage without limit either. */
const STORE_MAX_ENTRIES = 1000;

interface StoreEntry {
  /** Base64 of an AES-GCM blob only the account's password can open. */
  value: string;
  /** Unix seconds; the entry is dead after this and is pruned on sight. */
  expires_at: number;
}

export class LoseItContainer extends Container<Env> {
  // Matches PORT in the Dockerfile, which the CMD passes to `serve --port`.
  defaultPort = 8000;
  requiredPorts = [8000];

  // Long enough that a conversation's worth of tool calls stays warm, short
  // enough that an idle instance stops billing. A cold start is 2-3s. Session
  // tokens survive the sleep through the store below, so waking up does not
  // cost a login against Lose It.
  sleepAfter = "10m";

  // The whole point of the service is reaching loseit.com.
  enableInternet = true;

  envVars = {
    // Credentials arrive per-request, so the process itself holds none.
    LOSEIT_MULTI_TENANT: "1",

    // Enables credential URLs and POST /enroll.
    LOSEIT_ENROLLMENT: "1",

    // Seals and opens /u/<sealed>/mcp URLs. Rotating it invalidates every URL
    // ever issued, which is the only revocation mechanism there is.
    LOSEIT_URL_SECRET: env.LOSEIT_URL_SECRET,

    // Restricts enrollment to holders of this value, sent as x-enroll-secret.
    // Without it, anyone who finds the hostname can mint a URL on this
    // container's billed compute.
    LOSEIT_ENROLL_SECRET: env.LOSEIT_ENROLL_SECRET,

    // Required. The MCP transport's DNS-rebinding protection matches the Host
    // header against this list and answers 421 to anything else; the default
    // is localhost-only, which would reject every proxied request.
    LOSEIT_ALLOWED_HOSTS: env.LOSEIT_HOSTNAME,

    // Only names a place to re-enroll in the "URL no longer valid" message.
    LOSEIT_PUBLIC_URL: `https://${env.LOSEIT_HOSTNAME}`,

    // We write exactly one X-Forwarded-For hop below, so the throttle should
    // trust exactly one.
    LOSEIT_TRUSTED_PROXIES: "1",

    // Durable sessions. The container's token cache keys and seals entries
    // with LOSEIT_CACHE_SECRET, so it must be pinned — a per-process random
    // value would write blobs nothing could ever read back — and writes them
    // through to this Durable Object's storage via /_store/ on our own
    // hostname, authenticated with LOSEIT_STORE_SECRET. The container has no
    // private channel back to the Worker, so the loop goes through the edge.
    // The app refuses to start with half of this, so it is all-or-nothing:
    // without the secrets (wrangler dev) the store is simply off.
    ...(env.LOSEIT_STORE_SECRET && env.LOSEIT_CACHE_SECRET
      ? {
          LOSEIT_CACHE_SECRET: env.LOSEIT_CACHE_SECRET,
          LOSEIT_SESSION_STORE_URL: `https://${env.LOSEIT_HOSTNAME}${STORE_PREFIX.slice(0, -1)}`,
          LOSEIT_SESSION_STORE_SECRET: env.LOSEIT_STORE_SECRET,
        }
      : {}),
  };

  // ── Session store ────────────────────────────────────────────────────────
  // Called over RPC from the Worker's fetch handler. These touch storage only,
  // never the container, so a store call does not wake a sleeping container
  // (nor could one arrive while it sleeps — the container is the only caller).

  async storeGet(key: string): Promise<StoreEntry | null> {
    const entry = await this.ctx.storage.get<StoreEntry>(STORE_NS + key);
    if (!entry) return null;
    if (entry.expires_at <= Date.now() / 1000) {
      await this.ctx.storage.delete(STORE_NS + key);
      return null;
    }
    return entry;
  }

  async storePut(key: string, entry: StoreEntry): Promise<void> {
    const all = await this.ctx.storage.list<StoreEntry>({ prefix: STORE_NS });
    const now = Date.now() / 1000;
    const dead = [...all].filter(([, v]) => v.expires_at <= now).map(([k]) => k);
    if (dead.length) await this.ctx.storage.delete(dead);
    // Still over the cap after pruning: drop the soonest to expire, which is
    // also the least valuable to keep.
    const live = [...all].filter(([k]) => !dead.includes(k) && k !== STORE_NS + key);
    if (live.length >= STORE_MAX_ENTRIES) {
      live.sort(([, a], [, b]) => a.expires_at - b.expires_at);
      await this.ctx.storage.delete(live.slice(0, live.length - STORE_MAX_ENTRIES + 1).map(([k]) => k));
    }
    await this.ctx.storage.put(STORE_NS + key, entry);
  }

  async storeDelete(key: string): Promise<void> {
    await this.ctx.storage.delete(STORE_NS + key);
  }
}

/** Constant-time string comparison, so the bearer check leaks nothing. */
function secretsMatch(presented: string, expected: string): boolean {
  const a = new TextEncoder().encode(presented);
  const b = new TextEncoder().encode(expected);
  if (a.byteLength !== b.byteLength) return false;
  return crypto.subtle.timingSafeEqual(a, b);
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store" },
  });
}

/**
 * The session store API. Three verbs on one key, bearer-authenticated.
 *
 * Handled here, in the Worker, rather than in the container: the whole point
 * is to hold state the container loses when it sleeps. It never starts the
 * container and never proxies to it.
 */
async function handleStore(request: Request, env: Cloudflare.Env, url: URL): Promise<Response> {
  if (!env.LOSEIT_STORE_SECRET) {
    return json(404, { error: "session store not configured" });
  }
  const auth = request.headers.get("Authorization") ?? "";
  const presented = auth.startsWith("Bearer ") ? auth.slice("Bearer ".length) : "";
  if (!presented || !secretsMatch(presented, env.LOSEIT_STORE_SECRET)) {
    return json(401, { error: "unauthorized" });
  }

  const key = url.pathname.slice(STORE_PREFIX.length);
  if (!STORE_KEY.test(key)) {
    return json(400, { error: "bad key" });
  }

  const store = env.LOSEIT.getByName("singleton");
  switch (request.method) {
    case "GET": {
      const entry = await store.storeGet(key);
      return entry ? json(200, entry) : json(404, { error: "not found" });
    }
    case "PUT": {
      const length = Number(request.headers.get("content-length") ?? "0");
      if (!length || length > STORE_MAX_VALUE_BYTES) {
        return json(413, { error: "bad size" });
      }
      let body: unknown;
      try {
        body = await request.json();
      } catch {
        return json(400, { error: "bad json" });
      }
      const entry = body as Partial<StoreEntry>;
      if (
        typeof entry.value !== "string" ||
        entry.value.length > STORE_MAX_VALUE_BYTES ||
        typeof entry.expires_at !== "number" ||
        !Number.isFinite(entry.expires_at)
      ) {
        return json(400, { error: "bad entry" });
      }
      await store.storePut(key, { value: entry.value, expires_at: entry.expires_at });
      return new Response(null, { status: 204 });
    }
    case "DELETE": {
      await store.storeDelete(key);
      return new Response(null, { status: 204 });
    }
    default:
      return json(405, { error: "method not allowed" });
  }
}

export default {
  async fetch(request: Request, env: Cloudflare.Env): Promise<Response> {
    const url = new URL(request.url);

    if (url.pathname.startsWith(STORE_PREFIX)) {
      return handleStore(request, env, url);
    }

    const headers = new Headers(request.headers);

    // The throttle reads X-Forwarded-For and nothing else — CF-Connecting-IP
    // is invisible to it. Overwrite rather than append: an appended value
    // would let a caller prepend hops and pick their own rate-limit bucket.
    // With no CF-Connecting-IP (wrangler dev), drop the header entirely so the
    // throttle falls back to the peer address instead of trusting the caller.
    const clientIp = request.headers.get("CF-Connecting-IP");
    if (clientIp) {
      headers.set("X-Forwarded-For", clientIp);
    } else {
      headers.delete("X-Forwarded-For");
    }

    // Enrollment builds the URL it hands back from these, and the hop to the
    // container is plain HTTP — without them it would mint http:// URLs.
    headers.set("X-Forwarded-Proto", url.protocol === "http:" ? "http" : "https");
    headers.set("X-Forwarded-Host", url.host);

    // One instance: the session-token cache, the throttle buckets, and the
    // per-credential limits all live in that process's memory, so spreading
    // requests across instances would fragment all three.
    const container = env.LOSEIT.getByName("singleton");
    await container.startAndWaitForPorts();

    // Constructing from `request` carries the method, body, and everything
    // else over, replacing only the headers. Spreading it would not: method
    // and body are prototype getters, not own enumerable properties.
    return container.fetch(new Request(request, { headers }));
  },
} satisfies ExportedHandler<Cloudflare.Env>;
