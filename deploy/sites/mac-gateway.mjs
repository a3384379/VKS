import { createServer as createTLS } from "node:https";
import { createHmac, timingSafeEqual } from "node:crypto";
import { constants, openSync, readFileSync, fstatSync, closeSync } from "node:fs";
import { createServer, request as requestLocal } from "node:http";
import { createInterface } from "node:readline";
import { pipeline } from "node:stream";
import { createGzip } from "node:zlib";
import { internalMcpPath, isPrototypeContent, isStudioApi, isStudioAsset, siteMcpPath } from "./worker.mjs";

const collectorOnly = process.env.VKS_COLLECTOR_ONLY === "1";
if (collectorOnly && process.env.VKS_RESIDENT_SYNC !== "1") throw new Error("常驻采集入口未启用");
let secret = collectorOnly ? "" : process.env.VKS_SITES_GATEWAY_TOKEN;
if (!collectorOnly && !secret) {
  const input = createInterface({ input: process.stdin, terminal: false });
  const { value: line } = await input[Symbol.asyncIterator]().next();
  input.close();
  secret = line?.trim() || "";
}
const token = Buffer.from(secret);
if (!collectorOnly && token.length < 32) throw new Error("VKS Sites 网关凭据至少需要 32 个字节");

const origins = new Set(
  (process.env.VKS_SITES_ORIGINS || "").split(",").map((origin) => origin.trim()).filter(Boolean),
);
if (!collectorOnly && origins.size === 0) throw new Error("请在 VKS_SITES_ORIGINS 中登记 Sites 来源");
const studioPort = Number(process.env.VKS_STUDIO_PORT || 5193);
const gatewayPort = Number(process.env.VKS_SITES_GATEWAY_PORT || (collectorOnly ? 5295 : 5294));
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

let pairWindow = 0, pairCount = 0;
const {VKS_COLLECTOR_TLS_CERT: cert, VKS_COLLECTOR_TLS_KEY: key} = process.env;
const proofFile = process.env.VKS_COLLECTOR_PROOF_FILE;
const proofKey = proofFile ? readFileSync(proofFile, "utf8").trim() : "";
if (proofFile && !/^[a-f0-9]{64}$/.test(proofKey)) throw Error("Invalid collector proof key");
const server = collectorOnly && (cert || key)
  ? createTLS({cert: readFileSync(cert), key: readFileSync(key), minVersion: "TLSv1.2"})
  : createServer();
server.on("request", (request, response) => {
  if (proofKey && process.env.VKS_RESIDENT_SYNC === "1" && request.method === "GET" &&
      /^\/collector-proof\/[a-f0-9-]{36}$/.test(request.url)) {
    const signature = createHmac("sha256", proofKey)
      .update(request.headers.host + "/" + request.url.split("/").pop()).digest("hex");
    return response.writeHead(204, {"x-vks-proof": signature, "cache-control": "no-store"}).end();
  }
  // Only an explicitly enabled, exact device route may bypass the Sites envelope.
  // Device authentication and lease checks happen in Studio. Never forward browser
  // cookies, Sites credentials, MCP identity or arbitrary proxy headers here.
  const device = process.env.VKS_RESIDENT_SYNC === "1" && request.method === "POST" &&
    /^\/api\/v3\/collector\/[a-f0-9-]{36}\/(pair|heartbeat|preview|upload|apply)$/.test(request.url);
  if (collectorOnly && !device) return fail(response, 404, "仅允许采集请求");
  if (device) {
    const pairing = request.url.endsWith("/pair");
    const authorization = pairing ? /^Bearer vks_pair_[a-f0-9]{48}$/ : /^Bearer vks_device_[a-f0-9]{64}$/;
    if (!authorization.test(request.headers.authorization || "") ||
        request.headers.cookie || request.headers.origin) {
      return fail(response, 401, "需要独立的采集设备凭据");
    }
    if (pairing) {
      const now = Date.now();
      if (now >= pairWindow) { pairWindow = now + 60000; pairCount = 0; }
      if (++pairCount > 60) return fail(response, 429, "配对请求过多，请稍后再试");
    }
    const limit = pairing ? 2048 : request.url.endsWith("/upload") ? 128 * 1024 * 1024 :
      request.url.endsWith("/heartbeat") ? 1024 : 12 * 1024 * 1024;
    if (!request.headers["content-length"] || Number(request.headers["content-length"]) > limit) {
      return fail(response, 413, "采集请求长度无效");
    }
  }
  const sent = Buffer.from(request.headers["x-vks-sites-gateway"] || "");
  const origin = request.headers["x-vks-sites-origin"];
  if (!device && (sent.length !== token.length || !timingSafeEqual(sent, token) || !origins.has(origin))) {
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
  const api = isStudioApi(route.pathname, request.method);
  const mcp = request.method === "POST" && route.pathname === siteMcpPath;
  if (!device && !mcp && !api && !(reading && isStudioAsset(route.pathname))) {
    return fail(response, 404, "未找到此页面或接口");
  }

  const headers = { Host: new URL(localOrigin).host };
  const deviceHeaders = ["authorization", "content-type", "content-length", "x-vks-lease", "x-vks-digest", "idempotency-key"];
  for (const name of device ? deviceHeaders : mcp ? ["accept", "content-length", "content-type", "mcp-protocol-version"] : forwarded) {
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
  const upstream = requestLocal(
    new URL(mcp ? internalMcpPath : route.pathname + route.search, localOrigin),
    { method: request.method, headers },
    (result) => {
      const outgoing = {};
      for (const name of responseHeaders) {
        if (result.headers[name] != null) outgoing[name] = result.headers[name];
      }
      outgoing["cache-control"] = "no-store";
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
  console.log("VKS gateway · " + (collectorOnly && cert ? "https" : "http") + "://127.0.0.1:" + this.address().port);
});
