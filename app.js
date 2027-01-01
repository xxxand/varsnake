const source = document.querySelector("#source");
const result = document.querySelector("#result");
const file = document.querySelector("#file");
const example = document.querySelector("#example");
const order = document.querySelector("#order");
const seed = document.querySelector("#seed");
const seedField = document.querySelector("#seed-field");
const functions = document.querySelector("#functions");
const aliases = document.querySelector("#aliases");
const types = document.querySelector("#types");
const form = document.querySelector("#settings");
const convert = document.querySelector("#convert");
const copy = document.querySelector("#copy");
const download = document.querySelector("#download");
const status = document.querySelector("#status");
const diagnostics = document.querySelector("#diagnostics");

let sourceFile = "input.cpp";
let loadedSource;
let output;
let worker;
let busy = false;
let timeout;

function clearResult() {
  output = undefined;
  result.value = "";
  copy.disabled = download.disabled = true;
  status.textContent = "";
  diagnostics.hidden = true;
}

function setBusy(value) {
  busy = value;
  source.readOnly = value;
  for (const control of [file, example, order, seed, functions, aliases, types, convert]) {
    control.disabled = value;
  }
}

function showError(message) {
  status.textContent = "未生成结果。";
  diagnostics.textContent = message;
  diagnostics.hidden = false;
}

order.addEventListener("change", () => {
  seedField.hidden = order.value !== "random";
  clearResult();
});
seed.addEventListener("input", clearResult);
functions.addEventListener("change", clearResult);
aliases.addEventListener("change", clearResult);
types.addEventListener("change", clearResult);
source.addEventListener("input", () => {
  loadedSource = undefined;
  clearResult();
});
file.addEventListener("change", async () => {
  const selected = file.files[0];
  if (!selected) return;
  clearResult();
  setBusy(true);
  try {
    const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
    loadedSource = decoder.decode(await selected.arrayBuffer());
    source.value = loadedSource;
    sourceFile = selected.name;
    status.textContent = `已载入 ${sourceFile}。`;
  } catch {
    showError("无法读取文件。请选择 UTF-8 编码的 C++ 文件。");
  } finally {
    setBusy(false);
    file.value = "";
  }
});
example.addEventListener("click", () => {
  source.value = `#include <functional>

using ll = long long;

bool compare(ll left, ll right) {
    return std::greater<>{}(right, left);
}

int main() {
    ll first = 2;
    ll second = 5;
    bool ordered = compare(first, second);
    return ordered ? 0 : 1;
}
`;
  sourceFile = "example.cpp";
  loadedSource = undefined;
  clearResult();
  source.focus();
});

function stopWorker(message) {
  clearTimeout(timeout);
  worker?.terminate();
  worker = undefined;
  setBusy(false);
  showError(message);
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (busy) return;
  clearResult();
  if (!source.value.trim()) {
    status.textContent = "请先输入或载入 C++ 源码。";
    source.focus();
    return;
  }

  status.textContent = worker ? "正在分析 C++ 源码…" : "正在加载浏览器编译器，首次加载需要一些时间…";
  setBusy(true);
  try {
    worker ??= new Worker("worker.js");
    worker.onmessage = ({ data }) => {
      if (data.status) {
        status.textContent = data.status;
        return;
      }
      clearTimeout(timeout);
      setBusy(false);
      if (data.error) {
        // Keep the compiler warm after a source diagnostic.
        if (!/^input\.cpp:|^In file included from /.test(data.error)) {
          worker.terminate();
          worker = undefined;
        }
        showError(data.error);
        return;
      }
      output = data.result.source;
      result.value = output;
      copy.disabled = download.disabled = false;
      status.textContent = `已重命名 ${data.result.renamed} 个标识符，跳过 ${data.result.skipped} 个。`;
    };
    worker.onerror = () => stopWorker("编译器加载失败。请重新加载页面后再试。");
    timeout = setTimeout(() => stopWorker("转换超时。请重试或改用命令行版。"), 120_000);
    worker.postMessage({
      source: loadedSource ?? source.value,
      order: order.value,
      seed: seed.value || null,
      functions: functions.checked,
      aliases: aliases.checked,
      types: types.checked,
    });
  } catch (error) {
    stopWorker(error.message);
  }
});

copy.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(output);
    status.textContent = "已复制结果。";
  } catch {
    result.select();
    status.textContent = "已选中结果，请用系统复制快捷键。";
  }
});
download.addEventListener("click", () => {
  const extension = sourceFile.match(/\.[^./]+$/)?.[0] ?? "";
  const stem = extension ? sourceFile.slice(0, -extension.length) : sourceFile;
  const url = URL.createObjectURL(new Blob([output], { type: "text/plain;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = `${stem}_varsnake${extension || ".cpp"}`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
