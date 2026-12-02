import { closePartialSvg, cropLetterbox, previewEnabled, PREVIEW_SETTING_EVENT } from "./unlimited_svg_live.js";
import { createWorkbench } from "./workbench_panel.js";

const { app } = window.comfyAPI.app;
const { api } = window.comfyAPI.api;
const SVG_NS = "http://www.w3.org/2000/svg";

function elem(tag, properties = {}, ...children) {
    const node = Object.assign(document.createElement(tag), properties);
    node.append(...children);
    return node;
}

function svgRoot(text, onSimplified) {
    if (!text || /<!\s*(doctype|entity)|<\?/i.test(text.replace(/^\s*<\?xml[^>]+>\s*/, ""))) return null;
    const parser = new DOMParser();
    const initial = parser.parseFromString(text, "image/svg+xml");
    const unqualified = initial.documentElement.nodeName === "svg" && !initial.documentElement.namespaceURI;
    const rootStart = /^(?:\s|<!--[^]*?-->|<\?xml[^?]*\?>)*<svg(?=[\s/>])/i;
    const withNamespace = unqualified ? text.replace(rootStart, (prefix) => prefix + ' xmlns="' + SVG_NS + '"') : text;
    const doc = unqualified ? parser.parseFromString(withNamespace, "image/svg+xml") : initial;
    const root = doc.documentElement;
    if (root.localName !== "svg" || root.namespaceURI !== SVG_NS || doc.querySelector("parsererror")) return null;
    let simplified = false;
    for (const node of [root, ...root.querySelectorAll("*")]) {
        if (node.namespaceURI !== SVG_NS || /^(script|foreignobject|iframe|object|embed|style|audio|video|animate|set|animatemotion|animatetransform)$/i.test(node.localName)) {
            node.remove();
            simplified = true;
            continue;
        }
        for (const attr of [...node.attributes]) {
            const value = attr.value.trim();
            const urls = [...value.matchAll(/url\(\s*['"]?([^'")\s]+)['"]?\s*\)/gi)];
            if (/^on|^src$|^base$/i.test(attr.localName) || (attr.localName === "href" && !/^#[\w:.-]+$/.test(value))
                || (/url\(/i.test(value) && (!urls.length || urls.some((m) => !/^#[\w:.-]+$/.test(m[1]))))
                || (attr.localName === "style" && /@|\\|\/\*/.test(value))) {
                node.removeAttributeNode(attr);
                simplified = true;
            }
        }
    }
    if (simplified) onSimplified?.();
    return root;
}

const serialize = (root) => new XMLSerializer().serializeToString(root);

function setImage(image, blob) {
    if (image.dataset.objectUrl) URL.revokeObjectURL(image.dataset.objectUrl);
    image.dataset.objectUrl = URL.createObjectURL(blob);
    image.src = image.dataset.objectUrl;
}

function save(blob, name) {
    const url = URL.createObjectURL(blob);
    elem("a", { href: url, download: name }).click();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
}

async function request(path, init) {
    const response = await api.fetchApi(path, init);
    if (!response.ok) {
        const body = await response.text();
        let message = "";
        if (response.headers.get("Content-Type")?.includes("json")) {
            try {
                const data = JSON.parse(body);
                message = typeof data.error === "string" ? data.error : data.error?.details || data.error?.message || data.message || "";
            } catch {}
        } else if (!body.trimStart().startsWith("<")) message = body;
        const error = new Error(String(message).trim().slice(0, 500) || "HTTP " + response.status + " " + response.statusText);
        error.status = response.status;
        throw error;
    }
    return response;
}

let exampleRequest;

function openExample(selectedModel) {
    exampleRequest ??= loadExample(selectedModel).finally(() => { exampleRequest = undefined; });
    return exampleRequest;
}

async function loadExample(selectedModel) {
    const signal = AbortSignal.timeout(45_000);
    const [workflow, meta, example] = await Promise.all([
        request("/unlimited_svg/workflow", {signal}).then((response) => response.json()),
        request("/object_info/UnlimitedSVGLoader", {signal}).then((response) => response.json()),
        request("/unlimited_svg/example-image", {signal}).then((response) => response.blob()),
    ]);
    const choices = modelChoices(meta);
    const model = choices.includes(selectedModel) ? selectedModel : preferredModel(meta, choices);
    if (model) workflow.nodes.find((node) => node.type === "UnlimitedSVGLoader").widgets_values[0] = model;
    const picture = new FormData();
    picture.append("image", example, "example.png");
    picture.append("subfolder", "UnlimitedSVG/examples");
    const uploaded = await (await request("/upload/image", {method: "POST", body: picture, signal})).json();
    workflow.nodes.find((node) => node.type === "LoadImage").widgets_values[0] = [uploaded.subfolder, uploaded.name].filter(Boolean).join("/");
    if (app.handleFile) {
        const data = new File([JSON.stringify(workflow)], "Unlimited-SVG Example.json", {type: "application/json"});
        await app.handleFile(data);
    } else {
        await app.loadGraphData(workflow, true, true, "Unlimited-SVG Example");
    }
}

function modelChoices(meta) {
    const combo = meta?.UnlimitedSVGLoader?.input?.required?.model_name;
    if (!Array.isArray(combo)) throw new Error("The Unlimited-SVG model loader is unavailable. Check the installation and restart ComfyUI.");
    const choices = Array.isArray(combo[0]) ? combo[0] : combo[1]?.options;
    return (choices || []).filter((value) => value && value !== "(place .safetensors in models/unlimited_svg/)");
}

function preferredModel(meta, choices) {
    const selected = meta.UnlimitedSVGLoader.input.required.model_name[1]?.default;
    return choices.includes(selected) ? selected : choices[0] || "";
}

function paintOrder(text, count) {
    const root = svgRoot(text);
    if (!root) return () => "";
    const drawing = (root) => [...root.querySelectorAll("path,rect,circle,ellipse,line,polyline,polygon,text,use")]
        .filter((node) => !node.closest("defs,clipPath,mask,pattern,marker,symbol") && !node.parentElement?.closest("text"));
    const total = drawing(root).length;
    return (index) => {
        const clone = root.cloneNode(true);
        drawing(clone).slice(Math.ceil(total * (index + 1) / count)).forEach((node) => node.remove());
        return serialize(clone);
    };
}

const render = createWorkbench({app, api, elem, request, svgRoot, serialize, setImage, save, paintOrder,
    closePartialSvg, cropLetterbox, openExample, modelChoices, preferredModel, previewEnabled, PREVIEW_SETTING_EVENT});

app.registerExtension({
    name: "UnlimitedSVG.Workbench",
    setup() {
        app.extensionManager.registerSidebarTab({ id: "unlimited-svg-workbench", title: "Unlimited-SVG",
            tooltip: "Unlimited-SVG Workbench", icon: "pi pi-pencil", type: "custom", render });
    },
    afterConfigureGraph() {
        const target = new URL(window.location.href);
        if (!target.searchParams.has("unlimited-svg-example")) return;
        target.searchParams.delete("unlimited-svg-example");
        window.history.replaceState(null, "", target);
        setTimeout(() => openExample().catch((error) => console.error("Unlimited-SVG example:", error)), 0);
    },
});
