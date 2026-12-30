import { DurableObject } from "cloudflare:workers";

interface Env {
  ONCHAIN_MCP: DurableObjectNamespace<OnchainMcp>;
}

const PORT = 8080;

export class OnchainMcp extends DurableObject<Env> {
  async fetch(request: Request): Promise<Response> {
    const container = this.ctx.container;
    if (!container) {
      return new Response("container binding missing", { status: 500 });
    }
    if (!container.running) {
      container.start({
        enableInternet: true,
        env: {
          ONCHAIN_MCP_NETWORK: "base-sepolia",
          ONCHAIN_MCP_HTTP_PUBLIC: "1",
          ONCHAIN_MCP_HTTP_HOST: "0.0.0.0",
          PORT: String(PORT),
        },
      });
    }
    const port = container.getTcpPort(PORT);
    for (let attempt = 0; attempt < 50; attempt++) {
      try {
        const health = await port.fetch("http://container/health");
        if (health.ok) break;
      } catch {
        await scheduler.wait(200);
      }
    }
    const url = new URL(request.url);
    url.protocol = "http:";
    url.host = "container";
    return port.fetch(new Request(url, request));
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    return env.ONCHAIN_MCP.getByName("singleton").fetch(request);
  },
};
