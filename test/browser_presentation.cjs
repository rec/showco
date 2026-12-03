const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const {status, expected, actions} = JSON.parse(fs.readFileSync(0, 'utf8'));
const context = vm.createContext({
  document: {querySelectorAll: () => []},
  requestStatus: () => new Promise(() => {}),
  updateChannels() {},
  statusConnected() {},
  statusFailed() {},
  setTimeout() {},
});
vm.runInContext(fs.readFileSync('site/status-script.js', 'utf8'), context);
context.status = status;

function result(expression) {
  return vm.runInContext(expression, context);
}

const checks = {
  'recording-destination': '"Recording destination: " + statusText("recording_destination", status.recs)',
  'playback-state': 'statusText("playback_state", status.recs.playback)',
  'playback-selection': 'statusText("playback_selection", status.recs.playback)',
  'playback-position': 'statusText("playback_position", status.recs.playback)',
};
for (const [name, expression] of Object.entries(checks)) {
  assert.equal(result(expression), expected[name], name);
}

const buttons = actions.map(action => ({
  disabled: false,
  hasAttribute: () => false,
  closest: () => ({dataset: action}),
}));
assert.ok(buttons.length > 0);
context.document.querySelectorAll = selector => selector === 'form[data-disabled-when] button' ? buttons : [];
result('updateConfiguredActions(status)');
buttons.forEach((button, index) => assert.equal(button.disabled, actions[index].disabled, actions[index].action));
