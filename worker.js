/* The compiler and the renaming script both run locally in this worker. */

const files = new URL("runtime/", self.location.href);
const filename = "input.cpp";
let runtime;
let log = "";
let captureTokens = false;
let tokenRemainder = "";

async function get(url) {
  const response = await fetch(url);
  if (!response.ok) {
    throw new Error(`无法加载 ${new URL(url).pathname}（HTTP ${response.status}）`);
  }
  return response;
}

async function readBuffer(name) {
  const response = await get(new URL(name, files));
  if (!name.endsWith(".gz")) return response.arrayBuffer();
  const stream = response.body.pipeThrough(new DecompressionStream("gzip"));
  return new Response(stream).arrayBuffer();
}

async function initialize() {
  importScripts(new URL("pyodide/pyodide.js", files));
  const runtimeSource = await get(new URL("shared.js", files)).then((response) => response.text());
  // The compiler runtime and Pyodide both use the name API.
  const Clang = new Function(`${runtimeSource}\nreturn API;`)();
  const compiler = new Clang({
    readBuffer,
    compileStreaming: async (name) => WebAssembly.compile(await readBuffer(name)),
    hostWrite(text) {
      if (captureTokens) {
        const lines = (tokenRemainder + text).split("\n");
        tokenRemainder = lines.pop();
        text = lines.filter((line) =>
          line.startsWith("identifier '") && /Loc=<input\.cpp:\d+:\d+>$/.test(line)
        ).map((line) => `${line}\n`).join("");
      }
      log += text;
      if (log.length > 16 * 1024 * 1024) {
        throw new Error("语法树超过 16 MB，请使用较小的 C++ 文件。");
      }
    },
    clang: "clang.wasm.gz",
    sysroot: "sysroot.tar.gz",
    memfs: "memfs.wasm",
    clangResourceInclude: "/lib/clang/22/include",
    clangExtraArgs: [
      "-internal-isystem", "/include/wasm32-wasip1/noeh/c++/v1",
      "-internal-isystem", "/include/wasm32-wasip1",
    ],
  });
  const [python, script, clang] = await Promise.all([
    loadPyodide({ indexURL: new URL("pyodide/", files).href }),
    get(new URL("varsnake.py", self.location.href)).then((response) => response.text()),
    compiler.getModule(compiler.clangFilename),
    compiler.ready,
  ]);
  python.FS.writeFile("varsnake.py", script);
  python.runPython(`
import json
from varsnake import AliasProbe, prepare_alias_probe, rename

def prepare(source, ast, filename):
    return prepare_alias_probe(source.encode(), json.loads(ast).get("inner", []), filename)

def convert(source, ast, filename, order, seed, functions, aliases, probe, diagnostics, tokens):
    roots = json.loads(ast).get("inner", [])
    # Pyodide passes JavaScript null as a distinct value from Python None.
    seed = seed if isinstance(seed, str) else None
    evidence = ((), ())
    if isinstance(probe, AliasProbe) and diagnostics:
        evidence = probe.references(diagnostics.encode(), tokens.encode().splitlines(), filename)
    result, renamed, skipped = rename(
        source.encode(), roots, filename, order, seed,
        functions=functions, aliases=aliases, alias_evidence=evidence,
    )
    return json.dumps(dict(source=result.decode(), renamed=renamed, skipped=skipped))
`);
  return {
    compiler, clang, prepare: python.globals.get("prepare"), convert: python.globals.get("convert"),
  };
}

self.onmessage = async ({ data: { source, order, seed, functions, aliases } }) => {
  let probe;
  try {
    runtime ??= initialize();
    const { compiler, clang, prepare, convert } = await runtime;
    const runClang = (...flags) => {
      log = "";
      return compiler.run(
        clang, "clang", "-cc1", "-triple", "wasm32-unknown-wasip1",
        ...compiler.clangCommonArgs.filter((arg) => arg !== "-fcolor-diagnostics"),
        "-std=c++20", ...flags, "-x", "c++", filename,
      );
    };
    self.postMessage({ status: "正在分析 C++ 源码…" });
    compiler.memfs.addFile(filename, source);
    try {
      await runClang("-ast-dump=json", "-ast-dump-main-file-only");
    } catch (error) {
      const diagnostics = log.split("\n").filter((line) => /\b(?:error|fatal error):/.test(line));
      const details = log.replace(/\x1b\[[0-9;]*m/g, "").trim().slice(-1500);
      throw new Error(diagnostics.join("\n") || details || error.message);
    }
    const start = log.search(/^\{\n +"id": [^\n]+\n +"kind": "TranslationUnitDecl"/m);
    const end = log.lastIndexOf("\n}");
    if (start < 0 || end < start) throw new Error("Clang 没有返回可用的语法树。");
    const ast = log.slice(start, end + 2);
    let diagnostics = "";
    let tokens = "";
    if (aliases) {
      probe = prepare(source, ast, filename);
      if (probe) {
        self.postMessage({ status: "正在定位类型别名引用…" });
        try {
          compiler.memfs.addFile(filename, probe.text);
          await runClang(
            "-fsyntax-only", "-Wno-everything", "-Wdeprecated-declarations", "-Wsystem-headers",
            "-fno-caret-diagnostics", "-fno-diagnostics-use-presumed-location",
          );
          if (log.includes("varsnake-alias-probe-")) {
            diagnostics = log;
            captureTokens = true;
            await runClang("-dump-tokens");
            tokens = log;
          }
        } catch {
          // A failed probe is not a failure to parse the original program.
          diagnostics = "";
        }
      }
    }
    const result = JSON.parse(
      convert(source, ast, filename, order, seed, functions, aliases, probe, diagnostics, tokens),
    );
    self.postMessage({ result });
  } catch (error) {
    self.postMessage({ error: error.message });
  } finally {
    probe?.destroy();
    captureTokens = false;
    tokenRemainder = "";
    log = "";
  }
};
