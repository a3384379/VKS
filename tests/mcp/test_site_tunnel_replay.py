"""Exercise the deployed Worker code against a real isolated Studio ledger."""

import json
import subprocess
from pathlib import Path
from uuid import uuid4

from tests.ui.test_frontend_browser import live_api
from tests.versioning import test_gap_incremental as fixtures

x, auto, materials, pilot, pytestmark = (
    fixtures.x, fixtures.auto, fixtures.materials, fixtures.pilot, fixtures.pytestmark,
)

WORKER = """
import worker from './deploy/sites/worker.mjs';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const {endpoint, authorization, args} = JSON.parse(readFileSync(0, 'utf8'));
const env = {VKS_MAC_GATEWAY:'https://first.example', VKS_MAC_GATEWAY_FALLBACK:'https://second.example',
             VKS_SITES_GATEWAY_TOKEN:'fixture'};
const native = globalThis.fetch;
let attempts = 0;
globalThis.fetch = async (url, {body}) => {
  attempts++;
  assert.equal(url.hostname, attempts === 1 ? 'first.example' : 'second.example');
  const response = await native(endpoint, {method:'POST',body,
    headers:{'Content-Type':'application/json',authorization}});
  if (attempts === 1) {
    const original = await response.json();
    assert.equal(original.result.isError, false, JSON.stringify(original.result.structuredContent.error));
    throw new Error('connection lost after the Studio transaction committed');
  }
  return response;
};
const result = await worker.fetch(new Request('https://studio.chatgpt.site/mcp', {
  method:'POST', headers:{'oai-authenticated-user-id':'owner','oai-authenticated-user-email':'owner@example.test',
    'content-type':'application/json'},
  body: JSON.stringify({jsonrpc:'2.0', id:42, method:'tools/call',
    params:{name:'reassess_business_graph_gaps',arguments:args}}),
}),env);
const data = (await result.json()).result;
assert.equal(attempts, 2);
assert.equal(data.isError, false);
const receipt = data.structuredContent.data.modules.flatMap(m=>m.gaps).find(g=>g.gap_id===args.gap_ids[0]).review_receipt;
assert.equal(receipt.operation_id,args.operation_id);
assert.equal(receipt.outcome,'written');
assert.equal(receipt.model_calls,1);
"""


def test_actual_worker_response_loss_reuses_studio_receipt(x):
    fixtures.two(x)
    args = {**x.scope, "project_id": x.pid, "gap_ids": [x.read()["gap_id"]], "operation_id": str(uuid4())}
    with live_api(x.w.app) as url:
        payload = {"endpoint": url + "/api/v3/site-mcp", "authorization": x.h["Authorization"], "args": args}
        subprocess.run(
            ["node", "--input-type=module", "-e", WORKER],
            input=json.dumps(payload), text=True, cwd=Path(__file__).resolve().parents[2], timeout=45, check=True,
        )
    assert len(x.calls) == 1
