import { createHash } from "node:crypto";
import { builtinModules } from "node:module";
import { existsSync, mkdirSync, readFileSync, renameSync, watch, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import esbuild from "esbuild";
import { STYLES_DIR, writeStyles } from "./styles/assemble.mjs";

// The EvoUI frame's script (src/wiki/evoui/frame/entry.ts) as text plus its CSP hash: frame-host.ts writes it into the
// frame's srcdoc, and nothing of it runs in the main window.
const evouiFrame = {
  name: "evoui-frame",
  setup(build) {
    build.onResolve({ filter: /^virtual:evoui-frame$/ }, (args) => ({ path: args.path, namespace: "evoui-frame" }));
    build.onLoad({ filter: /.*/, namespace: "evoui-frame" }, async () => {
      const out = await esbuild.build({ entryPoints: ["src/wiki/evoui/frame/entry.ts"], bundle: true, write: false, format: "iife", target: "es2021", minify: true, charset: "ascii", legalComments: "eof" });
      const code = out.outputFiles[0].text.replace(/<(!--|\/?script)/gi, "\\x3c$1").trimEnd();
      const hash = `sha256-${createHash("sha256").update(code).digest("base64")}`;
      return { contents: `export default ${JSON.stringify({ code, hash })};`, loader: "js" };
    });
  },
};

const prod = process.argv[2] === "production";
const mode = prod ? "production" : "development";
const PROD_OUTFILE = "main.js";
// Dev builds write to an isolated output path by default so `npm run dev` never clobbers production `main.js`.
const outfile = prod ? PROD_OUTFILE : (process.env.EVOWIKI_DEV_OUTFILE || "node_modules/.evowiki-dev/main.js");
const targetsProdOutfile = prod || resolve(outfile) === resolve(PROD_OUTFILE);
const metaPath = targetsProdOutfile ? "node_modules/.evowiki-build-meta.json" : "node_modules/.evowiki-dev/.evowiki-build-meta.json";

function fileInfo(path) {
  const data = readFileSync(path);
  return { sha256: createHash("sha256").update(data).digest("hex"), size: data.length };
}

function writeBuildMeta() {
  const outputs = {};
  const jsKey = targetsProdOutfile ? "main.js" : outfile;
  outputs[jsKey] = fileInfo(outfile);
  for (const extra of ["manifest.json", "styles.css"]) {
    if (existsSync(extra)) outputs[extra] = fileInfo(extra);
  }
  mkdirSync(dirname(metaPath), { recursive: true });
  const tmp = `${metaPath}.tmp`;
  writeFileSync(tmp, JSON.stringify({ mode, outfile: jsKey, outputs }, null, 2), "utf8");
  renameSync(tmp, metaPath);
}

const buildMetaPlugin = {
  name: "evowiki-build-meta",
  setup(build) {
    build.onEnd((result) => {
      if (result.errors.length === 0 && existsSync(outfile)) {
        writeBuildMeta();
      }
    });
  },
};

// Production: the dev-only fakes and demo data count as free of side effects, so once `__EVOWIKI_DEV__` (false) has
// removed the demo branches nothing keeps them in the bundle.
const devOnly = {
  name: "dev-only",
  setup(build) {
    if (!prod) return;
    build.onResolve({ filter: /(^|\/)(fake|fake-[\w-]+|fixtures-demo[\w-]*|goal-fake)$/ }, async (args) => {
      if (args.pluginData === devOnly.name) return undefined;
      const r = await build.resolve(args.path, { resolveDir: args.resolveDir, kind: args.kind, importer: args.importer, pluginData: devOnly.name });
      return r.errors.length > 0 ? { errors: r.errors } : { path: r.path, sideEffects: false };
    });
  },
};
if (dirname(outfile) !== ".") {
  mkdirSync(dirname(outfile), { recursive: true });
}
const ctx = await esbuild.context({
  entryPoints: ["src/main.ts"],
  bundle: true,
  external: ["obsidian", "electron", "@codemirror/state", "@codemirror/view", ...builtinModules, ...builtinModules.map((m) => `node:${m}`)],
  format: "cjs",
  platform: "node",
  target: "es2021",
  sourcemap: prod ? false : "inline",
  treeShaking: true,
  // Dev builds only: the demo fixture and the demo wiki (fakes and their data) are dropped from the production bundle.
  define: { __EVOWIKI_DEV__: prod ? "false" : "true" },
  minify: prod,
  legalComments: "eof",
  ...(prod ? {} : { banner: { js: "/* EVOWIKI_DEV_BUILD */" } }),
  outfile,
  logLevel: "info",
  plugins: [evouiFrame, devOnly, buildMetaPlugin],
});
// styles.css = styles/*.css joined in styles/order.json's order, on every build (dev: again on each change under styles/).
writeStyles();
if (prod) { await ctx.rebuild(); await ctx.dispose(); } else {
  watch(STYLES_DIR, () => { try { if (writeStyles()) console.log("styles.css assembled"); } catch (e) { console.error(e); } });
  await ctx.watch();
}
