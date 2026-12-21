// Runs the code of an n8n Code node outside n8n, for the tests. The node's mode
// is "Run Once for All Items": n8n runs the code inside an async function.
// Reads one JSON payload from stdin:
//   {"code": "...", "input": [{...}], "nodes": {"Start": {...}}, "execution": {"id": "7"}}
// input: the json of each input item. nodes: the json of the first item of each
// earlier node. Prints what the code returns, as JSON.
// It gives the code only what our Code nodes use: $input.first(), $input.all(),
// $('Name').first(), $('Name').item, $('Name').isExecuted, $json and
// $execution.id. A node missing from "nodes" has not run in this execution: as
// in n8n, its isExecuted is false and reading its data throws.
'use strict';

const fs = require('fs');

const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;

async function main() {
  const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
  const items = (payload.input || []).map((json) => ({ json }));
  const nodes = payload.nodes || {};
  const $input = { first: () => items[0], all: () => items };
  const $ = (name) => {
    const isExecuted = name in nodes;
    const item = { json: nodes[name] };
    const data = () => {
      if (!isExecuted) {
        throw new Error(`No data for node "${name}"`);
      }
      return item;
    };
    return {
      isExecuted,
      first: data,
      get item() {
        return data();
      },
    };
  };
  const $execution = { id: (payload.execution || {}).id };
  const code = new AsyncFunction('$input', '$', '$json', '$execution', payload.code);
  const result = await code($input, $, items[0]?.json, $execution);
  process.stdout.write(JSON.stringify(result ?? null));
}

main().catch((error) => {
  process.stderr.write(`${error.stack || error}\n`);
  process.exit(1);
});
