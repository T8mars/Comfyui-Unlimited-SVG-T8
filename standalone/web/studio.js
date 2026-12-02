const get = id => document.getElementById(id);
const token = document.querySelector('meta[name="usvg-token"]').content;
const form = get("generateForm");
const preview = get("preview");
const source = get("source");
const progress = get("progress");
let openedFile, phase = "idle", revision = -1, renderedRevision = -1, lastSource = "", partial = "", pollTimer;

async function api(path, options = {}) {
    const headers = {"X-USVG-Token": token, ...options.headers};
    const response = await fetch(`/api/${path}`, {...options, headers});
    if (!response.ok) {
        const info = await response.json().catch(() => ({}));
        throw new Error(info.error || `请求失败 (${response.status})`);
    }
    return response;
}

function post(path, data) {
    return api(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)});
}

function draw(image, blob) {
    if (image.dataset.url) URL.revokeObjectURL(image.dataset.url);
    image.dataset.url = URL.createObjectURL(blob);
    image.src = image.dataset.url;
    image.hidden = false;
}

function drawSVG(text) {
    get("empty").hidden = true;
    draw(preview, new Blob([text], {type: "image/svg+xml"}));
}

function download(blob, name) {
    const url = URL.createObjectURL(blob);
    Object.assign(document.createElement("a"), {href: url, download: name}).click();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
}

function busy() { return ["loading", "encoding", "generating", "stopping"].includes(phase); }

function sync() {
    get("run").disabled = busy() || !openedFile || !get("model").value;
    get("settings").disabled = busy();
    get("stop").hidden = !busy();
    get("stop").disabled = phase === "stopping";
    get("image").disabled = busy();
    get("save").disabled = busy() || !source.value.trim();
    get("png").disabled = get("save").disabled;
    source.readOnly = busy();
}

function applyState(state) {
    if (revision !== state.revision) {
        revision = state.revision;
        partial = "";
    }
    phase = state.phase;
    const labels = {idle: "", loading: "正在读取模型和图片…", encoding: "正在编码图片…", generating: "正在生成 SVG…",
        stopping: "正在停止…", stopped: "已停止", done: "生成完成", error: "生成失败"};
    const message = phase === "done" && state.resumable ? "已保存当前结果，可继续生成。" : labels[phase];
    progress.textContent = state.error || message + (state.tokens ? ` ${state.tokens} 个令牌 · ${state.speed || 0} tok/s` : "");
    if (busy() && state.svg && state.svg !== partial) {
        partial = state.svg;
        drawSVG(state.svg);
    }
    if (!busy() && state.svg && renderedRevision !== state.revision) {
        renderedRevision = state.revision;
        lastSource = state.svg;
        source.value = state.svg;
        drawSVG(state.svg);
    }
    get("savedPath").textContent = state.output ? `已保存到 ${state.output}` : "";
    get("resume").hidden = busy() || !state.resumable;
    get("raw").hidden = busy() || !state.hasRaw;
    sync();
}

async function poll() {
    clearTimeout(pollTimer);
    try {
        applyState(await (await api("state")).json());
        if (busy()) pollTimer = setTimeout(poll, 500);
    } catch (error) {
        progress.textContent = `${error.message} 正在重连…`;
        pollTimer = setTimeout(poll, 1800);
    }
}

function populate(info) {
    const model = get("model");
    const selected = model.value;
    model.replaceChildren(...info.models.map(name => new Option(name, name)));
    model.value = info.models.includes(selected) ? selected : info.defaultModel;
    get("missing").hidden = info.models.length > 0;
    get("modelPath").value = info.modelPath;
    get("outputPath").textContent = info.outputDirectory;
    get("modelWarning").textContent = info.modelWarning || "";
    get("autoUpdate").checked = info.autoUpdate;
    sync();
}

function selectImage(file) {
    if (!file || busy()) return;
    if (file.size > 20 * 1024 ** 2) { progress.textContent = "图片大小须在 20 MiB 以内。"; return; }
    openedFile = file;
    get("openLabel").textContent = file.name;
    draw(get("inputPreview"), file);
    sync();
}

function changedDraft() { return source.value !== lastSource && source.value.trim(); }

get("image").onchange = event => selectImage(event.target.files[0]);
const drop = get("drop");
drop.ondragover = event => { event.preventDefault(); if (!busy()) drop.classList.add("dragging"); };
drop.ondragleave = () => drop.classList.remove("dragging");
drop.ondrop = event => {
    event.preventDefault();
    drop.classList.remove("dragging");
    const file = event.dataTransfer.files[0];
    if (file && !busy()) {
        get("image").files = event.dataTransfer.files;
        selectImage(file);
    }
};

function action(operation) {
    return async event => {
        event?.preventDefault();
        try { await operation(); } catch (error) { progress.textContent = error.message; }
    };
}

form.onsubmit = action(async () => {
    if (busy() || !openedFile || (changedDraft() && !confirm("开始生成会替换当前草稿。继续吗？"))) return;
    const fields = new FormData(form);
    fields.set("image", openedFile);
    applyState(await (await api("generate", {method: "POST", body: fields})).json());
    poll();
});
get("resume").onclick = action(async () => {
    if (changedDraft() && !confirm("继续生成会替换当前草稿。继续吗？")) return;
    applyState(await (await post("resume", {limit: Number(form.elements.limit.value)})).json());
    poll();
});
get("stop").onclick = action(async () => applyState(await (await post("stop", {})).json()));
get("outputFolder").onclick = action(async () => { await post("output", {}); });
get("settings").onclick = action(async () => {
    populate(await (await api("models")).json());
    get("settingsMessage").textContent = "";
    get("preferences").showModal();
});
get("closeSettings").onclick = () => get("preferences").close();
get("preferencesForm").onsubmit = async event => {
    event.preventDefault();
    try {
        populate(await (await post("settings", {path: get("modelPath").value, autoUpdate: get("autoUpdate").checked})).json());
        get("preferences").close();
    } catch (error) { get("settingsMessage").textContent = error.message; }
};

source.oninput = sync;
get("previewSource").onclick = action(async () => {
    if (busy() || !source.value.trim()) return;
    const parsed = new DOMParser().parseFromString(source.value, "image/svg+xml");
    if (parsed.documentElement.localName !== "svg" || parsed.querySelector("parsererror")) throw new Error("SVG 源码不完整或无效。");
    drawSVG(source.value);
});

async function save(format) {
    const response = await post("save", {svg: source.value, format, name: openedFile?.name || "drawing"});
    download(await response.blob(), decodeURIComponent(response.headers.get("X-USVG-Filename") || `drawing.${format}`));
    get("savedPath").textContent = `已保存到 ${decodeURIComponent(response.headers.get("X-USVG-Path"))}`;
}
get("save").onclick = action(() => save("svg"));
get("png").onclick = action(() => save("png"));
get("raw").onclick = action(async () => download(await (await api("raw")).blob(), "generated.svg.txt"));

sync();
api("models").then(response => response.json()).then(populate).catch(error => { progress.textContent = error.message; });
poll();
