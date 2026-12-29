import { timingSafeEqual } from "node:crypto";
import { constants, openSync, readFileSync, fstatSync, closeSync } from "node:fs";
import { createServer, request as requestLocal } from "node:http";
import { createInterface } from "node:readline";
import { pipeline, Readable } from "node:stream";
import { buffer } from "node:stream/consumers";
import { createGzip } from "node:zlib";
import {
  expandRpc, internalMcpPath, isPrototypeContent, isStudioApi, isStudioAsset,
  maxPackedRpcBytes, maxSingleRpcBytes, packedRpcType, singleRpcType, spacedRpcType, siteMcpPath,
} from "./worker.mjs";

let secret = process.env.VKS_SITES_GATEWAY_TOKEN;
if (!secret) {
  const input = createInterface({ input: process.stdin, terminal: false });
  const { value: line } = await input[Symbol.asyncIterator]().next();
  input.close();
  secret = line?.trim() || "";
}
const token = Buffer.from(secret);
if (token.length < 32) throw new Error("VKS Sites 网关凭据至少需要 32 个字节");

const origins = new Set(
  (process.env.VKS_SITES_ORIGINS || "").split(",").map((origin) => origin.trim()).filter(Boolean),
);
if (origins.size === 0) throw new Error("请在 VKS_SITES_ORIGINS 中登记 Sites 来源");
const studioPort = Number(process.env.VKS_STUDIO_PORT || 5193);
const gatewayPort = Number(process.env.VKS_SITES_GATEWAY_PORT || 5294);
const localOrigin = "http://127.0.0.1:" + studioPort;
const forwarded = ["accept", "content-length", "content-type", "cookie", "idempotency-key", "if-match", "range", "x-csrf-token", "x-document-version", "x-vks-graph-window", "x-vks-model-access"];
const responseHeaders = ["accept-ranges", "cache-control", "content-disposition", "content-length", "content-range", "content-security-policy", "content-type", "referrer-policy", "set-cookie", "x-content-sha256", "x-content-type-options", "x-frame-options", "x-request-id", "x-vks-file-size", "x-vks-instance-id"];
const MAX_CACHED_PROTOTYPE_BYTES = 24 * 1024 * 1024;
const mcpOwnerEmail = process.env.VKS_SITES_MCP_OWNER_EMAIL?.trim().toLowerCase();
const mcpTokenFile = process.env.VKS_SITES_MCP_TOKEN_FILE;
const bearer = /^Bearer [A-Za-z0-9_.-]{16,8192}$/;

function siteMcpAuthorization(request) {
  const supplied = request.headers.authorization;
  if (supplied && bearer.test(supplied)) return supplied;
  const email = request.headers["x-vks-site-mcp-email"]?.toLowerCase();
  if (!mcpTokenFile || !mcpOwnerEmail || email !== mcpOwnerEmail) return undefined;
  const fd = openSync(mcpTokenFile, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = fstatSync(fd);
    if (!stat.isFile() || stat.uid !== process.getuid() || (stat.mode & 0o077) || stat.size > 1024) {
      throw new Error("VKS MCP 凭据文件权限无效");
    }
    const value = "Bearer " + readFileSync(fd, "utf8").trim();
    if (!bearer.test(value)) throw new Error("VKS MCP 凭据格式无效");
    return value;
  } finally {
    closeSync(fd);
  }
}

function fail(response, status, message) {
  response.writeHead(status, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
  response.end(JSON.stringify({ error: { message } }));
}

// Avoid queuing parallel requests behind a buffered response. Small, oversized
// or concurrent replies still stream through the ordinary gzip path.
let checkingLayout = false;
async function sendStructured(result, response, headers, size, layout) {
  checkingLayout = true;
  try {
    const raw = await buffer(result);
    if (raw.length !== size || !result.complete) throw new Error("Incomplete Studio response");
    if (response.destroyed) return;
    const envelope = JSON.parse(raw.toString("utf8"));
    let body = raw;
    const resultBody = envelope?.result;
    if (envelope?.jsonrpc === "2.0" && resultBody?.isError === false &&
        resultBody.structuredContent && typeof resultBody.structuredContent === "object" &&
        Array.isArray(resultBody.content) && resultBody.content.length === 1 && resultBody.content[0]?.type === "text" &&
        typeof resultBody.content[0].text === "string") {
      // A length mismatch just selects the candidate. Only exact bytes qualify.
      const spaced = layout === "structured-v2" &&
        resultBody.content[0].text.length !== JSON.stringify(resultBody.structuredContent).length;
      const type = spaced ? spacedRpcType : singleRpcType;
      delete envelope.result.content;
      // Reject changes to number precision, whitespace, text, key order or SDK extensions.
      if (raw.equals(expandRpc(envelope, type))) {
        body = Buffer.from(JSON.stringify(envelope));
        headers["content-type"] = type;
        headers["x-vks-mcp-full-size"] = String(size);
        headers["x-vks-mcp-size"] = String(body.length);
      }
    }
    response.writeHead(200, headers);
    // Large verified graph envelopes contain repeated keys and citations.
    // Spend the extra compression time only on the bounded single-copy path.
    const level = body !== raw && body.length >= 256 * 1024 ? 6 : 3;
    pipeline(Readable.from([body]), createGzip({ level }), response, () => {});
  } catch {
    if (!response.destroyed && !response.headersSent) fail(response, 502, "Studio 返回的内容不完整");
    else response.destroy();
  } finally {
    checkingLayout = false;
  }
}

// An authenticated Worker can distinguish a stalled tunnel from a slow
// graph read. Never forward a probe to Studio or retain any result.
const inFlight = new Set();
createServer((request, response) => {
  const sent = Buffer.from(request.headers["x-vks-sites-gateway"] || "");
  const origin = request.headers["x-vks-sites-origin"];
  if (sent.length !== token.length || !timingSafeEqual(sent, token) || !origins.has(origin)) {
    return fail(response, 403, "Mac 网关鉴权失败");
  }
  let route;
  try {
    if (!request.url.startsWith("/") || request.url.startsWith("//")) throw new Error();
    route = new URL(request.url, localOrigin);
  } catch {
    return fail(response, 400, "请求地址无效");
  }
  const reading = request.method === "GET" || request.method === "HEAD";
  const nonce = request.headers["x-vks-mcp-attempt"];
  const attempt = typeof nonce === "string" && /^[a-f0-9-]{36}$/.test(nonce) ? origin + "/" + nonce : null;
  if (request.method === "HEAD" && route.pathname === siteMcpPath && attempt && inFlight.has(attempt)) {
    response.writeHead(204, { "Cache-Control": "no-store", "X-VKS-MCP-Active": nonce });
    return response.end();
  }
  const api = isStudioApi(route.pathname, request.method);
  const mcp = request.method === "POST" && route.pathname === siteMcpPath;
  if (!mcp && !api && !(reading && isStudioAsset(route.pathname))) {
    return fail(response, 404, "未找到此页面或接口");
  }

  const headers = { Host: new URL(localOrigin).host };
  for (const name of mcp ? ["accept", "content-length", "content-type", "mcp-protocol-version"] : forwarded) {
    if (request.headers[name] != null) headers[name] = request.headers[name];
  }
  if (api) headers["X-VKS-Studio-Proxy"] = "sites";
  if (mcp) {
    try {
      const authorization = siteMcpAuthorization(request);
      if (authorization) headers.Authorization = authorization;
    } catch {
      return fail(response, 503, "Mac 上的 Sites MCP 凭据不可用");
    }
  }
  const prototype = request.method === "GET" && isPrototypeContent(route.pathname);
  if (prototype && request.headers["if-none-match"] != null) {
    headers["if-none-match"] = request.headers["if-none-match"];
  }
  if (!reading) headers.Origin = localOrigin;
  if (!api) delete headers.cookie;
  if (mcp && attempt && !inFlight.has(attempt)) {
    inFlight.add(attempt);
    response.once("close", () => inFlight.delete(attempt));
  }
  const upstream = requestLocal(
    new URL(mcp ? internalMcpPath : route.pathname + route.search, localOrigin),
    { method: request.method, headers },
    (result) => {
      const outgoing = {};
      for (const name of responseHeaders) {
        if (result.headers[name] != null) outgoing[name] = result.headers[name];
      }
      outgoing["cache-control"] = "no-store";
      if (mcp && result.statusCode === 200 && request.headers["x-vks-mcp-encoding"] === "gzip" &&
          !result.headers["content-encoding"] && /^application\/json(?:\s*;|$)/i.test(outgoing["content-type"] || "")) {
        const size = Number(outgoing["content-length"]);
        if (Number.isSafeInteger(size) && size >= 8 * 1024 && size <= maxPackedRpcBytes) {
          delete outgoing["content-length"];
          outgoing["content-type"] = packedRpcType;
          outgoing["x-vks-mcp-size"] = String(size);
          const layout = request.headers["x-vks-mcp-layout"];
          // Only the authenticated local MCP server can mark an already
          // single-copy reply. The Worker still checks gzip, length and JSON.
          if (result.headers["x-vks-mcp-layout"] === "structured-only") {
            response.writeHead(200, outgoing);
            pipeline(result, createGzip({ level: size >= 256 * 1024 ? 6 : 3 }), response, () => {});
            return;
          }
          if ((layout === "structured-v1" || layout === "structured-v2") && !checkingLayout &&
              size >= 64 * 1024 && size <= maxSingleRpcBytes) {
            void sendStructured(result, response, outgoing, size, layout);
            return;
          }
          response.writeHead(200, outgoing);
          pipeline(result, createGzip({ level: 3 }), response, () => {});
          return;
        }
      }
      if (prototype && (result.statusCode === 200 || result.statusCode === 304)) {
        if (result.headers.etag) outgoing.etag = result.headers.etag;
        outgoing.vary = [result.headers.vary, "X-VKS-Prototype-Encoding"].filter(Boolean).join(", ");
        const size = Number(result.headers["content-length"]);
        if (!request.headers.range && outgoing.etag && request.headers["x-vks-prototype-cache"] === "revalidate" &&
            (result.statusCode === 304 || (Number.isInteger(size) && size > 0 && size <= MAX_CACHED_PROTOTYPE_BYTES))) {
          outgoing["x-vks-prototype-cache"] = "revalidate";
        }
        if (!request.headers.range && request.headers["x-vks-prototype-encoding"] === "gzip") {
          // The browser decodes this explicitly before comparing the saved SHA-256.
          delete outgoing["content-length"];
          delete outgoing["accept-ranges"];
          outgoing["content-type"] = "application/gzip";
          outgoing["x-vks-prototype-encoding"] = "gzip";
          if (result.statusCode === 200) {
            response.writeHead(200, outgoing);
            pipeline(result, createGzip({ level: 3 }), response, () => {});
            return;
          }
        }
      }
      if (result.statusCode === 304) {
        delete outgoing["content-length"];
        result.resume();
        response.writeHead(304, outgoing).end();
        return;
      }
      response.writeHead(result.statusCode, outgoing);
      pipeline(result, response, () => {});
    },
  );
  upstream.on("error", () => {
    if (response.headersSent) response.destroy();
    else fail(response, 502, "Mac 上的 Studio 暂时不可用");
  });
  request.on("aborted", () => upstream.destroy());
  response.on("close", () => {
    if (!response.writableEnded) upstream.destroy();
  });
  request.pipe(upstream);
}).listen(gatewayPort, "127.0.0.1", function () {
  console.log("VKS Sites Mac gateway · http://127.0.0.1:" + this.address().port);
});
