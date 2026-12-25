const assert = require("node:assert/strict");
const test = require("node:test");
const path = require("node:path");

test("the built review page starts offline and can open pairing", async (t) => {
  const root = path.join(__dirname, "dist");
  const manifest = require(path.join(root, "app.json"));
  let page;
  let appRegistered = false;
  global.App = () => { appRegistered = true; };
  global.Page = (options) => {
    page = options;
    page.setData = (patch) => Object.assign(page.data, patch);
  };
  global.wx = {
    getStorageSync: () => "",
    login: ({ success }) => success({ code: "test-login" }),
    request: ({ fail }) => fail({ errMsg: "request:fail" }),
  };
  t.after(() => {
    delete global.App;
    delete global.Page;
    delete global.wx;
  });

  require(path.join(root, "app.js"));
  assert.ok(appRegistered);
  require(path.join(root, manifest.pages[0] + ".js"));
  assert.ok(page);
  page.onShow();
  page.togglePair();
  assert.equal(page.data.showPair, true);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(page.data.busy, false);
  assert.match(page.data.error, /无法连接复习服务/);
  assert.equal(page.data.showPair, true);
});
