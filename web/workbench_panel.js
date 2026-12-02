const MAX_IMAGE = 20 * 1024 * 1024;
const MAX_SVG = 4 * 1024 * 1024;
const MAX_EXPORT = 24 * 1024 * 1024;
const POLL = 1800;
const STORAGE_KEY = "UnlimitedSVG.workbench.job";
const RECENT_KEY = "UnlimitedSVG.workbench.recent";
const DRAFT_KEY = "UnlimitedSVG.workbench.draft";
const MAX_SAVED_DRAFT = 1024 * 1024;
const SAMPLING_KEYS = ["temperature", "top_p", "top_k", "repetition_penalty", "seed"];

const presets = {
    icon: [0, 1, "2048"], illustration: [.45, .95, "2048"], photo: [.65, .95, "2048"],
    draft: [0, 1, "1024"], custom: null,
};

const state = {
    model: "", preset: "icon", resolution: "2048", temperature: 0, top_p: 1, top_k: 0,
    repetition_penalty: 1, seed: 0, max_new_tokens: 30000, take_tokens: 0,
    prompt: "<image> SVG:", fps: 12, seconds: 4, width: 480,
    name: "", draft: "", valid: "", previous: "", saved: [], frames: [], imports: [],
};

function pendingJob() {
    try {
        const pending = sessionStorage.getItem(STORAGE_KEY);
        const saved = JSON.parse(pending || sessionStorage.getItem(RECENT_KEY) || "null");
        if (saved?.id && saved.node) {
            const job = {...saved, completed: !pending, lastSeen: Date.now(), frames: [], prefix: ""};
            if (job.detached) return job;
            const settings = JSON.parse(saved.signature);
            for (const key of ["model", "resolution", "prompt", ...SAMPLING_KEYS]) {
                if (typeof settings[key] === typeof state[key]) state[key] = settings[key];
            }
            for (const key of ["max_new_tokens", "take_tokens"]) {
                if (typeof saved[key] === "number") state[key] = saved[key];
            }
            if (Object.hasOwn(presets, saved.preset)) state.preset = saved.preset;
            else state.preset = "custom";
            return job;
        }
    } catch {}
}

state.job = pendingJob();

try {
    const saved = JSON.parse(sessionStorage.getItem(DRAFT_KEY) || "null");
    if (saved && typeof saved.text === "string" && typeof saved.name === "string") {
        state.draft = saved.text;
        state.resultName = saved.name;
        state.resultJobId = saved.jobId;
        state.previous = typeof saved.previous === "string" ? saved.previous : "";
        state.resultFromPrevious = Boolean(saved.fromPrevious);
        state.editorChanged = state.needsValidation = true;
    }
} catch {}

function rememberJob(job, key = STORAGE_KEY) {
    try {
        if (job?.id) sessionStorage.setItem(key, JSON.stringify({
            id: job.id, node: job.node, signature: job.signature, preset: job.preset, upload: job.upload, name: job.name,
            acknowledged: job.acknowledged, max_new_tokens: job.max_new_tokens, take_tokens: job.take_tokens, detached: job.detached,
        }));
        else sessionStorage.removeItem(key);
    } catch {}
}

function detachRecentResult() {
    try {
        const saved = JSON.parse(sessionStorage.getItem(RECENT_KEY) || "null");
        if (saved?.id) rememberJob({...saved, detached: true}, RECENT_KEY);
    } catch {}
}

function promptId() {
    if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
    if (!globalThis.crypto?.getRandomValues) return undefined;
    const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    return hex.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, "$1-$2-$3-$4-$5");
}

function imageUrl(path, type) {
    const pieces = path.split("/");
    return "/view?" + new URLSearchParams({filename: pieces.pop(), subfolder: pieces.join("/"), type});
}

function statusText(result, t) {
    if (result.stopped_reason === "cancelled") return t("Generation stopped", "已停止生成");
    if (result.stopped_reason === "out_of_memory") return t("GPU memory is full. Try the 1024 preset.", "显存不足。可试用 1024 预设。");
    if (result.repaired) return result.continuation ? t("Partial SVG repaired. Continue for more detail.", "已修复截断的 SVG，可继续生成细节。") : t("Partial SVG repaired", "已修复截断的 SVG");
    if (!result.svg) return t("No SVG was produced. Try a different preset or a larger token budget.", "未生成 SVG。可更换预设或提高生成上限。");
    return t("SVG ready", "SVG 已生成");
}

export function createWorkbench({app, api, elem, request, svgRoot, serialize, setImage, save, paintOrder, closePartialSvg, cropLetterbox, openExample, modelChoices, preferredModel}) {
    const locale = app.extensionManager?.setting?.get?.("Comfy.Locale") || document.documentElement.lang || navigator.language;
    const chinese = String(locale).toLowerCase().startsWith("zh");
    const t = (en, zh) => chinese ? zh : en;

    return function render(root) {
        const life = new AbortController();
        const signal = life.signal;
        let pollTimer, playTimer, editTimer, prepareController, exportController, selectController;
        let replay, prepared, displayPosition, modelNames = [], selecting = false, submitting = false, stopping = false;
        let polling = false, pollFailures = 0;
        let batchSelection = 0;
        const stateRequest = (path, init) => request(path, {...init, signal: AbortSignal.any([signal, AbortSignal.timeout(8000)])});

        const css = elem("style", {textContent: `
            .usvg-workbench{--usvg-accent:#4898df;display:grid;gap:12px;padding:13px;font:13px/1.5 system-ui;color:inherit;overflow-wrap:anywhere}
            .usvg-workbench>*{min-width:0}.usvg-workbench h2,.usvg-workbench h3{margin:0;font-weight:650}
            .usvg-workbench h2{font-size:19px}.usvg-workbench h3{font-size:13px}.usvg-workbench label{display:grid;gap:4px}
            .usvg-workbench .bar{display:flex;gap:6px;flex-wrap:wrap;align-items:center}.usvg-workbench button{border:1px solid #8886;border-radius:6px;padding:5px 9px;background:transparent;color:inherit;cursor:pointer}
            .usvg-workbench button:hover:enabled{background:#8882}.usvg-workbench button:disabled{opacity:.55;cursor:default}.usvg-workbench button.primary{background:var(--usvg-accent);border-color:transparent;color:#101620;font-weight:650}
            .usvg-workbench .fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(105px,1fr));gap:8px;margin-block:6px}
            .usvg-workbench input,.usvg-workbench select,.usvg-workbench textarea{max-width:100%;min-width:0;color:inherit;background:transparent;border:1px solid #8886;border-radius:4px;padding:5px}
            .usvg-workbench img{width:100%;height:clamp(95px,25vh,210px);object-fit:contain;background:repeating-conic-gradient(#e6e6e6 0% 25%,#fafafa 0% 50%) 50%/16px 16px;border-radius:6px}
            .usvg-workbench img[hidden],.usvg-workbench [hidden]{display:none!important}.usvg-workbench textarea{width:100%;height:125px;font:11px/1.45 ui-monospace,monospace;resize:vertical}
            .usvg-workbench textarea[aria-invalid=true]{border-color:#e96659}.usvg-workbench .status{min-height:1.5em}.usvg-workbench details{border:1px solid #8885;padding:8px;border-radius:6px}
            .usvg-workbench .muted{opacity:.8}.usvg-workbench .drop{border:1px dashed #8888;border-radius:6px;padding:8px}.usvg-workbench a{text-decoration:underline;color:inherit}
        `});
        const status = elem("div", {className: "status", role: "status", ariaLive: "polite", textContent: state.message || ""});
        const report = (message) => {
            state.message = message;
            if (status.textContent !== message) status.textContent = message;
        };
        const progress = elem("div", {className: "muted", ariaHidden: "true", hidden: true});
        const showError = (error) => { if (error.name !== "AbortError") report(error.message); };
        const button = (label, action, className = "") => elem("button", {
            textContent: label, type: "button", className,
            onclick: () => Promise.resolve().then(action).catch(showError),
        });
        const field = (label, child) => {
            child.setAttribute("aria-label", label);
            return elem("label", {}, label, child);
        };
        const options = (items, value) => items.map(([key, label]) => elem("option", {value: key, textContent: label, selected: key === value}));
        const models = elem("select");
        const preset = elem("select", {}, ...options([
            ["icon", t("Logo or line art", "徽标或线稿")], ["illustration", t("Illustration", "插画")],
            ["photo", t("Photo", "照片")], ["draft", t("Fast preview (1024)", "快速预览（1024）")], ["custom", t("Custom", "自定义")],
        ], state.preset));
        const resolution = elem("select", {}, ...options(["2048", "1536", "1280", "1024"].map((v) => [v, `${v} px`]), state.resolution));
        const prompt = elem("input", {value: state.prompt, maxLength: 2000});
        const finder = elem("input", {type: "file", accept: "image/png,image/jpeg,image/webp,image/gif,image/bmp,.svg", hidden: true});
        const batchPicker = elem("input", {type: "file", accept: ".svg", multiple: true, hidden: true});
        const folderPicker = elem("input", {type: "file", multiple: true, hidden: true});
        folderPicker.setAttribute("webkitdirectory", "");
        const fileName = elem("div", {className: "muted", textContent: state.name || t("Drop or paste an image here", "拖放或粘贴图片到这里")});
        const inputImage = elem("img", {alt: t("Input image", "输入图像"), hidden: true});
        const outputImage = elem("img", {alt: t("SVG preview", "SVG 预览"), hidden: true});
        const source = elem("textarea", {spellcheck: false, ariaLabel: t("SVG source", "SVG 源码"), value: state.draft});
        const outputLinks = elem("div", {className: "bar"});
        const stage = elem("div", {className: "muted"});
        const seek = elem("input", {type: "range", min: 0, max: 100, value: 100, ariaLabel: t("Playback position", "回放位置")});

        function numeric(key, min, max, step) {
            const control = elem("input", {type: "number", min, max, step, value: state[key], required: true});
            control.addEventListener("change", () => {
                if (control.validity.valid) state[key] = control.valueAsNumber;
                if (["temperature", "top_p", "top_k", "repetition_penalty"].includes(key)) {
                    state.preset = "custom";
                    preset.value = state.preset;
                }
                resetPlayback();
                sync();
            });
            return control;
        }
        const knobs = {
            temperature: numeric("temperature", 0, 2, .01), top_p: numeric("top_p", .05, 1, .01),
            top_k: numeric("top_k", 0, 200, 1), repetition_penalty: numeric("repetition_penalty", .1, 5, .01),
            seed: numeric("seed", 0, Number.MAX_SAFE_INTEGER, 1), max_new_tokens: numeric("max_new_tokens", 1, 30000, 1),
            take_tokens: numeric("take_tokens", 0, 30000, 1),
        };
        const width = numeric("width", 64, 4096, 1);
        const fps = numeric("fps", 1, 30, 1);
        const seconds = numeric("seconds", 1, 30, 1);
        const signature = () => JSON.stringify({model: models.value, resolution: resolution.value, prompt: prompt.value.trim(),
            ...Object.fromEntries(SAMPLING_KEYS.map((key) => [key, knobs[key].valueAsNumber]))});

        function draw(image, blob) {
            setImage(image, blob);
            image.hidden = false;
        }

        function renderSVG(markup) {
            if (!markup) return;
            draw(outputImage, new Blob([markup], {type: "image/svg+xml"}));
        }

        const updateLinks = () => {
            const links = state.saved.filter((path) => path.toLowerCase().endsWith(".svg")).map((path) =>
                elem("a", {href: api.apiURL(imageUrl(path, "output")), textContent: path.split("/").pop(), target: "_blank", rel: "noopener"}));
            outputLinks.replaceChildren(...(links.length ? [t("Original saved file", "原始保存文件"), ...links] : []));
        };

        const stopPlayback = () => {
            clearInterval(playTimer);
            playTimer = undefined;
        };

        function saveDraft() {
            if (!state.editorChanged) return;
            try {
                const draft = {text: state.draft, name: state.resultName || "", jobId: state.resultJobId,
                    fromPrevious: state.resultFromPrevious, previous: !state.valid && state.previous ? state.previous : undefined};
                let json = JSON.stringify(draft);
                if (new Blob([json]).size > MAX_SAVED_DRAFT && draft.previous) {
                    delete draft.previous;
                    json = JSON.stringify(draft);
                }
                if (new Blob([json]).size > MAX_SAVED_DRAFT) throw new Error("Draft size");
                sessionStorage.setItem(DRAFT_KEY, json);
                draftNotice.textContent = "";
            } catch {
                clearStoredDraft();
                draftNotice.textContent = t("This draft could not be saved in the browser. Save the source text before refreshing.", "此草稿无法保存在浏览器中。刷新前请保存源码文本。");
            }
        }

        function clearStoredDraft() {
            try { sessionStorage.removeItem(DRAFT_KEY); } catch {}
        }

        function resetPlayback() {
            stopPlayback();
            replay = undefined;
            displayPosition = undefined;
            seek.value = 100;
        }

        function setDraft(text, {keepFrames = false, reportInvalid = false} = {}) {
            resetPlayback();
            if (source.value !== text) source.value = text;
            state.draft = text;
            state.needsValidation = false;
            state.svgSimplified = false;
            const parsed = text.length <= MAX_SVG ? svgRoot(text, () => {
                state.svgSimplified = true;
            }) : null;
            state.valid = parsed ? serialize(parsed) : "";
            source.setAttribute("aria-invalid", String(Boolean(text && !parsed)));
            if (!keepFrames) state.frames = [];
            if (state.valid) {
                state.previous = state.valid;
                renderSVG(state.valid);
                if (reportInvalid) {
                    report(t("SVG updated", "SVG 已更新"));
                }
            } else if (reportInvalid && text) {
                report(t("SVG is incomplete or invalid. Fix it or restore the last valid version.", "当前 SVG 无效。请修正源码或恢复上一份有效版本。"));
            }
            sync();
            return Boolean(state.valid);
        }

        const refresh = async () => {
            const meta = await (await request("/object_info/UnlimitedSVGLoader", {signal})).json();
            modelNames = modelChoices(meta);
            state.model = modelNames.includes(state.model) ? state.model : preferredModel(meta, modelNames);
            models.replaceChildren(...options(modelNames.length ? modelNames.map((name) => [name, name]) :
                [["", t("No compatible model found", "未找到兼容模型")]], state.model));
            modelHelp.hidden = Boolean(modelNames.length);
            sync();
        };

        function selectPreset() {
            state.preset = preset.value;
            const values = presets[state.preset];
            if (values) {
                const oldSize = state.resolution;
                [state.temperature, state.top_p, state.resolution] = values;
                knobs.temperature.value = state.temperature;
                knobs.top_p.value = state.top_p;
                state.top_k = knobs.top_k.valueAsNumber = 0;
                state.repetition_penalty = knobs.repetition_penalty.valueAsNumber = 1;
                resolution.value = state.resolution;
                if (oldSize !== state.resolution) showOriginal();
            }
            sync();
        }

        async function choose(picked, useSample = false) {
            if ((!picked && !useSample) || state.job || submitting) return;
            selectController?.abort();
            prepareController?.abort();
            const controller = new AbortController();
            selectController = controller;
            selecting = true;
            sync();
            report(t("Reading image…", "正在读取图片…"));
            try {
                if (useSample) {
                    const response = await request("/unlimited_svg/example-image", {signal: controller.signal});
                    picked = new File([await response.blob()], "example.png", {type: "image/png"});
                }
                if (controller.signal.aborted || signal.aborted) return;
                const isSVG = /\.svg$/i.test(picked.name || "") || picked.type === "image/svg+xml";
                if (isSVG && picked.size > MAX_SVG) throw new Error(t("SVG is larger than 4 MiB.", "SVG 超过 4 MiB。"));
                if (!isSVG && picked.size > MAX_IMAGE) throw new Error(t("Image is larger than 20 MiB.", "图片超过 20 MiB。"));
                if (isSVG) {
                    const text = await picked.text();
                    if (controller.signal.aborted || signal.aborted) return;
                    if (!svgRoot(text)) throw new Error(t("This file is not a valid SVG.", "这个文件不是有效 SVG。"));
                    state.saved = [];
                    rememberJob(undefined, RECENT_KEY);
                    state.resultName = picked.name;
                    state.resultJobId = undefined;
                    state.resultFromPrevious = false;
                    state.editorChanged = true;
                    state.previous = "";
                    state.name = picked.name || "image.svg";
                    state.input = state.upload = undefined;
                    state.continuation = undefined;
                    prepared = undefined;
                    fileName.textContent = state.name;
                    if (inputImage.dataset.objectUrl) URL.revokeObjectURL(inputImage.dataset.objectUrl);
                    delete inputImage.dataset.objectUrl;
                    inputImage.removeAttribute("src");
                    inputImage.hidden = true;
                    inputCaption.textContent = "";
                    updateLinks();
                    setDraft(text);
                    saveDraft();
                    report(t("SVG opened for editing", "已打开 SVG，可编辑或导出"));
                    return;
                }
                const body = new FormData();
                body.append("image", picked);
                const response = await request("/unlimited_svg/normalize", {method: "POST", body, signal: controller.signal});
                const normalized = await response.blob();
                if (controller.signal.aborted || signal.aborted) return;
                const name = picked.name || "clipboard.png";
                detachRecentResult();
                state.input = new File([normalized], name.replace(/\.[^.]+$/, "") + ".png", {type: "image/png"});
                state.name = name;
                state.upload = undefined;
                state.continuation = undefined;
                state.resultFromPrevious = Boolean(state.valid || state.previous);
                prepared = undefined;
                fileName.textContent = name;
                showOriginal();
                stopPlayback();
                saveDraft();
                report(response.headers.get("X-Unlimited-SVG-Animated") === "1" ?
                    t("Animated image loaded. The first frame will be used.", "已读入动图，本次使用第一帧。") : t("Press Vectorize to generate an SVG.", "点击矢量化生成 SVG。"));
            } finally {
                if (selectController === controller) {
                    selecting = false;
                    sync();
                }
            }
        }

        async function modelPreview() {
            const input = state.input || state.upload;
            if (!input) return;
            const size = resolution.value;
            const showPrepared = (blob) => {
                draw(inputImage, blob);
                inputImage.alt = t("Model input ", "模型输入 ") + size + " × " + size;
                inputCaption.textContent = inputImage.alt;
            };
            prepareController?.abort();
            if (prepared?.input === input && prepared.size === size) return showPrepared(prepared.blob);
            const controller = new AbortController();
            prepareController = controller;
            const body = new FormData();
            const image = typeof input === "string" ? await (await request(imageUrl(input, "input"), {signal: controller.signal})).blob() : input;
            body.append("image", image);
            const response = await request(`/unlimited_svg/prepare?resolution=${size}`, {method: "POST", body, signal: controller.signal});
            const blob = await response.blob();
            if (!signal.aborted && !controller.signal.aborted && (state.input || state.upload) === input && resolution.value === size) {
                prepared = {input, size, blob};
                showPrepared(blob);
            }
        }

        function showOriginal() {
            prepareController?.abort();
            inputImage.alt = t("Input image", "输入图像");
            inputCaption.textContent = "";
            if (state.input) draw(inputImage, state.input);
            else if (state.upload) {
                inputImage.src = api.apiURL(imageUrl(state.upload, "input"));
                inputImage.hidden = false;
            }
        }

        function applyResult(result, job) {
            if (!result) return;
            state.result = result;
            state.continuation = !job.detached && result.continuation ?
                {payload: result.continuation, signature: job.signature, preset: job.preset} : undefined;
            if (result.svg) {
                state.resultName = job.name;
                state.saved = [];
                updateLinks();
                state.resultFromPrevious = Boolean(job.detached);
                if (state.editorChanged && state.resultJobId === job.id) {
                    if (!state.valid && !state.previous) state.previous = result.svg;
                    renderSVG(state.valid || state.previous);
                } else {
                    state.editorChanged = false;
                    state.resultJobId = job.id;
                    clearStoredDraft();
                    draftNotice.textContent = "";
                    state.frames = job.frames || [];
                    setDraft(result.svg, {keepFrames: true});
                    if (state.frames.at(-1) !== state.valid) state.frames = [...state.frames, state.valid];
                }
            } else if (result.raw && !state.valid) {
                if (!state.editorChanged) setDraft(result.raw);
            }
            if (!result.svg) {
                if (state.valid) renderSVG(state.valid);
                else outputImage.hidden = true;
                state.resultFromPrevious = Boolean(state.valid || state.previous);
            }
        }

        function endJob(job, message) {
            if (state.job !== job) return;
            state.job = undefined;
            rememberJob();
            stopping = false;
            pollFailures = 0;
            progress.hidden = true;
            connectionActions.hidden = true;
            if (!signal.aborted) {
                report(message);
                sync();
            } else {
                state.message = message;
                document.dispatchEvent(new Event("unlimited-svg-job-ready"));
            }
        }

        async function poll(job) {
            if (signal.aborted || state.job !== job || polling) return;
            if (!job.id) return;
            polling = true;
            try {
                const history = await (await stateRequest("/history/" + encodeURIComponent(job.id))).json();
                if (state.job !== job || signal.aborted) return;
                const record = history[job.id];
                if (record) {
                    const saved = record.outputs?.["3"];
                    let result = record.outputs?.[job.node]?.unlimited_svg_result?.[0] || saved?.unlimited_svg_result?.[0] || job.result;
                    const paths = saved?.unlimited_svg_files;
                    const svgPath = Array.isArray(paths) && paths.find((path) => path.toLowerCase().endsWith(".svg"));
                    if (!result && svgPath) {
                        try {
                            const svg = await (await stateRequest(imageUrl(svgPath, "output"))).text();
                            if (svgRoot(svg)) result = {svg, stopped_reason: "svg_close"};
                        } catch (error) {
                            if (error.name === "AbortError") return;
                        }
                        if (state.job !== job || signal.aborted) return;
                    }
                    applyResult(result || {}, job);
                    if (result?.svg || result?.continuation) rememberJob(job, RECENT_KEY);
                    if (svgPath) {
                        state.saved = paths;
                        updateLinks();
                    }
                    const messages = record.status?.messages || [];
                    const error = messages.find(([kind]) => kind === "execution_error")?.[1]?.exception_message;
                    const interrupted = messages.some(([kind]) => kind === "execution_interrupted");
                    endJob(job, error ? `${t("Job failed", "任务失败")} — ${error}` : interrupted ? t("Generation stopped", "已停止生成") :
                        result ? statusText(result, t) : svgPath ? t("The SVG was saved. Open it from the link below.", "SVG 已保存，可通过下方链接打开。") :
                            t("No SVG was saved for this job.", "这次任务没有保存 SVG。"));
                    return;
                }
                if (job.completed) {
                    rememberJob(undefined, RECENT_KEY);
                    endJob(job, t("The recent result is no longer in ComfyUI history.", "最近的结果已从 ComfyUI 历史中移除。"));
                    return;
                }
                const queue = await (await stateRequest("/queue")).json();
                if (state.job !== job || signal.aborted) return;
                if (pollFailures) report(t("Connected. Checking job…", "已连接，正在检查任务…"));
                pollFailures = 0;
                connectionActions.hidden = true;
                if ([...(queue.queue_pending || []), ...(queue.queue_running || [])].some((item) => item[1] === job.id)) {
                    job.lastSeen = Date.now();
                    if (!job.acknowledged) {
                        job.acknowledged = true;
                        rememberJob(job);
                        sync();
                    }
                } else if (Date.now() - job.lastSeen > (job.acknowledged ? 10000 : 30000)) {
                    endJob(job, t("The queue no longer has this job. You can start again.", "队列中已找不到这次任务，可以重新生成。"));
                    return;
                }
            } catch (error) {
                if (error.name !== "AbortError" && !signal.aborted && state.job === job) {
                    pollFailures += 1;
                    connectionActions.hidden = false;
                    report(t("Connection interrupted. Checking the result again…", "连接中断，正在重新检查结果…"));
                }
            } finally {
                polling = false;
                if (state.job === job && !signal.aborted) pollTimer = setTimeout(() => poll(job), Math.min(15000, POLL * 2 ** pollFailures));
            }
        }

        async function queue(resume = false) {
            if (submitting || state.job || selecting) return;
            if (!modelNames.includes(models.value) || !(state.input || state.upload)) return;
            if (Object.values(knobs).some((input) => !input.reportValidity())) return;
            const settings = signature();
            if (resume && state.continuation?.signature !== settings) return;
            submitting = true;
            sync();
            stopPlayback();
            report(t("Submitting image…", "正在提交图片…"));
            const input = state.input;
            const node = String(Date.now() * 1000 + Math.floor(Math.random() * 1000));
            const values = Object.fromEntries(Object.entries(knobs).map(([key, input]) => [key, input.valueAsNumber]));
            const job = {node, signature: settings, preset: preset.value, lastSeen: Date.now(), name: state.name,
                upload: state.upload, frames: [], prefix: "", max_new_tokens: values.max_new_tokens, take_tokens: values.take_tokens};
            state.job = job;
            try {
                if (!job.upload) {
                    const body = new FormData();
                    body.append("image", input);
                    body.append("subfolder", "UnlimitedSVG");
                    const uploaded = await (await request("/upload/image", {method: "POST", body, signal: AbortSignal.timeout(120_000)})).json();
                    job.upload = [uploaded.subfolder, uploaded.name].filter(Boolean).join("/");
                    state.upload = job.upload;
                }
                const graph = {
                    "1": {class_type: "LoadImage", inputs: {image: job.upload}},
                    "2": {class_type: "UnlimitedSVGLoader", inputs: {model_name: models.value, compute_dtype: "auto", kv_cache_dtype: "auto", moe_kernel: "auto_fused_triton", device_strategy: "auto_vram"}},
                    [node]: {class_type: "UnlimitedSVGGenerate", inputs: {...values, model: ["2", 0], image: ["1", 0], mask: ["1", 1],
                        task_preset: "custom", resolution: resolution.value, speculative_decoding: "auto_svg_ngram_trie", use_cuda_graph: true,
                        auto_crop_viewbox: true, repair_incomplete_svg: true, anti_loop_guard: false, prompt: prompt.value.trim(),
                        continuation: resume ? JSON.stringify(state.continuation.payload) : ""}},
                    "3": {class_type: "UnlimitedSVGSavePlain", inputs: {svg: [node, 0], filename_prefix: "UnlimitedSVG/Studio", generation_stats: [node, 2]}},
                };
                job.id = promptId();
                rememberJob(job);
                const response = await (await request("/prompt", {method: "POST", headers: {"Content-Type": "application/json"}, signal: AbortSignal.timeout(45_000),
                    body: JSON.stringify({prompt: graph, prompt_id: job.id, client_id: api.clientId})})).json();
                job.id = response.prompt_id;
                job.acknowledged = true;
                rememberJob(job);
                if (!job.run) report(t("Queued in ComfyUI", "已加入 ComfyUI 队列"));
                if (signal.aborted) document.dispatchEvent(new Event("unlimited-svg-job-ready"));
                else await poll(job);
            } catch (error) {
                if (job.id && (!error.status || error.status >= 500)) {
                    report(t("Checking whether ComfyUI received the submission…", "正在确认 ComfyUI 是否收到任务…"));
                    if (signal.aborted) document.dispatchEvent(new Event("unlimited-svg-job-ready"));
                    else await poll(job);
                } else endJob(job, error.message);
            } finally {
                submitting = false;
                if (!signal.aborted) sync();
            }
        }

        async function stop() {
            const job = state.job;
            if (!job?.id || !job.acknowledged || job.completed || stopping) return;
            stopping = true;
            sync();
            const getQueue = async () => (await stateRequest("/queue")).json();
            const send = async (route, data) => stateRequest(route, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)});
            try {
                let current = await getQueue();
                const contains = (list) => list?.some((item) => item[1] === job.id);
                if (contains(current.queue_pending)) {
                    await send("/queue", {delete: [job.id]});
                    current = await getQueue();
                }
                if (state.job !== job) return;
                if (contains(current.queue_running)) {
                    await send("/interrupt", {prompt_id: job.id});
                    if (state.job === job) report(t("Stopping generation…", "正在停止生成…"));
                } else if (!contains(current.queue_pending)) {
                    const response = await (await stateRequest("/history/" + encodeURIComponent(job.id))).json();
                    if (response[job.id]) await poll(job);
                    else endJob(job, t("Removed from queue", "已从队列移除"));
                }
            } finally {
                stopping = false;
                sync();
            }
        }

        function live(event) {
            const msg = event.detail;
            const job = state.job;
            if (!job || msg.node !== job.node) return;
            if (msg.kind === "start") {
                if (job.id && !job.acknowledged) {
                    job.acknowledged = true;
                    rememberJob(job);
                    sync();
                }
                job.run = msg.run;
                job.prefix = msg.prefix || "";
                job.nextSequence = msg.sequence + 1;
                job.pad = msg.pad_box;
                job.broken = false;
                report(t("Encoding the image…", "正在编码图像…"));
            }
            if (msg.kind === "done") {
                if (job.run && msg.run !== job.run) return;
                job.result = msg;
                progress.hidden = true;
                report(t("Saving result…", "正在保存结果…"));
                return;
            }
            if (msg.run !== job.run) return;
            if (msg.kind === "take") {
                job.prefix = msg.prefix;
                job.nextSequence = msg.sequence + 1;
                job.broken = false;
            }
            if (msg.kind === "delta") {
                if (msg.sequence !== job.nextSequence || msg.offset !== [...job.prefix].length) job.broken = true;
                job.nextSequence = msg.sequence + 1;
                if (!job.broken) {
                    job.prefix += msg.text;
                    const partial = closePartialSvg(job.prefix);
                    const cropped = partial && cropLetterbox(partial, job.pad);
                    const trusted = cropped && svgRoot(cropped);
                    if (trusted) {
                        const frame = serialize(trusted);
                        renderSVG(frame);
                        if (job.frames.length < 160 && (job.frameBytes || 0) + frame.length < 8 * 1024 * 1024) {
                            job.frames.push(frame);
                            job.frameBytes = (job.frameBytes || 0) + frame.length;
                        }
                    }
                }
                report(t("Generating…", "正在生成…"));
                progress.hidden = false;
                progress.textContent = `${msg.tokens} tokens · ${msg.tokens_per_second ?? 0} tok/s`;
            }
        }

        function frameRenderer(text, count, useLive = true) {
            if (count === 1) return () => text;
            const captured = state.frames;
            if (useLive && captured.length > 1 && text === state.valid && captured.at(-1) === text) {
                return index => captured[Math.round(index * (captured.length - 1) / (count - 1))];
            }
            return paintOrder(text, count);
        }

        function playback() {
            const frameBudget = Math.max(2, Math.floor(MAX_EXPORT / Math.max(1, new Blob([state.valid]).size)));
            const count = Math.min(90, frameBudget, Math.max(1, fps.valueAsNumber * seconds.valueAsNumber));
            if (!replay || replay.count !== count) {
                const frames = new Map();
                const renderer = frameRenderer(state.valid, count);
                replay = {count, draw(index) {
                    if (!frames.has(index)) frames.set(index, renderer(index));
                    renderSVG(frames.get(index));
                }};
            }
            return replay;
        }

        function previewPosition() {
            if (![fps, seconds].every((control) => control.validity.valid)) return;
            const frames = playback();
            const next = Math.round(seek.valueAsNumber * (frames.count - 1) / 100);
            if (next === displayPosition) return;
            displayPosition = next;
            frames.draw(next);
        }

        async function doExport(format, archive = false) {
            const fields = format === "png" ? [width] : [width, fps, seconds];
            if (exportController || !fields.every((el) => el.reportValidity())) return;
            const cases = archive ? state.imports : [{name: resultStem(), svg: state.valid}];
            if (!cases.length || cases.some(({svg}) => !svg)) return;
            const longEdge = width.valueAsNumber;
            const rate = fps.valueAsNumber;
            const frameCount = rate * seconds.valueAsNumber;
            if (format !== "png" && longEdge > 1920) {
                throw new Error(t("GIF and WebM support a long edge up to 1920 px.", "GIF 和 WebM 的长边最多为 1920 像素。"));
            }
            if (format !== "png" && (frameCount * cases.length > 360 || frameCount * cases.length * longEdge ** 2 > 120_000_000)) {
                throw new Error(t("Use a smaller size, shorter clip, fewer files, or a lower frame rate.", "请降低尺寸、时长或帧率，或减少批量文件数。"));
            }
            const controller = new AbortController();
            exportController = controller;
            sync();
            report(t("Exporting…", "正在导出…"));
            try {
                const tooLarge = () => new Error(t("Export is too large. Reduce frame count or simplify the SVG.", "导出内容太大。请减少帧数或简化 SVG。"));
                let data = {width: longEdge, svg: cases[0].svg};
                if (format !== "png") {
                    let encodedBytes = 0;
                    let checkedAt = performance.now();
                    const clips = [];
                    await new Promise((resolve) => setTimeout(resolve, 0));
                    for (const {svg} of cases) {
                        const frames = [];
                        const renderFrame = frameRenderer(svg, frameCount, !archive);
                        for (let index = 0; index < frameCount; index++) {
                            controller.signal.throwIfAborted();
                            const frame = renderFrame(index);
                            encodedBytes += new Blob([frame]).size;
                            if (encodedBytes > MAX_EXPORT) throw tooLarge();
                            frames.push(frame);
                            if (performance.now() - checkedAt > 12) {
                                await new Promise((resolve) => setTimeout(resolve, 0));
                                checkedAt = performance.now();
                            }
                        }
                        clips.push(frames);
                    }
                    data = {format, width: longEdge, fps: rate, archive, names: cases.map(({name}) => name), cases: clips};
                }
                controller.signal.throwIfAborted();
                const body = JSON.stringify(data);
                if (new Blob([body]).size > MAX_EXPORT) throw tooLarge();
                const response = await request(format === "png" ? "/unlimited_svg/png" : "/unlimited_svg/export", {
                    method: "POST", signal: controller.signal, headers: {"Content-Type": "application/json"}, body,
                });
                const file = await response.blob();
                if (!controller.signal.aborted) {
                    save(file, archive ? `svg-drawings-${format}.zip` : `${cases[0].name || "unlimited"}.${format}`);
                    report(t("Export ready", "导出完成"));
                }
            } finally {
                exportController = undefined;
                sync();
            }
        }

        async function pickExports(files) {
            const selection = ++batchSelection;
            state.imports = [];
            sync();
            const candidates = [...files].filter((file) => /\.svg$/i.test(file.name));
            const accepted = [];
            let rejected = 0, simplified = 0, checked = 0;
            for (const file of candidates) {
                if (accepted.length === 12) break;
                let parsed;
                try {
                    parsed = file.size <= MAX_SVG ? svgRoot(await file.text(), () => { simplified += 1; }) : null;
                } catch {}
                if (signal.aborted || selection !== batchSelection) return;
                checked += 1;
                if (parsed) accepted.push({name: file.name.replace(/\.svg$/i, ""), svg: serialize(parsed)});
                else rejected += 1;
            }
            state.imports = accepted;
            const summary = [t("SVG files ready", "已选择可用 SVG") + " " + accepted.length];
            if (rejected) summary.push(t("Invalid or unreadable", "无效或不可读") + " " + rejected);
            if (simplified) summary.push(t("Simplified for static export", "已简化为静态导出") + " " + simplified);
            if (candidates.length > checked) summary.push(t("Skipped after reaching 12 files", "达到 12 张后跳过") + " " + (candidates.length - checked));
            report(summary.join(" · "));
            sync();
        }

        function sync() {
            const busy = Boolean(state.job || submitting || selecting);
            for (const control of [chooseButton, sampleButton, models, preset, refreshButton, resolution, prompt, ...Object.values(knobs)]) control.disabled = busy;
            runButton.disabled = busy || !modelNames.includes(models.value) || !(state.input || state.upload);
            resumeButton.hidden = !state.continuation;
            const different = Boolean(state.continuation && signature() !== state.continuation.signature);
            resumeButton.disabled = runButton.disabled || different;
            resumeFix.hidden = !different;
            resumeFixButton.disabled = busy || !different || !modelNames.includes(JSON.parse(state.continuation?.signature || "{}").model);
            stage.textContent = state.resultName && (state.valid || state.previous) ?
                (state.resultFromPrevious ? t("Previous result · ", "上一份结果 · ") : t("Result · ", "结果 · ")) + state.resultName : "";
            svgNotice.textContent = state.svgSimplified && state.valid ? t(
                "Static preview and export omit unsupported SVG content. The editor keeps the original source.",
                "静态预览和导出会省略不支持的 SVG 内容。编辑区保留原始源码。") : "";
            stopButton.disabled = !state.job?.id || !state.job.acknowledged || state.job.completed || stopping;
            originalButton.disabled = !(state.input || state.upload);
            preparationButton.disabled = originalButton.disabled || busy;
            for (const control of [saveSVG, copySVG, savePNG, saveGIF, saveWebM, play, seek]) control.disabled = !state.valid || !!exportController || busy;
            batchExport.disabled = !state.imports.length || !!exportController || busy;
            cancelExport.disabled = !exportController;
            restoreButton.hidden = !state.previous || Boolean(state.valid);
            restoreButton.disabled = busy;
            source.readOnly = busy;
            saveSource.disabled = busy || !state.draft;
        }

        const chooseButton = button(t("Open image or SVG", "打开图片或 SVG"), () => finder.click());
        const sampleButton = button(t("Use sample", "使用示例"), () => choose(undefined, true));
        const runButton = button(t("Vectorize", "矢量化"), () => queue(), "primary");
        const resumeButton = button(t("Continue", "继续生成"), () => queue(true));
        const resumeFixButton = button(t("Restore generation settings", "恢复生成参数"), () => {
            const settings = JSON.parse(state.continuation.signature);
            state.model = models.value = settings.model;
            state.resolution = resolution.value = settings.resolution;
            state.prompt = prompt.value = settings.prompt;
            state.preset = preset.value = state.continuation.preset || "custom";
            for (const key of SAMPLING_KEYS) state[key] = knobs[key].valueAsNumber = settings[key];
            showOriginal();
            report(t("Generation settings restored. Continue when ready.", "已恢复生成参数，可以继续生成。"));
            sync();
        });
        const resumeFix = elem("div", {className: "bar", hidden: true},
            elem("span", {textContent: t("Continuing uses the original generation settings.", "续写需要使用原生成参数。")}), resumeFixButton);
        const stopButton = button(t("Stop", "停止"), stop);
        const originalButton = button(t("Original", "原图"), showOriginal);
        const preparationButton = button(t("Model input", "模型输入"), modelPreview);
        const refreshButton = button(t("Refresh models", "刷新模型"), refresh);
        const restoreButton = button(t("Restore last valid SVG", "恢复上一份有效 SVG"), () => {
            state.editorChanged = true;
            setDraft(state.previous);
            saveDraft();
        });
        const draftNotice = elem("div", {className: "muted", role: "status"});
        const svgNotice = elem("div", {className: "muted"});
        const resultStem = () => (state.resultName || "").replace(/\.[^.]+$/, "") || "unlimited";
        const saveSVG = button(t("Download SVG", "下载 SVG"), () => save(new Blob([state.valid], {type: "image/svg+xml"}), `${resultStem()}.svg`), "primary");
        const copySVG = button(t("Copy SVG", "复制 SVG"), async () => {
            const text = state.valid;
            try {
                if (!navigator.clipboard?.writeText) throw new Error("Clipboard API unavailable");
                await navigator.clipboard.writeText(text);
            } catch {
                const field = elem("textarea", {value: text});
                field.style.cssText = "position:fixed;opacity:0;pointer-events:none";
                const focused = document.activeElement;
                document.body.append(field);
                try {
                    field.select();
                    if (!document.execCommand("copy")) throw new Error(t("Clipboard unavailable. Use Download SVG.", "无法访问剪贴板，请使用下载 SVG。"));
                } finally {
                    field.remove();
                    focused?.focus();
                }
            }
            report(t("SVG copied", "已复制 SVG"));
        });
        const saveSource = button(t("Save source text", "保存源码文本"), () =>
            save(new Blob([state.draft], {type: "text/plain;charset=utf-8"}), resultStem() + ".svg.txt"));
        const savePNG = button(t("Transparent PNG", "透明 PNG"), () => doExport("png"));
        const saveGIF = button(t("Export GIF", "导出 GIF"), () => doExport("gif"));
        const saveWebM = button(t("Export WebM", "导出 WebM"), () => doExport("webm"));
        const batchFormat = elem("select", {}, ...options([["gif", "GIF"], ["webm", "WebM"]], "gif"));
        const batchExport = button(t("Export ZIP", "导出 ZIP"), () => doExport(batchFormat.value, true));
        const cancelExport = button(t("Cancel export", "取消导出"), () => {exportController?.abort(); report(t("Export cancelled", "已取消导出"));});
        const play = button(t("Play", "播放"), () => {
            stopPlayback();
            if (!fps.reportValidity() || !seconds.reportValidity()) return;
            const frames = playback();
            const started = performance.now();
            const duration = seconds.valueAsNumber * 1000;
            const drawFrame = () => {
                const position = Math.min(1, (performance.now() - started) / duration);
                const index = Math.min(frames.count - 1, Math.floor(position * frames.count));
                if (index !== displayPosition) {
                    frames.draw(index);
                    seek.value = frames.count === 1 ? 100 : Math.round(100 * index / (frames.count - 1));
                    displayPosition = index;
                }
                if (position === 1) stopPlayback();
            };
            if (frames.count) {
                displayPosition = undefined;
                playTimer = setInterval(drawFrame, duration / frames.count);
                drawFrame();
            }
        });
        const modelHelp = elem("p", {className: "muted", hidden: true, textContent: t(
            "Choose an existing model folder with Settings.cmd, or run Download_Model.cmd and refresh this list.",
            "可用 Settings.cmd 选择已有模型目录，或运行 Download_Model.cmd 下载后刷新。")});

        const connectionActions = elem("div", {className: "bar", hidden: true},
            button(t("Reconnect now", "立即重连"), () => { clearTimeout(pollTimer); if (state.job) poll(state.job); }),
            button(t("Stop tracking", "停止追踪"), () => {
                if (state.job && window.confirm(t("ComfyUI may still be running this job. Stop tracking it here?", "ComfyUI 可能仍在执行此任务。停止在工作台追踪吗？"))) {
                    endJob(state.job, t("Stopped tracking. Check the ComfyUI queue for the original job.", "已停止追踪。可在 ComfyUI 队列查看原任务。"));
                }
            }));
        const inputCaption = elem("div", {className: "muted"});
        const advanced = elem("details", {}, elem("summary", {}, t("Model and advanced settings", "模型和高级设置")),
            field(t("Model", "模型"), models),
            elem("div", {className: "bar"}, refreshButton, button(t("Open example workflow", "打开示例工作流"), () => openExample(models.value))),
            field(t("Resolution", "分辨率"), resolution), field(t("Prompt", "提示词"), prompt),
            elem("div", {className: "fields"}, ...Object.entries(knobs).map(([key, input]) => field({
                temperature: t("Temperature", "温度"), top_p: "Top P", top_k: "Top K",
                repetition_penalty: t("Repeat penalty", "重复惩罚"), seed: t("Seed", "种子"),
                max_new_tokens: t("Token limit", "生成上限"), take_tokens: t("Tokens per segment", "每段令牌数"),
            }[key], input))));

        const form = elem("div", {className: "usvg-workbench", tabIndex: 0}, css, elem("h2", {}, "Unlimited-SVG"),
            finder, batchPicker, folderPicker, elem("div", {className: "drop"},
                elem("div", {className: "bar"}, chooseButton, sampleButton), fileName), inputImage, inputCaption,
            elem("div", {className: "bar"}, originalButton, preparationButton),
            field(t("Preset", "预设"), preset), elem("div", {className: "bar"}, runButton, resumeButton, stopButton), resumeFix, modelHelp, status, progress, connectionActions,
            stage, outputImage, svgNotice, field(t("Long edge (px)", "长边（像素）"), width),
            elem("div", {className: "bar"}, saveSVG, copySVG, savePNG), outputLinks,
            elem("details", {}, elem("summary", {}, t("Edit SVG source", "编辑 SVG 源码")), source, restoreButton, saveSource, draftNotice),
            elem("details", {}, elem("summary", {}, t("Drawing replay and export", "绘制回放和导出")), seek,
                elem("div", {className: "bar"}, play, button(t("Pause", "暂停"), stopPlayback)),
                elem("div", {className: "fields"}, field(t("FPS", "帧率"), fps), field(t("Seconds", "时长（秒）"), seconds)),
                elem("div", {className: "bar"}, saveGIF, saveWebM, cancelExport),
                elem("div", {className: "bar"}, button(t("Choose SVG files", "选择 SVG 文件"), () => batchPicker.click()),
                    button(t("Choose SVG folder", "选择 SVG 文件夹"), () => folderPicker.click())),
                elem("div", {className: "bar"}, field(t("Batch format", "批量格式"), batchFormat), batchExport)), advanced);

        preset.onchange = selectPreset;
        models.onchange = () => { state.model = models.value; sync(); };
        resolution.onchange = () => { state.resolution = resolution.value; state.preset = preset.value = "custom"; showOriginal(); sync(); };
        prompt.oninput = () => { state.prompt = prompt.value; sync(); };
        finder.onchange = () => { const file = finder.files[0]; finder.value = ""; choose(file).catch(showError); };
        for (const picker of [batchPicker, folderPicker]) picker.onchange = () => {
            const files = [...picker.files]; picker.value = ""; pickExports(files).catch(showError);
        };
        source.oninput = () => {
            state.draft = source.value;
            state.valid = "";
            state.editorChanged = true;
            state.needsValidation = true;
            stopPlayback();
            sync();
            clearTimeout(editTimer);
            editTimer = setTimeout(() => {
                setDraft(source.value, {reportInvalid: true});
                saveDraft();
            }, 180);
        };
        seek.oninput = () => { stopPlayback(); previewPosition(); };
        form.addEventListener("dragover", (event) => {event.preventDefault(); event.stopPropagation();});
        form.addEventListener("drop", (event) => {event.preventDefault(); event.stopPropagation(); choose(event.dataTransfer.files[0]).catch(showError);});
        form.addEventListener("paste", (event) => {
            if (event.target.closest("textarea,input,[contenteditable]")) return;
            const file = [...event.clipboardData.files].find((file) => file.type.startsWith("image/"));
            const text = file ? "" : event.clipboardData.getData("text/plain").trim();
            const selected = file || (text.length <= MAX_SVG && /^<(?:svg\b|\?xml\b|!--)/i.test(text) && svgRoot(text) ?
                new File([text], "clipboard.svg", {type: "image/svg+xml"}) : null);
            if (selected) {event.preventDefault(); event.stopPropagation(); choose(selected).catch(showError);}
        });
        api.addEventListener("unlimited_svg.stream", live, {signal});
        window.addEventListener("pagehide", saveDraft, {signal});
        document.addEventListener("unlimited-svg-job-ready", () => {
            if (state.job) poll(state.job);
            if (state.message) report(state.message);
            sync();
        }, {signal});
        const observer = new MutationObserver(() => {
            if (form.isConnected) return;
            life.abort();
            prepareController?.abort();
            selectController?.abort();
            exportController?.abort();
            clearTimeout(pollTimer);
            clearTimeout(editTimer);
            saveDraft();
            stopPlayback();
            for (const image of [inputImage, outputImage]) if (image.dataset.objectUrl) URL.revokeObjectURL(image.dataset.objectUrl);
            observer.disconnect();
        });
        root.replaceChildren(form);
        observer.observe(document.body, {childList: true, subtree: true});
        if (!state.upload && state.job?.upload && !state.job.detached) {
            state.upload = state.job.upload;
            state.name = state.job.name || "";
            fileName.textContent = state.name;
        }
        showOriginal();
        if (state.needsValidation) setDraft(state.draft, {reportInvalid: true});
        renderSVG(state.valid || state.previous);
        updateLinks();
        if (state.job) {
            report(t("Checking the queued job…", "正在检查队列任务…"));
            poll(state.job);
        }
        sync();
        refresh().catch(showError);
    };
}
