import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = await readFile(
  new URL("../src/lib/utils/sso-auto-login.ts", import.meta.url),
  "utf8",
);
const js = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext },
}).outputText;

let loads = 0;
// A fresh copy of the module, the way a page load starts with fresh state.
const loadModule = () =>
  import(
    "data:text/javascript;base64," +
      Buffer.from(`${js}\n// load ${++loads}`).toString("base64")
  );

function memoryStorage() {
  const items = new Map();
  return {
    getItem: (key) => (items.has(key) ? items.get(key) : null),
    setItem: (key, value) => items.set(key, String(value)),
    removeItem: (key) => items.delete(key),
  };
}

const deny = () => {
  throw new DOMException("The operation is insecure.", "SecurityError");
};

async function withSessionStorage(getStorage, callback) {
  const original = Object.getOwnPropertyDescriptor(
    globalThis,
    "sessionStorage",
  );
  Object.defineProperty(globalThis, "sessionStorage", {
    configurable: true,
    get: getStorage,
  });
  try {
    await callback();
  } finally {
    if (original) Object.defineProperty(globalThis, "sessionStorage", original);
    else delete globalThis.sessionStorage;
  }
}

for (const [name, getStorage] of [
  ["throws on access", deny],
  ["throws on use", () => ({ getItem: deny, setItem: deny, removeItem: deny })],
]) {
  test(`suppression holds for the page load when storage ${name}`, async () => {
    await withSessionStorage(getStorage, async () => {
      const { isSsoAutoLoginSuppressed, setSsoAutoLoginSuppressed } =
        await loadModule();

      assert.equal(isSsoAutoLoginSuppressed(), false);
      setSsoAutoLoginSuppressed(true); // ?auto_login=0, auth_error or sign-out
      assert.equal(isSsoAutoLoginSuppressed(), true);
      setSsoAutoLoginSuppressed(false); // next sign-in
      assert.equal(isSsoAutoLoginSuppressed(), false);
    });
  });
}

test("suppression survives a reload through sessionStorage", async () => {
  const storage = memoryStorage();
  await withSessionStorage(
    () => storage,
    async () => {
      (await loadModule()).setSsoAutoLoginSuppressed(true);
      const reloaded = await loadModule();
      assert.equal(reloaded.isSsoAutoLoginSuppressed(), true);

      reloaded.setSsoAutoLoginSuppressed(false);
      assert.equal((await loadModule()).isSsoAutoLoginSuppressed(), false);
    },
  );
});
