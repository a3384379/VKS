import test from "node:test";
import assert from "node:assert/strict";
import {createHmac} from "node:crypto";
import {collect} from "./collector-worker.mjs";

const env = {RELAY_KEY:"b".repeat(64), PRIMARY:"https://a.example", STANDBY:"https://b.example"};
const path = "/api/v3/collector/12345678-1234-1234-1234-123456789abc/";
const auth = "Bearer vks_device_" + "a".repeat(64);
const post = (suffix, extra={}) => new Request("https://device.example"+suffix, {
  method:"POST", body:"{}", headers:{"Content-Length":"2", Authorization:auth, ...extra},
});

test("public device relay rejects Studio, browser, malformed and oversized requests before probing", async () => {
  let calls = 0;
  for (const req of [post("/"), post("/api/v1/ready"), post("/api/v3/site-mcp"), post(path+"apply?x"),
    post(path+"pair"), post(path+"heartbeat",{Cookie:"session"}), post(path+"upload",{Origin:"https://site.example"}),
    post(path+"preview",{Authorization:""}), post(path+"heartbeat",{"Content-Length":"2048"})]) {
    assert.ok((await collect(req,env,()=>calls++)).status >= 400);
  }
  assert.equal(calls,0);
});

test("only verified host gets one request; no browser headers or upstream cookie", async () => {
  let writes=0;
  const send = async (url,opts) => {
    const {host,pathname} = new URL(url);
    assert.equal(opts.redirect,"error");
    if (!opts.method) {
      const signature = createHmac("sha256",env.RELAY_KEY)
        .update("b.example/"+pathname.split("/").pop()).digest("hex");
      return new Response(null,{status:204,headers:{"x-vks-proof":signature}});
    }
    writes++;
    assert.equal(host,"b.example");
    assert.equal(opts.headers.get("Authorization"),auth);
    assert.equal(opts.headers.get("X-VKS-Sites-Gateway"),null);
    if (pathname.endsWith("apply")) throw Error("lost reply");
    return Response.json({ok:true},{headers:{"set-cookie":"never"}});
  };
  const response=await collect(post(path+"heartbeat",{"X-VKS-Sites-Gateway":"bad",Cookie:"__cf_bm=test"}),env,send);
  assert.equal(response.status,200);
  assert.equal(response.headers.get("set-cookie"),null);
  assert.equal((await collect(post(path+"apply"),env,send)).status,503);
  assert.equal(writes,2);
  assert.equal((await collect(post(path+"apply"),{...env,STANDBY:null},send)).status,503);
  assert.equal(writes,2);
});
