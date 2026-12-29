const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const project = require("./project.config.json");
const { pages } = require("./app.json");

// Check this build's emitted files, never a leftover entry from a previous build.
const files = new Map();
const config = ts.parseJsonConfigFileContent(require("./tsconfig.json"), ts.sys, __dirname);
const program = ts.createProgram(config.fileNames, config.options);
const result = program.emit(undefined, (name, content) => {
  files.set(path.relative(config.options.outDir, name).split(path.sep).join("/"), content);
});
if (config.errors.length || result.emitSkipped) {
  console.error(ts.formatDiagnostics([...config.errors, ...result.diagnostics], {
    getCurrentDirectory: () => __dirname,
    getCanonicalFileName: (name) => name,
    getNewLine: () => "\n",
  }));
  process.exit(1);
}

function asset(name) {
  files.set(name, fs.readFileSync(path.join(__dirname, name)));
}

if (!pages.length) throw new Error("app.json has no entry page");
for (const entry of ["app", ...pages]) {
  if (!files.has(entry + ".js")) throw new Error("Missing compiled entry: " + entry + ".js");
  asset(entry + ".json");
  asset(entry + ".wxss");
  if (entry !== "app") asset(entry + ".wxml");
}

// The CLI can also preview/upload dist on its own, without source files or dependencies.
files.set("project.config.json", JSON.stringify({ ...project, miniprogramRoot: "./" }, null, 2) + "\n");
for (const [name, contents] of files) {
  const target = path.join(config.options.outDir, name);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, contents);
}
console.log("Built " + files.size + " files in dist. Entry: " + pages[0]);
